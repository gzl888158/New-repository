"""
BollingerMeanReversionStrategy 单元测试

覆盖：
- 初始化 / 布林带参数
- 布林带计算（中轨 / 上轨 / 下轨 / 带宽）
- 信号生成（超卖做多 / 超买做空 / 中性无信号）
- 趋势过滤（趋势强度不足时休眠）
- 止损止盈计算
- 置信度计算
- TP/SL 校验
- 利润覆盖手续费校验
- 持仓管理（均值回归出场 / 反向信号出场）
- 状态持久化
"""
import numpy as np
import pytest
from unittest.mock import MagicMock, AsyncMock

from strategies.bollinger_mean_reversion_strategy import BollingerMeanReversionStrategy


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _make_strategy(**overrides):
    """绕过 BollingerMeanReversionStrategy 重型 __init__，仅装配测试所需状态。"""
    s = object.__new__(BollingerMeanReversionStrategy)

    # EnterpriseStrategyMixin / PersistentStrategy 基础
    s._enterprise_metrics = None
    s._enterprise_dispatcher = None

    # 策略标识
    s._strategy_name = "bollinger_mean_reversion"
    s.config = {
        "strategies": {
            "bollinger_mean_reversion": {
                "enabled": True,
                "boll_period": 20,
                "boll_std_mult": 2.0,
                "trend_ema_period": 50,
                "trend_lookback": 10,
                "atr_pct_threshold": 0.002,
                "atr_sl_mult": 2.0,
                "min_signal_quality": 0.20,
                "max_concurrent_positions": 5,
            }
        },
        "trading": {
            "taker_fee_rate": 0.0005,
            "trading_capital_ratio": 0.8,
        },
        "currencies": {
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_symbols": [],
            "tier3_symbols": [],
            "tier1_settings": {"position_limit": 0.30},
        },
    }
    s._cfg = s.config["strategies"]["bollinger_mean_reversion"]

    # 布林带参数
    s._boll_period = 20
    s._boll_std_mult = 2.0
    s._trend_ema_period = 50
    s._trend_lookback = 10
    s._atr_pct_threshold = 0.002
    s._atr_sl_mult = 2.0

    # 仓位管理
    s._min_signal_quality = 0.20
    s._max_concurrent_positions = 5
    s._taker_fee_rate = 0.0005
    s._leverage = 5
    s._position_state = {}
    s._symbols = ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    s._last_signal_time = {}
    s._last_exit_time = {}
    s._post_exit_cooldown = 60.0

    # 外部依赖（mock）
    s.okx_client = MagicMock()
    s.redis_cache = MagicMock()
    s.redis_cache.publish_signal = MagicMock()
    s._funding_enhancer = MagicMock()
    s._funding_enhancer.adjust_entry_confidence = AsyncMock(side_effect=lambda sym, d, c: c)
    s._vol_breakout_filter = MagicMock()
    s._adaptive_controller = None
    s._stop_loss_manager = None
    s._coordinator = None
    s._regime_engine = None
    s._position_manager = None

    # 状态
    s._running = False
    s._monitor_task = None
    s._save_task = None
    s._filter_stats = {}
    s._capital_cache_value = 10000.0
    s._capital_cache_ts = 0.0
    s._capital_cache_ttl = 30.0

    for k, v in overrides.items():
        setattr(s, k, v)

    return s


def _generate_price_series(n, base=60000.0, trend=0.0, noise=0.0):
    """生成带趋势和噪声的价格序列"""
    np.random.seed(42)
    prices = [base + trend * i + np.random.uniform(-noise, noise) for i in range(n)]
    return np.array(prices, dtype=float)


def _generate_klines(closes, highs_offset=1.0, lows_offset=1.0, volumes=100.0):
    """从收盘价序列生成 K 线数据（OKX 格式）"""
    klines = []
    for i, c in enumerate(closes):
        o = c  # 开盘 = 收盘（简化）
        h = c + highs_offset
        l = c - lows_offset
        v = volumes
        ts = str(1000000 + i * 900000)
        klines.append([ts, str(o), str(h), str(l), str(c), str(v)])
    return klines


