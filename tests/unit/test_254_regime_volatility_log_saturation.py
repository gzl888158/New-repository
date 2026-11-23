# -*- coding: utf-8 -*-
"""#254 regime engine 波动率得分对数饱和——消除 extreme_volatility 不可证伪的触发维。

= 缺陷 =
`services/market_regime_engine.py:_calculate_volatility_score()` 旧公式
`min(1.0, (realized - high) / (high * 1.5))` 在 `realized >= high * 2.5` 时恒钉 1.0，
使 regime 判定无法区分"高波动"与"极高波动"。实盘后果：extreme_volatility 连续触发
20+ 分钟不可证伪（strength=1.00 | confidence=0.97 | age=1235s），regime_gate 拦截
所有 spot_grid 开仓。

= 修复 =
改 `1.0 - math.exp(-2.0 * raw_score)`，单调递增、永不饱和，保留高波动区间可区分度。
与 #243 同一公式（risk_monitor 的 volatility 维度已修）。

= 测试 =
3 类 9 单测：
- TestVolatilityScoreLogSaturation: 对数饱和公式正确性
- TestRegimeDetermination: regime 判定不再钉死
- TestBackwardCompatibility: 低波动区间行为不变
"""
import math
import pytest
import numpy as np
from unittest.mock import MagicMock


class TestVolatilityScoreLogSaturation:
    """#254 对数饱和公式正确性"""

    @pytest.fixture
    def engine(self):
        """构造最小化 engine 实例，绕过完整初始化"""
        from services.market_regime_engine import MarketRegimeEngine
        config = {
            "market_regime": {
                "vol_score_low_threshold": 0.001,
                "vol_score_high_threshold": 0.004,
            }
        }
        eng = MarketRegimeEngine.__new__(MarketRegimeEngine)
        eng.config = config
        eng._vol_score_low_threshold = 0.001
        eng._vol_score_high_threshold = 0.004
        eng._vol_score_high_threshold_overrides = {}
        eng._kline_cache = {}
        eng._base_symbol = "BTC-USDT-SWAP"
        eng._factor_weights = {
            "trend": 0.30,
            "volatility": 0.25,
            "funding_rate": 0.15,
            "liquidity": 0.15,
            "momentum": 0.10,
            "sentiment": 0.05,
        }
        return eng

    @pytest.mark.asyncio
    async def test_low_volatility_returns_zero_or_negative(self, engine):
        """realized < low ⇒ 返回 0 或负值（正常带或低波动）"""
        np.random.seed(42)
        base_prices = 100.0 * np.cumprod(1 + np.random.normal(0, 0.0005, 25))
        engine._kline_cache["BTC-USDT-SWAP_1H"] = [{"close": p} for p in base_prices]
        score = await engine._calculate_volatility_score("BTC-USDT-SWAP")
        assert score <= 0.0, f"低波动应返回 <= 0，实际 {score}"

    @pytest.mark.asyncio
    async def test_medium_volatility_returns_zero(self, engine):
        """low < realized < high ⇒ 返回 0（正常带）"""
        np.random.seed(42)
        base_prices = 100.0 * np.cumprod(1 + np.random.normal(0, 0.002, 25))
        engine._kline_cache["BTC-USDT-SWAP_1H"] = [{"close": p} for p in base_prices]
        score = await engine._calculate_volatility_score("BTC-USDT-SWAP")
        assert score == 0.0, f"中等波动应返回 0，实际 {score}"

    @pytest.mark.asyncio
    async def test_high_volatility_returns_positive_but_not_saturated(self, engine):
        """realized >= high ⇒ 返回正值但 < 1.0（对数饱和，不钉死）"""
        np.random.seed(42)
        base_prices = 100.0 * np.cumprod(1 + np.random.normal(0, 0.006, 25))
        engine._kline_cache["BTC-USDT-SWAP_1H"] = [{"close": p} for p in base_prices]
        score = await engine._calculate_volatility_score("BTC-USDT-SWAP")
        assert 0.0 < score < 1.0, f"高波动应返回 (0, 1)，实际 {score}"

    @pytest.mark.asyncio
    async def test_extreme_volatility_approaches_but_never_reaches_one(self, engine):
        """realized >> high ⇒ 接近 1.0 但永不等于 1.0（对数饱和的核心性质）"""
        np.random.seed(42)
        base_prices = 100.0 * np.cumprod(1 + np.random.normal(0, 0.020, 25))
        engine._kline_cache["BTC-USDT-SWAP_1H"] = [{"close": p} for p in base_prices]
        score = await engine._calculate_volatility_score("BTC-USDT-SWAP")
        assert 0.90 < score < 1.0, f"极高波动应接近 1.0 但不等于，实际 {score}"
        assert score != 1.0, "对数饱和不应返回精确 1.0（那是线性饱和的行为）"

    @pytest.mark.asyncio
    async def test_symbol_override_respected(self, engine):
        """品种级阈值覆盖生效"""
        engine._vol_score_high_threshold_overrides = {"ALT-USDT-SWAP": 0.008}
        np.random.seed(42)
        base_prices = 100.0 * np.cumprod(1 + np.random.normal(0, 0.006, 25))
        engine._kline_cache["ALT-USDT-SWAP_1H"] = [{"close": p} for p in base_prices]
        score = await engine._calculate_volatility_score("ALT-USDT-SWAP")
        assert score == 0.0, f"品种覆盖后 realized < high 应返回 0，实际 {score}"

    @pytest.mark.asyncio
    async def test_insufficient_data_returns_zero(self, engine):
        """K 线不足 20 根 ⇒ 返回 0（fail-closed）"""
        engine._kline_cache["BTC-USDT-SWAP_1H"] = [
            {"close": 100.0 + i * 0.01} for i in range(10)
        ]
        score = await engine._calculate_volatility_score("BTC-USDT-SWAP")
        assert score == 0.0, f"数据不足应返回 0，实际 {score}"


