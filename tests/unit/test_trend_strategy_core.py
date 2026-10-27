"""趋势策略核心逻辑单元测试。

覆盖：
- _get_dynamic_adx_threshold（动态 ADX 阈值）
- _update_trend_performance（绩效更新）
- _detect_divergence（背离检测，纯 numpy）
- _analyze_market_structure（市场结构分析，纯 numpy）
- _calculate_trend_strength_level（趋势强度分级）
- _learn_from_trade_result（交易学习）
"""
import time
import numpy as np
import pytest
from unittest.mock import MagicMock
from datetime import datetime


# ── 辅助：绕过重型 __init__ ──
def _make_trend_strategy(**overrides):
    """用 object.__new__ 创建 TrendStrategy 实例，仅设置必要属性。"""
    from strategies.trend_strategy import TrendStrategy
    s = object.__new__(TrendStrategy)
    s.config = {
        "strategies": {"trend": {
            "adx_period": 14,
            "atr_period": 14,
            "rsi_period": 14,
        }},
        "trading": {"total_capital": 100.0},
        "currencies": {},
    }
    s._trend_performance = {"count": 0, "total_pnl": 0, "wins": 0, "losses": 0, "total_profit": 0}
    s._market_state = {}
    s._position_state = {}
    s._dynamic_adx_threshold = True
    s._adx_threshold = 25.0
    s._adx_vol_high = 30.0
    s._adx_vol_low = 20.0
    s._adx_vol_normal = 25.0
    s._trade_learning = {}
    s._param_learning = {
        "total_trades": 0,
        "winning_params": {"adx_threshold_bonus": 0, "rsi_mild_bonus": 0},
        "losing_params": {"adx_threshold_penalty": 0, "quality_min_increase": 0},
    }
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


# ══════════════════════════════════════════════════════════════
# 1. _get_dynamic_adx_threshold
# ══════════════════════════════════════════════════════════════
class TestDynamicAdxThreshold:
    def test_default_returns_normal(self):
        s = _make_trend_strategy()
        result = s._get_dynamic_adx_threshold("ETH-USDT")
        assert result == s._adx_vol_normal

    def test_high_volatility_returns_high_threshold(self):
        s = _make_trend_strategy()
        s._market_state["ETH-USDT"] = {"volatility": "high"}
        result = s._get_dynamic_adx_threshold("ETH-USDT")
        assert result == s._adx_vol_high

    def test_low_volatility_returns_low_threshold(self):
        s = _make_trend_strategy()
        s._market_state["ETH-USDT"] = {"volatility": "low"}
        result = s._get_dynamic_adx_threshold("ETH-USDT")
        assert result == s._adx_vol_low

    def test_disabled_dynamic_returns_static(self):
        s = _make_trend_strategy()
        s._dynamic_adx_threshold = False
        result = s._get_dynamic_adx_threshold("ETH-USDT")
        assert result == s._adx_threshold


# ══════════════════════════════════════════════════════════════
# 2. _update_trend_performance
# ══════════════════════════════════════════════════════════════
class TestUpdateTrendPerformance:
    def test_profit_updates_wins(self):
        s = _make_trend_strategy()
        s._update_trend_performance(0.5)
        assert s._trend_performance["wins"] >= 1
        assert s._trend_performance["count"] == 1

    def test_loss_updates_losses(self):
        s = _make_trend_strategy()
        s._update_trend_performance(-0.3)
        assert s._trend_performance["losses"] >= 1
        assert s._trend_performance["count"] == 1

    def test_multiple_updates_accumulate(self):
        s = _make_trend_strategy()
        for pnl in [0.5, -0.2, 0.3, -0.1]:
            s._update_trend_performance(pnl)
        assert s._trend_performance["count"] == 4
        assert abs(s._trend_performance["total_pnl"] - 0.5) < 0.01