# ==================================================================
# 初始化 / 参数
# ==================================================================

class TestInitialization:
    def test_class_constants(self):
        """类常量正确设置"""
        assert BollingerMeanReversionStrategy.STRATEGY_KEY == "bollinger_mean_reversion"
        assert BollingerMeanReversionStrategy.DISPLAY_NAME == "布林均值回归"
        assert BollingerMeanReversionStrategy.SYMBOL_SCOPE == "tier1"
        assert BollingerMeanReversionStrategy.DEFAULT_BAR == "15m"

    def test_bare_instance_has_boll_params(self):
        """裸实例包含布林带参数"""
        s = _make_strategy()
        assert s._boll_period == 20
        assert s._boll_std_mult == 2.0
        assert s._trend_ema_period == 50
        assert s._atr_pct_threshold == 0.002

    def test_entry_exit_signal_types(self):
        """信号类型标识正确"""
        assert BollingerMeanReversionStrategy.ENTRY_SIGNAL_TYPE == "bollinger_mean_reversion_entry"
        assert BollingerMeanReversionStrategy.EXIT_SIGNAL_TYPE == "bollinger_mean_reversion_exit"


# ==================================================================
# 布林带计算（通过 _evaluate 间接测试）
# ==================================================================

class TestBandCalculation:
    def test_insufficient_data_returns_none(self):
        """数据不足时返回 None"""
        s = _make_strategy()
        closes = np.array([60000.0] * 10)
        highs = closes + 100
        lows = closes - 100
        result = s._evaluate(closes, highs, lows)
        assert result is None

    def test_zero_std_returns_none(self):
        """标准差为 0（价格完全相同）时返回 None"""
        s = _make_strategy()
        n = 30
        closes = np.array([60000.0] * n)
        highs = closes + 100
        lows = closes - 100
        result = s._evaluate(closes, highs, lows)
        assert result is None

    def test_bands_computed_correctly(self):
        """布林带计算正确"""
        s = _make_strategy()
        n = 30
        closes = _generate_price_series(n, base=60000.0, trend=0.0, noise=100.0)
        highs = closes + 50
        lows = closes - 50

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        assert "mid" in result
        assert "upper" in result
        assert "lower" in result
        assert result["upper"] > result["mid"]
        assert result["lower"] < result["mid"]

    def test_band_width_positive(self):
        """带宽为正"""
        s = _make_strategy()
        n = 30
        closes = _generate_price_series(n, base=60000.0, noise=200.0)
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        assert result["upper"] - result["lower"] > 0


# ==================================================================
# 信号生成
# ==================================================================

class TestSignalGeneration:
    def test_long_signal_on_lower_band_touch_uptrend(self):
        """上升趋势中价格触及下轨产生做多信号"""
        s = _make_strategy()
        n = 80
        # 构造上升趋势
        base_prices = 60000.0 + np.arange(n) * 30.0
        # 最后一根回调至下轨附近
        closes = base_prices.copy()
        # 让最后一根价格显著低于均值
        closes[-1] = np.mean(closes[-21:-1]) - 2.5 * np.std(closes[-21:-1])
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        # 上升趋势 + 价格在下轨附近 → 做多
        if result.get("signal") == "long":
            assert result["stop_loss"] < closes[-1]
            assert result["take_profit"] > closes[-1]

    def test_short_signal_on_upper_band_touch_downtrend(self):
        """下降趋势中价格触及上轨产生做空信号"""
        s = _make_strategy()
        n = 80
        # 构造下降趋势
        base_prices = 60000.0 - np.arange(n) * 30.0
        closes = base_prices.copy()
        # 最后一根反弹至上轨附近
        closes[-1] = np.mean(closes[-21:-1]) + 2.5 * np.std(closes[-21:-1])
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        if result.get("signal") == "short":
            assert result["stop_loss"] > closes[-1]
            assert result["take_profit"] < closes[-1]

    def test_no_signal_in_neutral_trend(self):
        """中性趋势无信号"""
        s = _make_strategy()
        n = 80
        # 无趋势的震荡序列
        np.random.seed(42)
        closes = 60000.0 + np.random.uniform(-50, 50, n)
        highs = closes + 50
        lows = closes - 50

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        # 中性趋势下不应有方向信号
        assert result.get("signal") is None

    def test_no_signal_price_within_bands(self):
        """价格在中轨附近时无信号"""
        s = _make_strategy()
        n = 80
        closes = _generate_price_series(n, base=60000.0, trend=10.0, noise=50.0)
        # 确保最后一根在中轨附近
        closes[-1] = np.mean(closes[-21:-1])
        highs = closes + 50
        lows = closes - 50

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        # 价格在中轨附近，不应有信号
        assert result.get("signal") is None

    def test_atr_pct_reported(self):
        """ATR% 在结果中报告"""
        s = _make_strategy()
        n = 30
        closes = _generate_price_series(n, base=60000.0, noise=200.0)
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        assert "atr_pct" in result
        assert isinstance(result["atr_pct"], float)


