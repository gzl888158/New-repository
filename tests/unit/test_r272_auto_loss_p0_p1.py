"""r272: P0/P1 fixes from the automated-strategy loss deep dive (r271).

Covers:
- P0: auto open blocked when a manual_override position protects the same symbol
- P0: heartbeat protects engine-owned symbols even with a stale manual_override
- P0: stress-test drawdown cannot exceed 100% / per-position margin
- P0: unresolved recovery exits are explicitly tagged
- P1: fee-aware profit lock exit floor (min_net_profit_pct + slippage buffer)
- P1: ema_trend direction / impulse confirmation filters
- P1/P0: config pins (trend/osc/don paused, grid stale timeout, SUI override removed)
"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from backtest.stress_test import StressTestEngine
from core.conditional_order_manager import ConditionalOrderManager
from core.profit_lock_engine import ProfitLockEngine
from core.tp_sl_monitor import TpSlMonitor
from data.fill_completeness import RECOVERY_EXIT_REASON
from kernel.r272_guards import exit_attribution_tag
from execution.order_executor import OrderExecutor
from kernel.manual_override_scope import set_protected_symbols
from strategies._ema_trend_filter import ema_signal_filter

ROOT = Path(__file__).resolve().parents[2]


def _repo_config():
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


# ── P0: manual_override isolation ──────────────────────────────────

def _executor_with_manual_override():
    executor = OrderExecutor.__new__(OrderExecutor)
    executor.config = {
        "agi_signal": {"mode": "shadow", "enforce_strategies": []},
        "strategies": {"ema_trend": {"min_signal_quality": 0.2}},
    }
    executor._order_queue = MagicMock()
    executor._order_queue.add_order = AsyncMock(return_value="order-1")
    executor._close_signal_guard = {}
    executor._close_signal_guard_ttl = 3.0
    executor._record_open_rejection = MagicMock()
    executor._manual_override_positions = {
        "BTC-USDT-SWAP:long": {"symbol": "BTC-USDT-SWAP", "side": "long"},
    }
    return executor


def _signal(**updates):
    signal = {
        "symbol": "BTC-USDT-SWAP", "direction": "long", "price": 0.0,
        "quantity": 1.0, "leverage": 1, "strategy_name": "ema_trend",
        "signal_type": "open", "confidence": 0.9,
        "timestamp": "2026-01-01T00:00:00", "trace_id": "trace-1",
        "signal_id": "signal-1",
    }
    signal.update(updates)
    return signal


@pytest.mark.asyncio
async def test_auto_open_blocked_when_manual_override_symbol_present():
    executor = _executor_with_manual_override()
    admitted = await executor.handle_signal(_signal())
    assert admitted is False
    executor._order_queue.add_order.assert_not_awaited()
    executor._record_open_rejection.assert_called_once_with(
        "ema_trend", "manual_override_isolation", "manual_override_symbol:BTC-USDT-SWAP:long")


@pytest.mark.asyncio
async def test_close_signal_still_allowed_with_manual_override_symbol():
    executor = _executor_with_manual_override()
    admitted = await executor.handle_signal(_signal(
        direction="sell", signal_type="stop_loss", reduce_only=True, pos_side="long"))
    assert admitted is True
    executor._order_queue.add_order.assert_awaited_once()


def test_heartbeat_engine_owned_symbol_not_blocked_by_stale_manual_override():
    set_protected_symbols({"BTC-USDT-SWAP"})
    try:
        com = ConditionalOrderManager.__new__(ConditionalOrderManager)
        # engine-owned book symbol: must still be protected
        assert com._heartbeat_restore_blocked(
            "BTC-USDT-SWAP", {"BTC-USDT-SWAP"}, True) is False
        # foreign symbol: blocked (manual position)
        assert com._heartbeat_restore_blocked(
            "JELLYJELLY-USDT-SWAP", {"BTC-USDT-SWAP"}, True) is True
        # no ownership provider: legacy manual_override whitelist still blocks
        assert com._heartbeat_restore_blocked("BTC-USDT-SWAP", None, False) is True
    finally:
        set_protected_symbols(set())


# ── P0: stress test drawdown sanity ────────────────────────────────

def test_stress_flash_crash_capped_at_margin_and_100pct():
    engine = StressTestEngine({"trading": {"max_consecutive_losses": 3}})
    positions = [
        {"symbol": "BTC-USDT-SWAP", "side": "long", "quantity": 1.0,
         "entry_price": 100.0, "leverage": 20, "margin": 10.0},
        {"symbol": "ETH-USDT-SWAP", "side": "long", "quantity": 1.0,
         "entry_price": 100.0, "leverage": 2, "margin": 5000.0},
    ]
    result = engine.simulate_flash_crash(
        initial_capital=253.0, positions=positions, drop_pct=0.40,
        duration_seconds=1800)
    assert result.max_drawdown <= 1.0
    assert result.final_equity >= 0.0
    assert result.total_loss >= -253.0


def test_stress_liquidity_and_volatility_drawdown_capped():
    engine = StressTestEngine({"execution": {"slippage": 0.5}})
    positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "quantity": 1000.0,
                  "entry_price": 100.0, "leverage": 2, "margin": 50000.0}]
    liq = engine.simulate_liquidity_crisis(
        initial_capital=100.0, positions=positions,
        spread_multiplier=10, slippage_multiplier=5, duration_hours=2)
    assert liq.max_drawdown <= 1.0
    assert liq.final_equity >= 0.0
    vol = engine.simulate_volatility_spike(
        initial_capital=100.0, positions=positions,
        volatility_start=0.02, volatility_end=0.15, duration_hours=4)
    assert vol.max_drawdown <= 1.0
    assert vol.final_equity >= 0.0


def test_unresolved_recovery_exit_is_tagged():
    assert exit_attribution_tag(RECOVERY_EXIT_REASON) == "unresolved"
    assert exit_attribution_tag("stop_loss") == "algo"
    assert exit_attribution_tag("take_profit") == "algo"


# ── P1: fee-aware profit lock ──────────────────────────────────────

def test_profit_lock_min_net_profit_floor():
    eng = ProfitLockEngine({"profit_lock": {
        "breakeven_pct": 0.004, "breakeven_exit_pct": 0.001,
        "min_net_profit_pct": 0.003, "partial_pct": 0.012,
        "cooldown_seconds": 0, "trailing_activation_mfe_pct": 0.01,
        "breakeven_retrace_partial_enabled": False,
    }})
    assert eng.compute("BTC-USDT-SWAP", "long", 100, 100.6).phase == "breakeven"
    # +0.35% is above the 0.3% net-profit floor -> hold
    assert eng.compute("BTC-USDT-SWAP", "long", 100, 100.35,
                       breakeven_buffer=0.0015).action == "none"
    # +0.2% is above old 0.15% buffer but <= 0.3% floor -> fee-aware exit
    d = eng.compute("BTC-USDT-SWAP", "long", 100, 100.2,
                    breakeven_buffer=0.0015)
    assert d.action == "full"
    assert d.exit_reason == "profit_lock_breakeven"
    # legacy engine without min_net_profit_pct does not exit at +0.2%
    legacy = ProfitLockEngine({"profit_lock": {
        "breakeven_pct": 0.004, "breakeven_exit_pct": 0.001,
        "partial_pct": 0.012, "cooldown_seconds": 0,
        "trailing_activation_mfe_pct": 0.01,
        "breakeven_retrace_partial_enabled": False,
    }})
    legacy.compute("BTC-USDT-SWAP", "long", 100, 100.6)
    assert legacy.compute("BTC-USDT-SWAP", "long", 100, 100.2,
                          breakeven_buffer=0.0015).action == "none"


def test_tp_sl_monitor_breakeven_buffer_includes_slippage():
    mon = TpSlMonitor({"trading": {
        "taker_fee_rate": 0.0005, "maker_fee_rate": 0.0002,
        "breakeven_slippage_pct": 0.0005,
    }})
    assert mon.breakeven_buffer() == pytest.approx(0.00225)
    legacy = TpSlMonitor({"trading": {"taker_fee_rate": 0.0005}})
    assert legacy.breakeven_buffer() == pytest.approx(0.0015)


# ── P1: ema_trend direction / impulse confirmation ─────────────────

def _flat_bars():
    closes = [100.0] * 10
    return closes, [101.0] * 10, [99.0] * 10


def test_ema_filter_price_wrong_side_rejected():
    closes, highs, lows = _flat_bars()
    result = {"ema_slow": 100.5, "ema_fast": 101.0}
    out = ema_signal_filter(
        closes, highs, lows, "long", result,
        {"require_price_side": True})
    assert out["allowed"] is False
    assert out["reason"] == "price_wrong_side"


def test_ema_filter_impulse_confirmation():
    closes, highs, lows = _flat_bars()
    result = {"ema_slow": 99.0, "ema_fast": 100.0}
    out = ema_signal_filter(
        closes, highs, lows, "long", result,
        {"require_impulse_confirmation": True, "impulse_lookback": 3})
    assert out["allowed"] is False
    assert out["reason"] == "no_impulse_confirmation"
    rising = [99.0, 99.2, 99.5, 100.0]
    out = ema_signal_filter(
        rising, [101.0] * 4, [98.0] * 4, "long", result,
        {"require_impulse_confirmation": True, "impulse_lookback": 3})
    assert out["allowed"] is True


# ── config pins ────────────────────────────────────────────────────

def test_r272_config_pins():
    cfg = _repo_config()
    assert cfg["strategies"]["trend"]["enabled"] is False
    assert cfg["strategies"]["oscillation_harvest"]["enabled"] is False
    assert cfg["strategies"]["donchian_breakout"]["enabled"] is False
    assert cfg["strategies"]["grid"]["max_hold_hours"] == 12.0
    assert cfg["strategies"]["grid"]["time_exit_after_hours"] == 6.0
    ema = cfg["strategies"]["ema_trend"]
    assert ema["require_price_side"] is True
    assert ema["require_impulse_confirmation"] is True
    pl = cfg["profit_lock"]
    assert pl["min_net_profit_pct"] == 0.003
    assert pl["breakeven_exit_pct"] == 0.0025
    assert cfg["trading"]["breakeven_slippage_pct"] == 0.0005
    state_path = ROOT / "data" / "intelligent_agent_state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert "SUI-USDT-SWAP" not in (state.get("blacklist_overrides") or [])
