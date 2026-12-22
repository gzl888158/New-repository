"""r216：确定性EV成本门连续拒绝后，自动聚焦策略让位给可行动策略（纯内存单测）。"""
import time
from copy import deepcopy

import kernel.signal_flow_stats as flow_stats
from core.capital_adaptive_allocator import CapitalAdaptiveAllocator


def _allocator():
    cfg = {
        "focused_allocation": {
            "enabled": True, "nano_equity_threshold": 500.0,
            "focus_strategy": "auto", "focus_symbol": "XRP",
            "strategy_priority": ["grid", "ema_trend", "trend"],
            "symbol_priority": ["XRP", "SUI", "ARB", "ETH", "BTC"],
            "single_position": True, "focus_switch_unproductive_sec": 300.0,
            "candidate_pool_mode": True, "candidate_pool": ["XRP", "SUI", "ARB"],
        },
        "currencies": {"tier1_symbols": ["XRP-USDT-SWAP", "SUI-USDT-SWAP"]},
        "strategies": {s: {"enabled": True} for s in ("grid", "ema_trend", "trend")},
        "trading": {"total_capital": 221.69},
    }
    return CapitalAdaptiveAllocator(cfg, account_manager=None)


def test_r216_three_new_ev_rejections_rotate_grid_to_trend(monkeypatch):
    reasons = {"grid": {"decision_validation:ev_cost_gate": 100}}
    snap = {"rejections": {"by_strategy_reason": reasons, "by_strategy": {}}}
    monkeypatch.setattr(flow_stats, "get_signal_flow_stats", lambda: deepcopy(snap))
    alloc = _allocator()
    fresh = time.monotonic()
    alloc._strategy_signal_seen_at.update({"grid": fresh, "trend": fresh})
    assert alloc.get_focused_strategy() == "grid"  # 建立基线
    reasons["grid"]["decision_validation:ev_cost_gate"] = 102
    assert alloc.get_focused_strategy() == "grid"  # 未达阈值
    reasons["grid"]["decision_validation:ev_cost_gate"] = 103
    assert alloc.get_focused_strategy() == "trend"  # 达到阈值，grid让位


def test_r216_ev_compound_rejection_counted(monkeypatch):
    reasons = {"grid": {"decision_validation:ev_cost_gate": 10}}
    snap = {"rejections": {"by_strategy_reason": reasons, "by_strategy": {}}}
    monkeypatch.setattr(flow_stats, "get_signal_flow_stats", lambda: deepcopy(snap))
    alloc = _allocator()
    fresh = time.monotonic()
    alloc._strategy_signal_seen_at.update({"grid": fresh, "trend": fresh})
    assert alloc.get_focused_strategy() == "grid"
    reasons["grid"] = {
        "decision_validation:ev_cost_gate": 11,
        "decision_validation:high_churn_rate,ev_cost_gate": 1,
        "decision_validation:notional_too_small": 20,
    }
    assert alloc.get_focused_strategy() == "grid"  # +2 only
    reasons["grid"]["decision_validation:consecutive_direction,ev_cost_gate"] = 1
    assert alloc.get_focused_strategy() == "trend"  # total +3


def test_r216_missing_stats_does_not_rotate(monkeypatch):
    monkeypatch.setattr(flow_stats, "get_signal_flow_stats", lambda: {})
    alloc = _allocator()
    fresh = time.monotonic()
    alloc._strategy_signal_seen_at.update({"grid": fresh, "trend": fresh})
    assert alloc.get_focused_strategy() == "grid"