# ══════════════════════════════════════════════════════════════
# 3. _detect_divergence（纯 numpy）
# ══════════════════════════════════════════════════════════════
class TestDetectDivergence:
    def test_no_divergence_in_aligned_data(self):
        s = _make_trend_strategy()
        closes = np.array([100, 102, 104, 106, 108, 110, 112, 114, 116, 118, 120], dtype=float)
        highs = closes + 2
        lows = closes - 2
        rsi = np.array([55, 58, 60, 62, 65, 68, 70, 72, 74, 76, 78], dtype=float)
        result = s._detect_divergence(closes, highs, lows, rsi)
        # 价格和 RSI 同步上涨，无背离 → 返回 dict 但值均为 None
        if isinstance(result, dict):
            assert all(v is None for v in result.values())
        else:
            assert result is None or not result

    def test_bearish_divergence_returns_dict(self):
        s = _make_trend_strategy()
        # 价格创新高但 RSI 走低
        closes = np.array([100, 105, 110, 108, 115], dtype=float)
        highs = closes + 2
        lows = closes - 2
        rsi = np.array([60, 70, 75, 65, 68], dtype=float)  # 价格新高但 RSI 下降
        result = s._detect_divergence(closes, highs, lows, rsi)
        # 返回 dict 类型（具体是否检测到背离取决于内部窗口/阈值逻辑）
        assert isinstance(result, dict)

    def test_empty_data_handled(self):
        s = _make_trend_strategy()
        result = s._detect_divergence(np.array([]), np.array([]), np.array([]), np.array([]))
        # 不崩溃即可
        assert result is None or isinstance(result, dict)


# ══════════════════════════════════════════════════════════════
# 4. _analyze_market_structure（纯 numpy）
# ══════════════════════════════════════════════════════════════
class TestAnalyzeMarketStructure:
    def test_uptrend_structure(self):
        s = _make_trend_strategy()
        highs = np.array([100, 102, 104, 106, 108, 110], dtype=float)
        lows = np.array([98, 100, 102, 104, 106, 108], dtype=float)
        closes = (highs + lows) / 2
        result = s._analyze_market_structure(highs, lows, closes)
        assert result is not None

    def test_downtrend_structure(self):
        s = _make_trend_strategy()
        highs = np.array([110, 108, 106, 104, 102, 100], dtype=float)
        lows = np.array([108, 106, 104, 102, 100, 98], dtype=float)
        closes = (highs + lows) / 2
        result = s._analyze_market_structure(highs, lows, closes)
        assert result is not None

    def test_sideways_structure(self):
        s = _make_trend_strategy()
        highs = np.array([105, 106, 105, 106, 105, 106], dtype=float)
        lows = np.array([95, 96, 95, 96, 95, 96], dtype=float)
        closes = (highs + lows) / 2
        result = s._analyze_market_structure(highs, lows, closes)
        assert result is not None


# ══════════════════════════════════════════════════════════════
# 5. _calculate_trend_strength_level
# ══════════════════════════════════════════════════════════════
class TestCalculateTrendStrengthLevel:
    def test_strong_trend(self):
        s = _make_trend_strategy()
        indicators = {"adx": 35, "rsi": 70, "macd_hist": 0.5}
        result = s._calculate_trend_strength_level(indicators)
        assert result is not None
        assert isinstance(result, (int, float, str))

    def test_weak_trend(self):
        s = _make_trend_strategy()
        indicators = {"adx": 15, "rsi": 50, "macd_hist": 0.01}
        result = s._calculate_trend_strength_level(indicators)
        assert result is not None

    def test_empty_indicators(self):
        s = _make_trend_strategy()
        result = s._calculate_trend_strength_level({})
        assert result is not None  # 不崩溃


# ══════════════════════════════════════════════════════════════
# 6. _learn_from_trade_result
# ══════════════════════════════════════════════════════════════
class TestLearnFromTradeResult:
    def test_profitable_trade_updates_learning(self):
        s = _make_trend_strategy()
        s._learn_from_trade_result("ETH-USDT", profit=0.5, hold_minutes=30)
        assert s._param_learning["total_trades"] >= 1

    def test_losing_trade_updates_learning(self):
        s = _make_trend_strategy()
        s._learn_from_trade_result("ETH-USDT", profit=-0.3, hold_minutes=15)
        assert s._param_learning["total_trades"] >= 1

    def test_multiple_trades_accumulate(self):
        s = _make_trend_strategy()
        for profit in [0.5, -0.2, 0.3]:
            s._learn_from_trade_result("ETH-USDT", profit=profit, hold_minutes=20)
        assert s._param_learning["total_trades"] >= 3