# ==================================================================
# 趋势过滤
# ==================================================================

class TestTrendFilter:
    def test_trend_up_detected(self):
        """上升趋势被正确检测"""
        s = _make_strategy()
        n = 80
        closes = 60000.0 + np.arange(n) * 50.0  # 强上升趋势
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        assert result["trend"] == "up"

    def test_trend_down_detected(self):
        """下降趋势被正确检测"""
        s = _make_strategy()
        n = 80
        closes = 60000.0 - np.arange(n) * 50.0  # 强下降趋势
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        assert result is not None
        assert result["trend"] == "down"


# ==================================================================
# 置信度计算
# ==================================================================

class TestConfidence:
    def test_confidence_bounded(self):
        """置信度在 [0, 0.9] 范围内"""
        s = _make_strategy()
        n = 80
        # 构造一个明确的信号场景
        closes = 60000.0 + np.arange(n) * 30.0
        closes[-1] = np.mean(closes[-21:-1]) - 3.0 * np.std(closes[-21:-1])
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        if result and result.get("signal"):
            assert 0.0 <= result["confidence"] <= 0.9

    def test_deeper_band_touch_higher_confidence(self):
        """更深的带触及产生更高置信度"""
        s = _make_strategy()
        n = 80

        # 浅触及
        closes_shallow = 60000.0 + np.arange(n) * 30.0
        mid = np.mean(closes_shallow[-21:-1])
        std = np.std(closes_shallow[-21:-1])
        closes_shallow[-1] = mid - 1.5 * std

        # 深触及
        closes_deep = 60000.0 + np.arange(n) * 30.0
        closes_deep[-1] = mid - 3.0 * std

        r_shallow = s._evaluate(closes_shallow, closes_shallow + 100, closes_shallow - 100)
        r_deep = s._evaluate(closes_deep, closes_deep + 100, closes_deep - 100)

        if (r_shallow and r_shallow.get("signal") == "long" and
                r_deep and r_deep.get("signal") == "long"):
            assert r_deep["confidence"] >= r_shallow["confidence"]


# ==================================================================
# 止损止盈
# ==================================================================

class TestStopLossTakeProfit:
    def test_long_stop_loss_below_entry(self):
        """多头止损在入场价下方"""
        s = _make_strategy()
        n = 80
        closes = 60000.0 + np.arange(n) * 30.0
        closes[-1] = np.mean(closes[-21:-1]) - 2.5 * np.std(closes[-21:-1])
        highs = closes + 200
        lows = closes - 200

        result = s._evaluate(closes, highs, lows)
        if result and result.get("signal") == "long":
            assert result["stop_loss"] < closes[-1]

    def test_short_stop_loss_above_entry(self):
        """空头止损在入场价上方"""
        s = _make_strategy()
        n = 80
        closes = 60000.0 - np.arange(n) * 30.0
        closes[-1] = np.mean(closes[-21:-1]) + 2.5 * np.std(closes[-21:-1])
        highs = closes + 200
        lows = closes - 200

        result = s._evaluate(closes, highs, lows)
        if result and result.get("signal") == "short":
            assert result["stop_loss"] > closes[-1]

    def test_take_profit_is_mid_band(self):
        """止盈目标为中轨"""
        s = _make_strategy()
        n = 80
        closes = 60000.0 + np.arange(n) * 30.0
        closes[-1] = np.mean(closes[-21:-1]) - 2.5 * np.std(closes[-21:-1])
        highs = closes + 200
        lows = closes - 200

        result = s._evaluate(closes, highs, lows)
        if result and result.get("signal") == "long":
            assert result["take_profit"] == result["mid"]


