"""r266: ema_trend 信号过滤与最小盈利门槛测试。"""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
import yaml

from strategies._ema_trend_filter import ema_profit_gate, ema_signal_filter


def _params(**overrides):
    base = {
        "require_fresh_cross": True,
        "min_adx": 22.0,
        "adx_period": 14,
        "require_di_alignment": True,
        "min_ema_spread_pct": 0.0015,
        "taker_fee_rate": 0.0005,
        "slippage_pct": 0.0005,
        "min_net_profit_pct": 0.004,
        "min_fee_coverage": 3.0,
        "min_reward_risk": 1.25,
    }
    base.update(overrides)
    return base


def _trend_arrays(n=60):
    closes = np.array([100.0 + i * 0.1 for i in range(n)], dtype=float)
    highs = closes + 0.05
    lows = closes - 0.05
    return highs, lows, closes


class TestEmaSignalFilter:
    def test_requires_fresh_cross(self):
        h, l, c = _trend_arrays()
        res = {"ema_fast": 100.2, "ema_slow": 100.0, "golden_cross": False}
        out = ema_signal_filter(c, h, l, "long", res, _params(min_adx=0.0))
        assert out["allowed"] is False and out["reason"] == "no_fresh_cross"
        res["golden_cross"] = True
        out = ema_signal_filter(c, h, l, "long", res, _params(min_adx=0.0))
        assert out["allowed"] is True

    def test_weak_ema_spread_rejected(self):
        h, l, c = _trend_arrays()
        weak = {"ema_fast": 100.05, "ema_slow": 100.0, "golden_cross": True}
        out = ema_signal_filter(c, h, l, "long", weak, _params(min_adx=0.0))
        assert out["allowed"] is False and out["reason"] == "weak_ema_spread"
        strong = {"ema_fast": 100.5, "ema_slow": 100.0, "golden_cross": True}
        out = ema_signal_filter(c, h, l, "long", strong, _params(min_adx=0.0))
        assert out["allowed"] is True

    def test_low_adx_and_di_mismatch(self, monkeypatch):
        import strategies._ema_trend_filter as mod
        h, l, c = _trend_arrays()
        res = {"ema_fast": 100.5, "ema_slow": 100.0, "golden_cross": True}

        monkeypatch.setattr(mod, "wilder_adx", lambda *a, **k: {
            "ok": True, "adx": 18.0, "plus_di": 30.0, "minus_di": 10.0})
        out = ema_signal_filter(c, h, l, "long", res, _params())
        assert out["allowed"] is False and out["reason"] == "low_adx"

        monkeypatch.setattr(mod, "wilder_adx", lambda *a, **k: {
            "ok": True, "adx": 28.0, "plus_di": 10.0, "minus_di": 30.0})
        out = ema_signal_filter(c, h, l, "long", res, _params())
        assert out["allowed"] is False and out["reason"] == "di_mismatch"
        out = ema_signal_filter(c, h, l, "short", {
            "ema_fast": 99.5, "ema_slow": 100.0, "death_cross": True}, _params())
        assert out["allowed"] is True

        monkeypatch.setattr(mod, "wilder_adx", lambda *a, **k: {
            "ok": True, "adx": 28.0, "plus_di": 30.0, "minus_di": 10.0})
        out = ema_signal_filter(c, h, l, "long", res, _params())
        assert out["allowed"] is True and out["adx"] == 28.0

    def test_adx_unavailable_fail_open(self, monkeypatch):
        import strategies._ema_trend_filter as mod
        h, l, c = _trend_arrays()
        monkeypatch.setattr(mod, "wilder_adx", lambda *a, **k: {"ok": False})
        out = ema_signal_filter(c, h, l, "long", {
            "ema_fast": 100.5, "ema_slow": 100.0, "golden_cross": True}, _params())
        assert out["allowed"] is True and out["adx"] is None


class TestEmaProfitGate:
    def test_net_profit_below_min(self):
        out = ema_profit_gate(100.0, "long", 1.0, 100.55, 99.5, _params())
        assert out["allowed"] is False and out["reason"] == "net_profit_below_min"
        assert out["net_pct"] < 0.004

    def test_fee_coverage_insufficient(self):
        out = ema_profit_gate(100.0, "long", 1.0, 100.55, 99.5,
                              _params(min_net_profit_pct=0.0))
        assert out["allowed"] is False and out["reason"] == "fee_coverage_insufficient"

    def test_reward_risk_below_min(self):
        out = ema_profit_gate(100.0, "long", 1.0, 102.0, 98.0,
                              _params(min_net_profit_pct=0.0, min_fee_coverage=1.5))
        assert out["allowed"] is False and out["reason"] == "reward_risk_below_min"
        out = ema_profit_gate(100.0, "long", 1.0, 102.0, 98.5,
                              _params(min_net_profit_pct=0.0, min_fee_coverage=1.5))
        assert out["allowed"] is True

    def test_short_side_and_invalid_inputs(self):
        out = ema_profit_gate(100.0, "short", 1.0, 98.5, 101.0, _params())
        assert out["allowed"] is True and out["reward_risk"] == 1.5
        out = ema_profit_gate(float("nan"), "long", 1.0, 103.0, 98.0, _params())
        assert out["allowed"] is False and out["reason"] == "invalid_input"
        out = ema_profit_gate(100.0, "long", 1.0, None, 98.0, _params())
        assert out["allowed"] is True and out["reason"] == "take_profit_missing"