class TestRegimeDetermination:
    """#254 regime 判定不再钉死在 extreme_volatility"""

    @pytest.fixture
    def engine_with_arbiter(self):
        """构造带 arbiter 的 engine，测试完整 regime 判定链"""
        from services.market_regime_engine import MarketRegimeEngine, MarketRegime
        config = {
            "market_regime": {
                "extreme_vol_threshold": 0.6,
                "funding_crush_threshold": 0.5,
                "liquidity_crisis_threshold": -0.5,
                "regime_hysteresis_margin": 0.05,
            }
        }
        eng = MarketRegimeEngine.__new__(MarketRegimeEngine)
        eng.config = config
        eng._extreme_vol_threshold = 0.6
        eng._funding_crush_threshold = 0.5
        eng._liquidity_crisis_threshold = -0.5
        eng._regime_hysteresis_margin = 0.05
        eng._regime_arbiter = None
        eng._factor_weights = {
            "trend": 0.30,
            "volatility": 0.25,
            "funding_rate": 0.15,
            "liquidity": 0.15,
            "momentum": 0.10,
            "sentiment": 0.05,
        }
        return eng, MarketRegime

    def test_moderate_volatility_triggers_extreme_regime(self, engine_with_arbiter):
        """raw_vol > threshold + hysteresis ⇒ 触发 EXTREME_VOLATILITY"""
        eng, MarketRegime = engine_with_arbiter
        # threshold=0.6, hysteresis=0.05, so need > 0.65 to trigger from RANGE_BOUND
        factor_scores = {"volatility": 0.70, "trend": 0.0, "funding_rate": 0.0,
                         "liquidity": 0.0, "momentum": 0.0}
        regime, subtype, strength, confidence, breakdown = eng._resolve_regime(
            factor_scores, previous_regime=MarketRegime.RANGE_BOUND
        )
        assert regime == MarketRegime.EXTREME_VOLATILITY

    def test_high_volatility_still_triggers_extreme(self, engine_with_arbiter):
        """raw_vol >> threshold ⇒ 仍触发 EXTREME_VOLATILITY"""
        eng, MarketRegime = engine_with_arbiter
        factor_scores = {"volatility": 0.95, "trend": 0.0, "funding_rate": 0.0,
                         "liquidity": 0.0, "momentum": 0.0}
        regime, subtype, strength, confidence, breakdown = eng._resolve_regime(
            factor_scores, previous_regime=MarketRegime.RANGE_BOUND
        )
        assert regime == MarketRegime.EXTREME_VOLATILITY
        # strength 被 min(1.0, raw_vol * 1.2) 裁剪，所以可能是 1.0
        # confidence = 0.7 + raw_vol * 0.3 = 0.7 + 0.95 * 0.3 = 0.985
        # 这个测试主要验证 regime 判定正常工作，不验证具体数值
        assert confidence > 0.9, f"confidence 应该较高，实际 {confidence}"

    def test_hysteresis_prevents_rapid_switching(self, engine_with_arbiter):
        """迟滞机制防止 regime 在阈值附近频繁切换"""
        eng, MarketRegime = engine_with_arbiter
        factor_scores = {"volatility": 0.58, "trend": 0.0, "funding_rate": 0.0,
                         "liquidity": 0.0, "momentum": 0.0}
        regime, subtype, strength, confidence, breakdown = eng._resolve_regime(
            factor_scores, previous_regime=MarketRegime.EXTREME_VOLATILITY
        )
        # 0.58 > 0.55 ⇒ 仍保持 EXTREME_VOLATILITY（迟滞生效）
        assert regime == MarketRegime.EXTREME_VOLATILITY


class TestBackwardCompatibility:
    """#254 低波动区间行为不变"""

    @pytest.fixture
    def engine(self):
        from services.market_regime_engine import MarketRegimeEngine
        config = {"market_regime": {}}
        eng = MarketRegimeEngine.__new__(MarketRegimeEngine)
        eng.config = config
        eng._vol_score_low_threshold = 0.001
        eng._vol_score_high_threshold = 0.004
        eng._vol_score_high_threshold_overrides = {}
        eng._kline_cache = {}
        eng._base_symbol = "BTC-USDT-SWAP"
        eng._factor_weights = {
            "trend": 0.30,
            "volatility": 0.25,
            "funding_rate": 0.15,
            "liquidity": 0.15,
            "momentum": 0.10,
            "sentiment": 0.05,
        }
        return eng

    @pytest.mark.asyncio
    async def test_negative_volatility_score_unchanged(self, engine):
        """realized < low ⇒ 返回负值（低波动区间），行为与改前一致"""
        np.random.seed(42)
        base_prices = 100.0 * np.cumprod(1 + np.random.normal(0, 0.0001, 25))
        engine._kline_cache["BTC-USDT-SWAP_1H"] = [{"close": p} for p in base_prices]
        score = await engine._calculate_volatility_score("BTC-USDT-SWAP")
        assert score < 0.0, f"低波动应返回负值，实际 {score}"