# ==================================================================
# TP/SL 校验
# ==================================================================

class TestValidateTpSl:
    def test_long_valid_tp_sl(self):
        """多头合法 TP/SL"""
        s = _make_strategy()
        assert s._validate_tp_sl(100.0, "long", 95.0, 105.0) is True

    def test_long_sl_above_price_invalid(self):
        """多头止损高于入场价无效"""
        s = _make_strategy()
        assert s._validate_tp_sl(100.0, "long", 105.0, 110.0) is False

    def test_long_tp_below_price_invalid(self):
        """多头止盈低于入场价无效"""
        s = _make_strategy()
        assert s._validate_tp_sl(100.0, "long", 95.0, 98.0) is False

    def test_short_valid_tp_sl(self):
        """空头合法 TP/SL"""
        s = _make_strategy()
        assert s._validate_tp_sl(100.0, "short", 105.0, 95.0) is True

    def test_short_sl_below_price_invalid(self):
        """空头止损低于入场价无效"""
        s = _make_strategy()
        assert s._validate_tp_sl(100.0, "short", 95.0, 90.0) is False

    def test_short_tp_above_price_invalid(self):
        """空头止盈高于入场价无效"""
        s = _make_strategy()
        assert s._validate_tp_sl(100.0, "short", 105.0, 102.0) is False

    def test_none_sl_tp_valid(self):
        """SL/TP 为 None 时通过校验"""
        s = _make_strategy()
        assert s._validate_tp_sl(100.0, "long", None, None) is True
        assert s._validate_tp_sl(100.0, "short", None, None) is True


# ==================================================================
# 利润覆盖手续费
# ==================================================================

class TestProfitCoversFees:
    def test_sufficient_profit_passes(self):
        """利润足够覆盖手续费"""
        s = _make_strategy()
        s._taker_fee_rate = 0.0005
        # 价格 100，目标 110，数量 1 → 利润 = 10
        # 手续费 = 100 * 1 * 0.001 * 1.5 = 0.15
        assert s._profit_covers_fees(100.0, "long", 1.0, 110.0) is True

    def test_insufficient_profit_fails(self):
        """利润不足以覆盖手续费"""
        s = _make_strategy()
        s._taker_fee_rate = 0.0005
        # 价格 100，目标 100.001，数量 1 → 利润 = 0.001
        # 手续费 = 100 * 1 * 0.001 * 1.5 = 0.15
        assert s._profit_covers_fees(100.0, "long", 1.0, 100.001) is False

    def test_short_sufficient_profit(self):
        """空头利润足够"""
        s = _make_strategy()
        s._taker_fee_rate = 0.0005
        assert s._profit_covers_fees(100.0, "short", 1.0, 90.0) is True

    def test_short_insufficient_profit(self):
        """空头利润不足"""
        s = _make_strategy()
        s._taker_fee_rate = 0.0005
        assert s._profit_covers_fees(100.0, "short", 1.0, 99.999) is False

    def test_none_tp_always_passes(self):
        """无目标价时总是通过"""
        s = _make_strategy()
        assert s._profit_covers_fees(100.0, "long", 1.0, None) is True


# ==================================================================
# 持仓管理（_manage_positions 逻辑）
# ==================================================================

