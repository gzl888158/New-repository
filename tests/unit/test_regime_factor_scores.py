"""资金费率/波动率因子分绝对刻度修正（2026-10-19）单测。

背景：生产日志 [REGIME] Breakdown 显示 volatility / funding_rate 因子常年恒 0，
EXTREME_VOLATILITY / FUNDING_CRUSH 危机状态检测从未触发。根因：
- 资金费率触发阈值 ±0.001 是 OKX 常规费率（±0.0001）的 10 倍；
- 波动率自比值（近10根std/全窗std）稳态恒≈1，到不了 ±(0.5/2.0) 触发带。

本套件钉住修正后的绝对刻度行为与危机状态可达性。
"""
import pytest

from services.market_regime_engine import MarketRegime, MarketRegimeEngine


def _make_engine(**overrides) -> MarketRegimeEngine:
    cfg = {"market_regime": {"watched_symbols": ["BTC-USDT-SWAP"]}}
    cfg["market_regime"].update(overrides)
    return MarketRegimeEngine(cfg)


def _klines_from_returns(returns):
    """由简单收益率序列构造 list 格式 K线（[ts,o,h,l,close,...]）。"""
    price = 100.0
    klines = []
    for r in returns:
        price *= 1.0 + r
        klines.append([0, price, price, price, price])
    return klines


class TestFundingScore:
    @pytest.mark.asyncio
    async def test_typical_rate_inside_deadzone_is_zero(self):
        eng = _make_engine()
        eng._funding_cache["BTC-USDT-SWAP"] = {"funding_rate": 0.0001}
        assert await eng._calculate_funding_score() == 0.0

    @pytest.mark.asyncio
    async def test_mid_band_linear_ramp(self):
        eng = _make_engine()
        # (0.0006-0.0002)/(0.001-0.0002) = 0.5
        eng._funding_cache["BTC-USDT-SWAP"] = {"funding_rate": 0.0006}
        assert await eng._calculate_funding_score() == pytest.approx(0.5)

    @pytest.mark.asyncio
    async def test_extreme_negative_saturates(self):
        eng = _make_engine()
        eng._funding_cache["BTC-USDT-SWAP"] = {"funding_rate": -0.003}
        assert await eng._calculate_funding_score() == -1.0

    @pytest.mark.asyncio
    async def test_blend_with_24h_average(self):
        eng = _make_engine()
        # blended = 0.001*0.6 + 0.0002*0.4 = 0.00068 → (0.00068-0.0002)/0.0008 = 0.6
        eng._funding_cache["BTC-USDT-SWAP"] = {
            "funding_rate": 0.001,
            "funding_rate_24h_avg": 0.0002,
        }
        assert await eng._calculate_funding_score() == pytest.approx(0.6)

    @pytest.mark.asyncio
    async def test_missing_cache_returns_zero(self):
        eng = _make_engine()
        assert await eng._calculate_funding_score("ETH-USDT-SWAP") == 0.0

    @pytest.mark.asyncio
    async def test_configurable_thresholds(self):
        eng = _make_engine(funding_score_deadzone=0.0005, funding_score_saturation=0.002)
        eng._funding_cache["BTC-USDT-SWAP"] = {"funding_rate": 0.0004}
        assert await eng._calculate_funding_score() == 0.0


class TestVolatilityScore:
    @pytest.mark.asyncio
    async def test_flat_market_scores_negative(self):
        eng = _make_engine()
        eng._kline_cache["BTC-USDT-SWAP_1H"] = _klines_from_returns([0.0] * 30)
        assert await eng._calculate_volatility_score() == -1.0

    @pytest.mark.asyncio
    async def test_normal_band_is_zero(self):
        eng = _make_engine()
        # 交替 ±0.2% → std≈0.002 ∈ 正常带 (0.001, 0.004)
        eng._kline_cache["BTC-USDT-SWAP_1H"] = _klines_from_returns([0.002, -0.002] * 15)
        assert await eng._calculate_volatility_score() == 0.0

    @pytest.mark.asyncio
    async def test_elevated_vol_mid_score(self):
        eng = _make_engine()
        # std≈0.007 → raw_score=(0.007-0.004)/(0.004*1.5)=0.5
        # #254: 对数饱和 ⇒ 1-exp(-2*0.5) = 0.632
        eng._kline_cache["BTC-USDT-SWAP_1H"] = _klines_from_returns([0.007, -0.007] * 15)
        assert await eng._calculate_volatility_score() == pytest.approx(0.632, abs=0.05)

    @pytest.mark.asyncio
    async def test_extreme_vol_saturates_but_not_at_one(self):
        eng = _make_engine()
        # #254: 对数饱和接近 1.0 但永不等于 1.0（与线性饱和的区别）
        eng._kline_cache["BTC-USDT-SWAP_1H"] = _klines_from_returns([0.02, -0.02] * 15)
        score = await eng._calculate_volatility_score()
        assert 0.95 < score < 1.0, f"极高波动应接近 1.0 但不等于，实际 {score}"

    @pytest.mark.asyncio
    async def test_insufficient_klines_returns_zero(self):
        eng = _make_engine()
        eng._kline_cache["BTC-USDT-SWAP_1H"] = _klines_from_returns([0.01] * 5)
        assert await eng._calculate_volatility_score() == 0.0

    @pytest.mark.asyncio
    async def test_dict_klines_supported(self):
        eng = _make_engine()
        eng._kline_cache["BTC-USDT-SWAP_1H"] = [
            {"close": 100.0 * (1.002 if i % 2 else 0.998)} for i in range(30)
        ]
        assert await eng._calculate_volatility_score() == 0.0


