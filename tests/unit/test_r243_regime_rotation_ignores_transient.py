# -*- coding: utf-8 -*-
"""r243: transient regime data failures must not rotate away the focused strategy.

Live evidence r242 boot (2026-12-24 17:13): two proxy/read timeouts produced
`market regime data stale; reject open signal`; the allocator counted those as
structural regime_gate rejections and moved ema_trend out of focus for 300s,
letting grid (whose EV verdict is reject) take focus back. Only persistent
regime mismatch is evidence for rotating the strategy focus.
"""
import time
from copy import deepcopy

import kernel.signal_flow_stats as flow_stats
from core.capital_adaptive_allocator import CapitalAdaptiveAllocator


def _allocator():
    cfg = {
        "focused_allocation": {
            "enabled": True, "nano_equity_threshold": 500.0,
            "focus_strategy": "auto", "focus_symbol": "XRP",
            "strategy_priority": ["ema_trend", "grid", "trend"],
            "symbol_priority": ["XRP", "SUI", "ARB", "ETH", "BTC"],
            "single_position": True, "focus_switch_unproductive_sec": 300.0,
            "candidate_pool_mode": True, "candidate_pool": ["XRP", "SUI", "ARB", "BTC", "ETH"],
        },
        "currencies": {"tier1_symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "XRP-USDT-SWAP"]},
        "strategies": {s: {"enabled": True} for s in ("ema_trend", "grid", "trend")},
        "trading": {"total_capital": 241.0},
    }
    return CapitalAdaptiveAllocator(cfg, account_manager=None)


def _snap_for(reason_counts, layer_counts=None):
    raw = layer_counts if layer_counts is not None else {
        s: sum(v for r, v in reasons.items() if r.startswith("regime_gate:"))
        for s, reasons in reason_counts.items()
    }
    return {"rejections": {"by_strategy": {s: {"regime_gate": n} for s, n in raw.items()},
                           "by_strategy_reason": deepcopy(reason_counts)}}


def _seed(alloc, snap, monkeypatch):
    monkeypatch.setattr(flow_stats, "get_signal_flow_stats", lambda: deepcopy(snap))
    fresh = time.monotonic()
    alloc._strategy_signal_seen_at.update({"ema_trend": fresh, "grid": fresh, "trend": fresh})
    assert alloc.get_focused_strategy() == "ema_trend"  # baseline sample; no rotation yet


def test_transient_stale_rejections_do_not_rotate_ema_out_of_focus(monkeypatch):
    reasons = {"ema_trend": {"market regime data stale; reject open signal": 100},
               "grid": {}}
    snap = _snap_for(reasons, {"ema_trend": 100, "grid": 0})
    alloc = _allocator()
    _seed(alloc, snap, monkeypatch)

    # Same failure counter grows only through the transient stale reason.
    reasons["ema_trend"]["market regime data stale; reject open signal"] = 110
    snap["rejections"]["by_strategy_reason"]["ema_trend"]["market regime data stale; reject open signal"] = 110
    snap["rejections"]["by_strategy"]["ema_trend"]["regime_gate"] = 110
    assert alloc.get_focused_strategy() == "ema_trend", \
        "瞬时数据陈旧不是结构性 regime 不匹配，不得把正期望 ema 焦点让给 EV 门拒绝的 grid"


def test_structural_regime_rejections_still_rotate_focus(monkeypatch):
    structural = "regime_gate:ema_trend@reversal<0.60|main=reversal"
    reasons = {"ema_trend": {structural: 100}, "grid": {}}
    snap = _snap_for(reasons, {"ema_trend": 100, "grid": 0})
    alloc = _allocator()
    _seed(alloc, snap, monkeypatch)

    reasons["ema_trend"][structural] = 102  # +2 reaches existing focus_regime_rotate_min=2
    snap["rejections"]["by_strategy_reason"]["ema_trend"][structural] = 102
    snap["rejections"]["by_strategy"]["ema_trend"]["regime_gate"] = 102
    assert alloc.get_focused_strategy() == "grid", "持续结构性 regime 拒绝仍须按原逻辑让位"


def test_structural_increment_still_rotates_when_transient_counts_are_mixed(monkeypatch):
    structural = "regime_gate:ema_trend@reversal<0.60|main=reversal"
    transient = "market regime data stale; reject open signal"
    reasons = {"ema_trend": {structural: 100, transient: 50}, "grid": {}}
    snap = _snap_for(reasons, {"ema_trend": 150, "grid": 0})
    alloc = _allocator()
    _seed(alloc, snap, monkeypatch)

    # Raw regime_gate layer rises +12, but structural does not reach +2 until next change.
    reasons["ema_trend"][transient] = 60
    snap["rejections"]["by_strategy_reason"]["ema_trend"][transient] = 60
    snap["rejections"]["by_strategy"]["ema_trend"]["regime_gate"] = 160
    assert alloc.get_focused_strategy() == "ema_trend"
    reasons["ema_trend"][structural] = 102
    snap["rejections"]["by_strategy_reason"]["ema_trend"][structural] = 102
    snap["rejections"]["by_strategy"]["ema_trend"]["regime_gate"] = 162
    assert alloc.get_focused_strategy() == "grid"


def test_regime_gate_exception_is_treated_as_transient_not_structural(monkeypatch):
    reasons = {"ema_trend": {"gate_error:proxy timeout": 5}, "grid": {}}
    snap = _snap_for(reasons, {"ema_trend": 5, "grid": 0})
    alloc = _allocator()
    _seed(alloc, snap, monkeypatch)
    reasons["ema_trend"]["gate_error:proxy timeout"] = 20
    snap["rejections"]["by_strategy_reason"]["ema_trend"]["gate_error:proxy timeout"] = 20
    snap["rejections"]["by_strategy"]["ema_trend"]["regime_gate"] = 20
    assert alloc.get_focused_strategy() == "ema_trend"