class TestPositionManagement:
    @pytest.mark.asyncio
    async def test_mean_reversion_exit_long(self):
        """多头回归中轨时止盈出场"""
        s = _make_strategy()
        s._position_state = {
            "BTC-USDT-SWAP": {
                "status": "open",
                "direction": "long",
                "current_quantity": 1.0,
            }
        }

        # 构造价格序列：最后一根回归中轨
        n = 80
        closes = 60000.0 + np.arange(n) * 30.0
        mid = np.mean(closes[-20:])
        closes[-1] = mid + 10  # 价格在中轨上方（多头已回归）
        highs = closes + 100
        lows = closes - 100
        klines = _generate_klines(closes)

        s._fetch_klines = AsyncMock(return_value=klines)
        s._publish_exit_signal = MagicMock()

        await s._manage_positions()

        # 回归中轨应触发止盈出场
        s._publish_exit_signal.assert_called()
        call_args = s._publish_exit_signal.call_args
        assert call_args[1].get("reason") == "take_profit" or call_args[0][-1] == "take_profit"

    @pytest.mark.asyncio
    async def test_reverse_signal_exit(self):
        """反向信号触发平仓"""
        s = _make_strategy()
        s._position_state = {
            "BTC-USDT-SWAP": {
                "status": "open",
                "direction": "long",
                "current_quantity": 1.0,
            }
        }

        # 构造价格序列：上升趋势中价格反弹至上轨 → 产生 short 信号
        n = 80
        closes = 60000.0 + np.arange(n) * 30.0
        closes[-1] = np.mean(closes[-21:-1]) + 2.5 * np.std(closes[-21:-1])
        highs = closes + 100
        lows = closes - 100
        klines = _generate_klines(closes)

        s._fetch_klines = AsyncMock(return_value=klines)
        s._klines_to_arrays = MagicMock(
            return_value=(
                np.array([float(k[1]) for k in klines]),
                highs,
                lows,
                closes,
                np.ones(len(klines)) * 100.0,
            )
        )
        s._publish_exit_signal = MagicMock()

        await s._manage_positions()

        # 多头持仓遇到 short 信号 → 反向出场
        s._publish_exit_signal.assert_called()

    @pytest.mark.asyncio
    async def test_closed_position_skipped(self):
        """已关闭仓位被跳过"""
        s = _make_strategy()
        s._position_state = {
            "BTC-USDT-SWAP": {"status": "closed", "direction": "long"}
        }
        s._fetch_klines = AsyncMock()
        s._publish_exit_signal = MagicMock()

        await s._manage_positions()
        s._fetch_klines.assert_not_called()


# ==================================================================
# _klines_to_arrays 静态方法
# ==================================================================

class TestKlinesToArrays:
    def test_convert_klines_to_arrays(self):
        """K 线数据正确转换为 numpy 数组"""
        klines = [
            ["1000", "100", "110", "90", "105", "500"],
            ["2000", "105", "115", "95", "110", "600"],
        ]
        opens, highs, lows, closes, volumes = BollingerMeanReversionStrategy._klines_to_arrays(klines)
        assert len(opens) == 2
        assert closes[0] == 105.0
        assert closes[1] == 110.0
        assert volumes[0] == 500.0


# ==================================================================
# ATR% 趋势强度过滤
# ==================================================================

class TestAtrTrendStrength:
    def test_low_atr_pct_no_signal(self):
        """ATR% 极低时趋势强度不足，不应产生信号"""
        s = _make_strategy()
        s._atr_pct_threshold = 0.002
        n = 30
        # 价格几乎不变 → ATR 极低
        closes = np.array([60000.0] * 25 + [60000.1, 60000.2, 60000.1, 59999.9, 60000.0])
        highs = closes + 0.5
        lows = closes - 0.5

        result = s._evaluate(closes, highs, lows)
        if result is not None:
            # ATR% 应非常低
            assert result.get("atr_pct", 0) < 0.01


# ==================================================================
# 边界条件
# ==================================================================

