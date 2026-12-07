"""#526 r126 深化交易策略：趋势相位门（EXHAUSTING 拒绝追单）测试。

覆盖：
1. 共享标尺 parity：wilder_adx 与 donchian 原实现逐位一致（golden 值冻结）；
   adx_prev 与「截断一根后的 ADX」恒等（Wilder 平滑无记忆前向性）。
2. wilder_rsi：手工小样本精确值 + 单调/常数性质 + 数据不足 fail-open。
3. classify_entry_phase：真实分类器在受控 ADX/RSI 输入下给出 EXHAUSTING；
   数据不足 → UNKNOWN（fail-open）。
4. 策略接线：EmaTrendStrategy / DonchianBreakoutStrategy 在 EXHAUSTING 时
   拒绝发布入场信号并记账；UNKNOWN 时照常发布（只收紧不放宽）。
"""
import asyncio
import random

import numpy as np
import pytest

from analysis.trend_phase import TrendPhase
from strategies._trend_indicators import (
    classify_entry_phase,
    wilder_adx,
    wilder_rsi,
)
from strategies.donchian_breakout_strategy import DonchianBreakoutStrategy
from strategies.ema_trend_strategy import EmaTrendStrategy

# seed=126 随机游走（n=90）下 donchian 原实现的 ADX 输出，改前冻结
GOLDEN_ADX_SEED126 = 13.6715726522


def _seed126_series(n: int = 90):
    rng = np.random.RandomState(126)
    closes = 100 + np.cumsum(rng.randn(n) * 0.9 + 0.15)
    highs = closes + rng.rand(n) * 1.2
    lows = closes - rng.rand(n) * 1.2
    return highs, lows, closes


def _klines(closes, highs=None, lows=None):
    highs = highs if highs is not None else [c + 1.0 for c in closes]
    lows = lows if lows is not None else [c - 1.0 for c in closes]
    return [[0, c, h, lo, c, 1.0] for c, h, lo in zip(closes, highs, lows)]


# ----------------------------------------------------------------------
# 1. ADX 共享标尺 parity
# ----------------------------------------------------------------------
class TestWilderAdxParity:
    def test_golden_value_seed126(self):
        highs, lows, closes = _seed126_series()
        info = wilder_adx(highs, lows, closes, 14)
        assert info["ok"] is True
        assert info["adx"] == pytest.approx(GOLDEN_ADX_SEED126, abs=1e-9)

    def test_donchian_delegation_matches(self):
        highs, lows, closes = _seed126_series()
        assert DonchianBreakoutStrategy._wilder_adx(highs, lows, closes, 14) == \
            pytest.approx(GOLDEN_ADX_SEED126, abs=1e-9)

    def test_adx_prev_equals_truncated_adx(self):
        highs, lows, closes = _seed126_series()
        full_prev = wilder_adx(highs, lows, closes, 14)["adx_prev"]
        truncated = wilder_adx(highs[:-1], lows[:-1], closes[:-1], 14)["adx"]
        assert full_prev == pytest.approx(truncated, abs=1e-12)

    def test_insufficient_data_sentinel(self):
        highs, lows, closes = _seed126_series(28)  # n == 2*period → 不足
        info = wilder_adx(highs, lows, closes, 14)
        assert info["ok"] is False
        assert info["adx"] == -1.0
        assert DonchianBreakoutStrategy._wilder_adx(highs, lows, closes, 14) == -1.0

    def test_nan_sentinel(self):
        highs, lows, closes = _seed126_series()
        highs[5] = np.nan
        assert wilder_adx(highs, lows, closes, 14)["ok"] is False
        assert DonchianBreakoutStrategy._wilder_adx(highs, lows, closes, 14) == -1.0


# ----------------------------------------------------------------------
# 2. Wilder RSI
# ----------------------------------------------------------------------
class TestWilderRsi:
    def test_hand_fixture_period2(self):
        # closes=[1,2,3,2,2,4], period=2 → rsi[2]=100, rsi[3]=50, rsi[4]=50, rsi[5]=90
        now, prev = wilder_rsi([1, 2, 3, 2, 2, 4], 2)
        assert now == pytest.approx(90.0)
        assert prev == pytest.approx(50.0)

    def test_monotonic_up_is_100(self):
        now, _ = wilder_rsi([float(i) for i in range(30)], 14)
        assert now == pytest.approx(100.0)

    def test_monotonic_down_is_0(self):
        now, _ = wilder_rsi([float(30 - i) for i in range(30)], 14)
        assert now == pytest.approx(0.0)

    def test_constant_is_50(self):
        now, _ = wilder_rsi([7.0] * 30, 14)
        assert now == pytest.approx(50.0)

    def test_insufficient_and_nan(self):
        assert wilder_rsi([1.0, 2.0, 3.0], 14) == (None, None)
        closes = [float(i) for i in range(30)]
        closes[3] = float("nan")
        assert wilder_rsi(closes, 14) == (None, None)


