import asyncio

import pytest

from core._r291_signal_gates import grid_ev_reject_override, quality_gate_passes
from core.roundtrip_cost import EvVerdict
from decision.ev_gate import make_ev_gate_validator


class _Decision:
    def __init__(self, data):
        self.data = data
        self.source = data.get("strategy_name", "")


class _StubModel:
    def __init__(self, verdict):
        self.verdict = verdict
        self.calls = []

    def ev_verdict(self, symbol, strategy_name="*"):
        self.calls.append((symbol, strategy_name))
        return self.verdict


def _run(coro):
    return asyncio.run(coro)


def _verdict(action="reject", reason="ev_below_cost", ratio=0.4796,
             edge_bps=8.81, cost_bps=18.36, source="realized"):
    return EvVerdict(action, reason, ratio, edge_bps, cost_bps, 20, source,
                     0.0 if action == "reject" else 0.5)


def test_quality_gate_absorbs_float_subtraction_tail():
    assert quality_gate_passes(0.50 - 0.05, 0.45) is True
    assert quality_gate_passes(0.45, 0.45) is True
    assert quality_gate_passes(0.44, 0.45) is False
    assert quality_gate_passes(None, 0.45) is False


def test_grid_ev_override_only_for_realized_positive_grid_edge():
    v = _verdict()
    assert grid_ev_reject_override(v, "grid") is True
    assert grid_ev_reject_override(v, "GRID") is True
    assert grid_ev_reject_override(v, "ema_trend") is False
    assert grid_ev_reject_override(_verdict(edge_bps=-6.8), "grid") is False
    assert grid_ev_reject_override(_verdict(source="prior"), "grid") is False


def test_ev_validator_allows_positive_edge_grid_but_rejects_negative():
    ok_model = _StubModel(_verdict())
    validator = make_ev_gate_validator({}, model=ok_model)
    decision = _Decision({"symbol": "XRP-USDT-SWAP", "strategy_name": "grid",
                          "direction": "buy"})
    assert _run(validator(decision)) == []
    assert ok_model.calls == [("XRP-USDT-SWAP", "grid")]

    bad_model = _StubModel(_verdict(edge_bps=-6.8))
    validator_bad = make_ev_gate_validator({}, model=bad_model)
    errs = _run(validator_bad(decision))
    assert [e.code for e in errs] == ["EV_COST_GATE"]


def test_ev_validator_still_rejects_positive_edge_non_grid():
    model = _StubModel(_verdict())
    validator = make_ev_gate_validator({}, model=model)
    decision = _Decision({"symbol": "XRP-USDT-SWAP", "strategy_name": "ema_trend",
                          "direction": "buy"})
    errs = _run(validator(decision))
    assert [e.code for e in errs] == ["EV_COST_GATE"]