class TestCrisisRegimeReachable:
    """钉住新刻度下危机状态可被真实量级输入触发。"""

    def test_funding_crush_reachable_at_realistic_extreme_rate(self):
        eng = _make_engine()
        # |blended|≈0.0007（7 倍常规费率）→ score≈0.625 > 0.5+0.08 迟滞带
        scores = {
            "trend": 0.0, "volatility": 0.0, "funding_rate": 0.625,
            "liquidity": 0.9, "momentum": 0.0, "sentiment": 0.0,
        }
        regime, *_ = eng._resolve_regime(scores)
        assert regime == MarketRegime.FUNDING_CRUSH

    def test_extreme_volatility_reachable_at_realistic_1pct_hourly(self):
        eng = _make_engine()
        # realized≈0.008（0.8% 小时级 std）→ score≈0.667…；取 0.7 > 0.6+0.08 迟滞带
        scores = {
            "trend": 0.0, "volatility": 0.7, "funding_rate": 0.0,
            "liquidity": 0.9, "momentum": 0.0, "sentiment": 0.0,
        }
        regime, *_ = eng._resolve_regime(scores)
        assert regime == MarketRegime.EXTREME_VOLATILITY

    def test_normal_market_stays_range_bound(self):
        eng = _make_engine()
        # 常态：funding 0.0001 以下 → 0；realized 0.002 → 0；趋势/动量弱 → range
        scores = {
            "trend": 0.05, "volatility": 0.0, "funding_rate": 0.0,
            "liquidity": 0.9, "momentum": -0.05, "sentiment": 0.0,
        }
        regime, *_ = eng._resolve_regime(scores)
        assert regime == MarketRegime.RANGE_BOUND


class TestPerSymbolVolThresholdOverride:
    """山寨常态波动被误判 extreme_volatility 的修正（2026-10-19，取证驱动）。

    实测 24h 1H 已实现 std：BTC 0.29% / ETH 0.52% / XRP 0.60% / SUI 0.92% / ARB 1.06%。
    全局 high=0.004 使 ARB/SUI 得分 +0.8~+1.0，越过 extreme_vol_threshold=0.6，
    RegimeGate 判 high-risk 拦下 grid 开仓（生产 [FUNNEL] reject gate=regime_gate 实据）。
    """

    @pytest.mark.asyncio
    async def test_alt_override_raises_normal_band_ceiling(self):
        eng = _make_engine(vol_score_high_threshold_overrides={"ARB-USDT-SWAP": 0.011})
        # ARB 常态 1H std≈1.0% 低于覆盖值 1.1% → 回到正常带 0
        eng._kline_cache["ARB-USDT-SWAP_1H"] = _klines_from_returns([0.010, -0.010] * 15)
        assert await eng._calculate_volatility_score("ARB-USDT-SWAP") == 0.0

    @pytest.mark.asyncio
    async def test_unlisted_symbol_keeps_global_scale(self):
        eng = _make_engine(vol_score_high_threshold_overrides={"ARB-USDT-SWAP": 0.011})
        # BTC 未覆盖 → 仍用全局 0.004，1.0% 小时级波动
        # #254: 对数饱和 ⇒ raw_score=1.0, log_sat=1-exp(-2)=0.865
        eng._kline_cache["BTC-USDT-SWAP_1H"] = _klines_from_returns([0.010, -0.010] * 15)
        assert await eng._calculate_volatility_score("BTC-USDT-SWAP") == pytest.approx(0.865, abs=0.05)

    @pytest.mark.asyncio
    async def test_alt_override_still_flags_real_crisis(self):
        eng = _make_engine(vol_score_high_threshold_overrides={"ARB-USDT-SWAP": 0.011})
        # 真实危机（3% 小时级 std）在覆盖后仍接近饱和
        # #254: 对数饱和 ⇒ raw_score=1.15, log_sat=1-exp(-2.3)=0.900
        eng._kline_cache["ARB-USDT-SWAP_1H"] = _klines_from_returns([0.03, -0.03] * 15)
        score = await eng._calculate_volatility_score("ARB-USDT-SWAP")
        assert 0.85 < score < 1.0, f"危机仍应接近饱和，实际 {score}"

    @pytest.mark.asyncio
    async def test_override_key_uppercased_and_absent_is_empty_map(self):
        eng = _make_engine(vol_score_high_threshold_overrides={"arb-usdt-swap": 0.011})
        assert eng._vol_score_high_threshold_overrides["ARB-USDT-SWAP"] == 0.011
        assert _make_engine()._vol_score_high_threshold_overrides == {}