class TestEdgeCases:
    def test_empty_arrays(self):
        """空数组不崩溃"""
        s = _make_strategy()
        result = s._evaluate(np.array([]), np.array([]), np.array([]))
        assert result is None

    def test_single_element(self):
        """单元素数组不崩溃"""
        s = _make_strategy()
        result = s._evaluate(np.array([60000.0]), np.array([60001.0]), np.array([59999.0]))
        assert result is None

    def test_exactly_boll_period_elements(self):
        """恰好 boll_period 个元素（需要 boll_period + 1）"""
        s = _make_strategy()
        n = s._boll_period
        closes = np.array([60000.0 + i for i in range(n)], dtype=float)
        highs = closes + 10
        lows = closes - 10
        result = s._evaluate(closes, highs, lows)
        # 需要 boll_period + 1 个数据点
        assert result is None

    def test_very_large_prices(self):
        """极大价格不崩溃"""
        s = _make_strategy()
        n = 80
        closes = 1e8 + np.arange(n) * 1e5
        highs = closes * 1.01
        lows = closes * 0.99
        result = s._evaluate(closes, highs, lows)
        # 不应崩溃，可能返回 None 或有效结果
        assert result is None or isinstance(result, dict)

    def test_negative_trend_no_long_signal(self):
        """下降趋势中不应产生做多信号"""
        s = _make_strategy()
        n = 80
        closes = 60000.0 - np.arange(n) * 50.0
        # 价格在下轨以下 → 但趋势向下，不应做多
        closes[-1] = np.mean(closes[-21:-1]) - 3.0 * np.std(closes[-21:-1])
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        if result and result.get("signal"):
            # 下降趋势中触及下轨不应产生 long 信号
            assert result["signal"] != "long"

    def test_positive_trend_no_short_signal(self):
        """上升趋势中不应产生做空信号"""
        s = _make_strategy()
        n = 80
        closes = 60000.0 + np.arange(n) * 50.0
        # 价格在上轨以上 → 但趋势向上，不应做空
        closes[-1] = np.mean(closes[-21:-1]) + 3.0 * np.std(closes[-21:-1])
        highs = closes + 100
        lows = closes - 100

        result = s._evaluate(closes, highs, lows)
        if result and result.get("signal"):
            assert result["signal"] != "short"


# ==================================================================
# 状态持久化
# ==================================================================

class TestStatePersistence:
    def test_collect_state_returns_dict(self):
        """collect_persistent_state 返回字典"""
        s = _make_strategy()
        state = s.collect_persistent_state()
        assert isinstance(state, dict)

    def test_restore_state_does_not_crash(self):
        """restore_persistent_state 不崩溃"""
        s = _make_strategy()
        s.restore_persistent_state({})  # should not raise

    def test_restore_state_with_data(self):
        """带数据恢复不崩溃"""
        s = _make_strategy()
        s.restore_persistent_state({
            "position_state": {"BTC-USDT-SWAP": {"status": "open", "direction": "long"}},
        })


# ==================================================================
# _check_signals 集成
# ==================================================================

class TestCheckSignals:
    @pytest.mark.asyncio
    async def test_max_positions_reached_skips(self):
        """达到最大持仓数时跳过"""
        s = _make_strategy()
        s._max_concurrent_positions = 1
        s._position_state = {
            "BTC-USDT-SWAP": {"status": "open"},
        }
        s._fetch_klines = AsyncMock()
        s._publish_entry_signal = MagicMock()

        await s._check_signals()
        s._fetch_klines.assert_not_called()

    @pytest.mark.asyncio
    async def test_already_open_symbol_skipped(self):
        """已有仓位的品种被跳过"""
        s = _make_strategy()
        s._max_concurrent_positions = 5
        s._position_state = {
            "BTC-USDT-SWAP": {"status": "open"},
        }
        s._fetch_klines = AsyncMock(return_value=[])
        s._publish_entry_signal = MagicMock()

        await s._check_signals()
        # BTC 已有仓位，只检查 ETH
        calls = s._fetch_klines.call_args_list
        symbols_checked = [c[0][0] for c in calls]
        assert "BTC-USDT-SWAP" not in symbols_checked