# ----------------------------------------------------------------------
# 3. classify_entry_phase：真实分类器 + fail-open
# ----------------------------------------------------------------------
class TestClassifyEntryPhase:
    def test_exhausting_via_real_classifier(self, monkeypatch):
        # 受控输入：ADX 32→30（拐头 ≥1），价格新高但 RSI 走低（顶背离）→ EXHAUSTING
        monkeypatch.setattr(
            "strategies._trend_indicators.wilder_adx",
            lambda *a, **k: {"ok": True, "adx": 30.0, "adx_prev": 32.0,
                             "plus_di": 45.0, "minus_di": 10.0},
        )
        monkeypatch.setattr(
            "strategies._trend_indicators.wilder_rsi",
            lambda *a, **k: (60.0, 70.0),
        )
        closes = [100.0 + i * 0.1 for i in range(40)]  # 价格新高
        info = classify_entry_phase(None, None, closes, "long")
        assert info["phase"] == TrendPhase.EXHAUSTING

    def test_holding_trend_not_blocked(self, monkeypatch):
        # ADX 上升且非拐头 → 非 EXHAUSTING（持续/加速均放行）
        monkeypatch.setattr(
            "strategies._trend_indicators.wilder_adx",
            lambda *a, **k: {"ok": True, "adx": 35.0, "adx_prev": 31.0,
                             "plus_di": 45.0, "minus_di": 10.0},
        )
        monkeypatch.setattr(
            "strategies._trend_indicators.wilder_rsi",
            lambda *a, **k: (80.0, 75.0),
        )
        closes = [100.0 + i * 0.1 for i in range(40)]
        info = classify_entry_phase(None, None, closes, "long")
        assert info["phase"] != TrendPhase.EXHAUSTING

    def test_insufficient_data_fail_open_unknown(self):
        closes = [100.0 + random.Random(1).random() for _ in range(10)]
        info = classify_entry_phase(None, None, closes, "long")
        assert info["phase"] == TrendPhase.UNKNOWN
        assert info["adx"] is None

    def test_real_series_smoke(self):
        highs, lows, closes = _seed126_series(120)
        info = classify_entry_phase(highs, lows, closes, "long")
        assert isinstance(info["phase"], TrendPhase)


# ----------------------------------------------------------------------
# 4. 策略接线：EXHAUSTING 拒绝 / UNKNOWN 放行
# ----------------------------------------------------------------------
def _ema_config(**overrides):
    cfg = {
        "currencies": {"tier1_symbols": ["BTC"]},
        "strategies": {
            "ema_trend": {
                "enabled": True,
                "timeframe": "15m",
                "ema_fast": 9,
                "ema_slow": 21,
                "atr_pct_threshold": 0.003,
                "min_signal_quality": 0.35,
                "leverage": 5,
                "max_concurrent_positions": 2,
                "capital_allocation": 0.1,
                "max_position_usdt": 15,
                "loop_interval_seconds": 60,
            },
        },
        "trading": {"min_hold_minutes": 5, "taker_fee_rate": 0.0005},
    }
    cfg["strategies"]["ema_trend"].update(overrides)
    return cfg


def _donchian_config(**overrides):
    cfg = {
        "currencies": {"tier1_symbols": ["BTC"]},
        "strategies": {
            "donchian_breakout": {
                "enabled": True,
                "timeframe": "15m",
                "donchian_period": 20,
                "atr_sl_multiplier": 2.0,
                "atr_tp_multiplier": 3.0,
                "atr_pct_threshold": 0.002,
                "min_signal_quality": 0.3,
                "leverage": 5,
                "max_concurrent_positions": 1,
                "capital_allocation": 0.1,
                "max_position_usdt": 15,
                "loop_interval_seconds": 60,
                "direction_mode": "breakout",
            },
        },
        "trading": {"min_hold_minutes": 5, "taker_fee_rate": 0.0005},
    }
    cfg["strategies"]["donchian_breakout"].update(overrides)
    return cfg