def _klines(closes):
    out = []
    for i, c in enumerate(closes):
        out.append([str(1000000 + i * 60000), str(c), str(c + 0.1), str(c - 0.1),
                    str(c), "100", "0", "0", "0", "0", "0", "0"])
    return out


def _ema_config(**overrides):
    cfg = {
        "currencies": {"tier1_symbols": ["BTC"]},
        "strategies": {
            "ema_trend": {
                "enabled": True,
                "timeframe": "15m",
                "ema_fast": 9,
                "ema_slow": 21,
                "atr_pct_threshold": 0.004,
                "atr_sl_mult": 2.0,
                "atr_tp_mult": 2.8,
                "min_signal_quality": 0.55,
                "leverage": 1,
                "max_concurrent_positions": 1,
                "capital_allocation": 0.25,
                "max_position_usdt": 3,
                "max_stop_loss_pct": 0.02,
                "take_profit_pct": 0.03,
                "loop_interval_seconds": 60,
                "phase_filter_enabled": False,
                "require_fresh_cross": True,
                "min_adx": 22.0,
                "require_di_alignment": True,
                "min_ema_spread_pct": 0.0015,
                "min_net_profit_pct": 0.004,
                "min_fee_coverage": 3.0,
                "slippage_pct": 0.0005,
                "min_reward_risk": 1.25,
            },
        },
        "trading": {"min_hold_minutes": 5, "taker_fee_rate": 0.0005},
    }
    cfg["strategies"]["ema_trend"].update(overrides)
    return cfg


def _make_strategy(monkeypatch, result, **overrides):
    import strategies.ema_trend_strategy as mod
    from strategies.ema_trend_strategy import EmaTrendStrategy
    strategy = EmaTrendStrategy(_ema_config(**overrides), MagicMock(), MagicMock())
    strategy.okx_client.round_price_to_tick = lambda symbol, price: price
    closes = [100.0] * 60
    strategy._fetch_klines = AsyncMock(return_value=_klines(closes))
    strategy._calculate_quantity = MagicMock(return_value=(1.0, 0.1))
    strategy._publish_entry_signal = MagicMock()
    strategy._funding_enhancer.adjust_entry_confidence = AsyncMock(
        side_effect=lambda symbol, direction, conf: conf)
    monkeypatch.setattr(mod, "evaluate_ema_trend", lambda *a, **k: dict(result))
    import strategies._ema_trend_filter as filt_mod
    monkeypatch.setattr(filt_mod, "wilder_adx", lambda *a, **k: {
        "ok": True, "adx": 30.0, "plus_di": 30.0, "minus_di": 10.0})
    return strategy


class TestEmaStrategyR266:
    def test_no_fresh_cross_rejected(self, monkeypatch):
        strategy = _make_strategy(monkeypatch, {
            "signal": "long", "confidence": 0.9, "stop_loss": 98.0,
            "take_profit": 103.0, "ema_fast": 100.5, "ema_slow": 100.0,
            "golden_cross": False,
        })
        asyncio.run(strategy._check_signals())
        strategy._publish_entry_signal.assert_not_called()
        assert strategy._filter_stats.get("no_fresh_cross") == 1
        health = strategy.get_health()
        assert health["ema_filter"]["require_fresh_cross"] is True
        assert health["filter_stats"]["no_fresh_cross"] == 1

    def test_low_net_profit_rejected(self, monkeypatch):
        strategy = _make_strategy(monkeypatch, {
            "signal": "long", "confidence": 0.9, "stop_loss": 98.0,
            "take_profit": 100.55, "ema_fast": 100.5, "ema_slow": 100.0,
            "golden_cross": True,
        })
        asyncio.run(strategy._check_signals())
        strategy._publish_entry_signal.assert_not_called()
        assert strategy._filter_stats.get("net_profit_below_min") == 1

    def test_quality_signal_passes(self, monkeypatch):
        strategy = _make_strategy(monkeypatch, {
            "signal": "long", "confidence": 0.9, "stop_loss": 98.0,
            "take_profit": 103.0, "ema_fast": 100.5, "ema_slow": 100.0,
            "golden_cross": True,
        })
        asyncio.run(strategy._check_signals())
        strategy._publish_entry_signal.assert_called_once()
        assert strategy._filter_stats == {}

    def test_config_enables_guards_without_relaxing_limits(self):
        cfg = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
        ema = cfg["strategies"]["ema_trend"]
        assert ema["enabled"] is True
        assert ema["leverage"] == 1 and ema["max_position_usdt"] == 3
        assert ema["require_fresh_cross"] is True
        assert ema["min_adx"] == 22.0
        assert ema["require_di_alignment"] is True
        assert ema["min_ema_spread_pct"] == 0.0015
        assert ema["min_net_profit_pct"] == 0.004
        assert ema["min_fee_coverage"] == 3.0
        assert ema["slippage_pct"] == 0.0005
        assert ema["min_reward_risk"] == 1.25