class TestEmaTrendPhaseGate:
    def _make_strategy(self):
        from unittest.mock import AsyncMock, MagicMock
        strategy = EmaTrendStrategy(_ema_config(), MagicMock(), MagicMock())
        strategy.okx_client.round_price_to_tick = lambda symbol, price: price
        closes = [100.0 + i * 0.01 for i in range(60)]
        strategy._fetch_klines = AsyncMock(return_value=_klines(closes))
        strategy._calculate_quantity = MagicMock(return_value=(1.0, 0.1))
        strategy._publish_entry_signal = MagicMock()
        strategy._funding_enhancer.adjust_entry_confidence = AsyncMock(
            side_effect=lambda symbol, direction, conf: conf)
        return strategy

    def test_exhausting_blocks_entry(self, monkeypatch):
        import strategies.ema_trend_strategy as mod
        strategy = self._make_strategy()
        monkeypatch.setattr(mod, "evaluate_ema_trend", lambda *a, **k: {
            "signal": "long", "confidence": 0.9,
            "stop_loss": 98.0, "take_profit": 103.0,
        })
        monkeypatch.setattr(mod, "classify_entry_phase", lambda *a, **k: {
            "phase": TrendPhase.EXHAUSTING, "adx": 30.0, "adx_prev": 32.0,
            "plus_di": 45.0, "minus_di": 10.0, "rsi": 60.0, "rsi_prev": 70.0,
        })
        asyncio.run(strategy._check_signals())
        strategy._publish_entry_signal.assert_not_called()
        assert strategy._phase_reject_count == 1

    def test_unknown_phase_passes(self, monkeypatch):
        import strategies.ema_trend_strategy as mod
        strategy = self._make_strategy()
        monkeypatch.setattr(mod, "evaluate_ema_trend", lambda *a, **k: {
            "signal": "long", "confidence": 0.9,
            "stop_loss": 98.0, "take_profit": 103.0,
        })
        monkeypatch.setattr(mod, "classify_entry_phase", lambda *a, **k: {
            "phase": TrendPhase.UNKNOWN, "adx": None, "adx_prev": None,
            "plus_di": None, "minus_di": None, "rsi": None, "rsi_prev": None,
        })
        asyncio.run(strategy._check_signals())
        strategy._publish_entry_signal.assert_called_once()
        assert strategy._phase_reject_count == 0

    def test_disabled_config_bypasses_gate(self, monkeypatch):
        import strategies.ema_trend_strategy as mod
        from unittest.mock import AsyncMock, MagicMock
        strategy = EmaTrendStrategy(_ema_config(phase_filter_enabled=False),
                                    MagicMock(), MagicMock())
        strategy.okx_client.round_price_to_tick = lambda symbol, price: price
        closes = [100.0 + i * 0.01 for i in range(60)]
        strategy._fetch_klines = AsyncMock(return_value=_klines(closes))
        strategy._calculate_quantity = MagicMock(return_value=(1.0, 0.1))
        strategy._publish_entry_signal = MagicMock()
        strategy._funding_enhancer.adjust_entry_confidence = AsyncMock(
            side_effect=lambda symbol, direction, conf: conf)
        monkeypatch.setattr(mod, "evaluate_ema_trend", lambda *a, **k: {
            "signal": "long", "confidence": 0.9,
            "stop_loss": 98.0, "take_profit": 103.0,
        })
        called = {"n": 0}

        def _spy(*a, **k):
            called["n"] += 1
            return {"phase": TrendPhase.EXHAUSTING}

        monkeypatch.setattr(mod, "classify_entry_phase", _spy)
        asyncio.run(strategy._check_signals())
        strategy._publish_entry_signal.assert_called_once()
        assert called["n"] == 0  # 关闭时连算都不算


class TestDonchianPhaseGate:
    def _make_strategy(self):
        from unittest.mock import AsyncMock, MagicMock
        strategy = DonchianBreakoutStrategy(_donchian_config(), MagicMock(), MagicMock())
        strategy.okx_client.round_price_to_tick = lambda symbol, price: price
        closes = [100.0 + i * 0.01 for i in range(40)]
        strategy._fetch_klines = AsyncMock(return_value=_klines(closes))
        strategy._calculate_quantity = MagicMock(return_value=(1.0, 0.1))
        strategy._publish_entry_signal = MagicMock()
        strategy._funding_enhancer.adjust_entry_confidence = AsyncMock(
            side_effect=lambda symbol, direction, conf: conf)
        return strategy

    def test_exhausting_blocks_entry(self, monkeypatch):
        import strategies.donchian_breakout_strategy as mod
        strategy = self._make_strategy()
        monkeypatch.setattr(mod, "evaluate_donchian", lambda *a, **k: {
            "signal": "long", "confidence": 0.9, "atr": 1.0,
            "stop_loss": 98.0, "take_profit": 104.0,
        })
        monkeypatch.setattr(mod, "classify_entry_phase", lambda *a, **k: {
            "phase": TrendPhase.EXHAUSTING, "adx": 30.0, "adx_prev": 32.0,
            "plus_di": 45.0, "minus_di": 10.0, "rsi": 60.0, "rsi_prev": 70.0,
        })
        asyncio.run(strategy._check_signals())
        strategy._publish_entry_signal.assert_not_called()
        assert strategy._filter_stats.get("phase_exhausting") == 1

    def test_unknown_phase_passes(self, monkeypatch):
        import strategies.donchian_breakout_strategy as mod
        strategy = self._make_strategy()
        monkeypatch.setattr(mod, "evaluate_donchian", lambda *a, **k: {
            "signal": "long", "confidence": 0.9, "atr": 1.0,
            "stop_loss": 98.0, "take_profit": 104.0,
        })
        monkeypatch.setattr(mod, "classify_entry_phase", lambda *a, **k: {
            "phase": TrendPhase.UNKNOWN, "adx": None, "adx_prev": None,
            "plus_di": None, "minus_di": None, "rsi": None, "rsi_prev": None,
        })
        asyncio.run(strategy._check_signals())
        strategy._publish_entry_signal.assert_called_once()
        assert strategy._filter_stats.get("phase_exhausting") is None
