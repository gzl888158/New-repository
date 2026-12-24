# -*- coding: utf-8 -*-
"""r251: UNKNOWN margin telemetry blocks new entries transiently, never latches L0.

Regression from 2026-12-24: proxy timeouts made the placeholder margin score
1.0 arm persistent L0 twice while measured usage was only ~0.8%-1%. The guard
must block opens while blind, allow propagative closes, auto-clear on a valid
measurement, and never disarm a real/manual L0.
"""
import asyncio
from unittest.mock import MagicMock

import pytest

from core.margin_observation_guard import MarginObservationGuard
from core.risk_gate import RiskAction, RiskCheckResult, RiskGate, RiskLayer
from core.risk_mitigation import MitigationAction
from core.risk_monitor import (
    RealTimeRiskMonitor, RiskAlertLevel, RiskDimension, RiskEvent,
)


class _DisabledKillSwitch:
    def is_enabled(self):
        return False


def _passing_gate():
    gate = RiskGate({})
    gate.set_kill_switch(_DisabledKillSwitch())
    pass_result = lambda layer: RiskCheckResult(layer, True, RiskAction.PASS, "ok")
    gate._l5.check = lambda signal: pass_result(RiskLayer.L5_EMERGENCY)
    gate._l4.check = lambda signal: pass_result(RiskLayer.L4_DAILY)
    gate._l1.check = lambda signal: pass_result(RiskLayer.L1_PRE_TRADE)
    gate._l2.check = lambda signal, market_data: pass_result(RiskLayer.L2_IN_TRADE)
    gate._l3.check = lambda signal: []
    return gate


def _open_signal():
    return {"symbol": "ETH-USDT-SWAP", "signal_type": "grid_open", "direction": "long"}


def _close_signal():
    return {"symbol": "ETH-USDT-SWAP", "signal_type": "stop_loss",
            "direction": "close", "reduce_only": True}


def test_guard_is_fail_closed_while_unknown_and_auto_recovers():
    guard = MarginObservationGuard()
    guard.note_observation(measured=False, reason="timeout")
    guard.note_observation(measured=False, reason="timeout again")
    assert guard.is_blocking() is True
    state = guard.snapshot()
    assert state["auto_recover"] is True
    assert state["unknown_episodes"] == 1, "repeated blind polls are one episode"
    assert state["recoveries"] == 0

    guard.note_observation(measured=True)
    assert guard.is_blocking() is False
    state = guard.snapshot()
    assert state["recoveries"] == 1
    assert state["last_recovery_at"] is not None
    assert state["reason"] == ""


def test_unknown_margin_blocks_open_but_not_close_then_recovers_automatically(tmp_path):
    gate = _passing_gate()
    account = MagicMock()
    account.get_account_info.return_value = None
    mon = RealTimeRiskMonitor({"system": {"data_dir": str(tmp_path)}})
    mon.inject_dependencies(account_manager=account, risk_gate=gate)

    score = mon._check_margin_risk()
    assert score.level == RiskAlertLevel.EMERGENCY
    assert score.details["unknown"] is True
    assert gate.is_margin_observation_unknown() is True

    blocked = gate.validate(_open_signal())
    assert blocked.passed is False
    assert blocked.blocked_layer == RiskLayer.L1_PRE_TRADE
    assert blocked.action == RiskAction.FREEZE
    assert "保证金" in blocked.summary and "自动解除" in blocked.summary
    assert blocked.results[-1].details["margin_observation_unknown"] is True
    assert gate.is_kill_switch_enabled() is False

    closed = gate.validate(_close_signal(), is_close=True)
    assert closed.passed is True, "lower-risk exits must never be blocked by telemetry blindness"

    account.get_account_info.return_value = {
        "details": [{"ccy": "USDT", "eq": "241.76", "availEq": "238.64",
                     "frozenBal": "3.12", "ordFrozen": "0"}]
    }
    safe = mon._check_margin_risk()
    assert safe.details.get("unknown") is not True
    assert gate.is_margin_observation_unknown() is False
    assert gate.validate(_open_signal()).passed is True
    assert gate.is_kill_switch_enabled() is False


def test_recovery_never_disarms_real_or_manual_l0():
    gate = _passing_gate()
    fake_ks = MagicMock()
    fake_ks.is_enabled.return_value = True
    gate.set_kill_switch(fake_ks)
    gate.note_margin_observation(measured=False, reason="timeout")
    gate.note_margin_observation(measured=True)
    assert gate.is_margin_observation_unknown() is False
    assert gate.is_kill_switch_enabled() is True
    fake_ks.disable.assert_not_called()
    blocked = gate.validate(_open_signal())
    assert blocked.passed is False and blocked.blocked_layer == RiskLayer.L0_KILL_SWITCH


def test_unknown_guard_does_not_clear_on_an_emergency_measurement(tmp_path):
    gate = _passing_gate()
    account = MagicMock()
    account.get_account_info.return_value = None
    mon = RealTimeRiskMonitor({"system": {"data_dir": str(tmp_path)}})
    mon.inject_dependencies(account_manager=account, risk_gate=gate)
    mon._check_margin_risk()
    assert gate.is_margin_observation_unknown() is True

    # Measured 90% utilization: real risk path must handle it; the blind guard
    # must never clear on this unsafe measurement and expose a debounce window.
    account.get_account_info.return_value = {
        "details": [{"ccy": "USDT", "eq": "100", "frozenBal": "90"}]
    }
    score = mon._check_margin_risk()
    assert score.score == pytest.approx(0.9)
    assert score.level == RiskAlertLevel.EMERGENCY
    assert score.details.get("unknown") is not True
    assert gate.is_margin_observation_unknown() is True
    blocked = gate.validate(_open_signal())
    assert blocked.passed is False and blocked.blocked_layer == RiskLayer.L1_PRE_TRADE

    account.get_account_info.return_value = {
        "details": [{"ccy": "USDT", "eq": "100", "availEq": "99", "frozenBal": "1"}]
    }
    safe = mon._check_margin_risk()
    assert safe.details.get("unknown") is not True
    assert gate.is_margin_observation_unknown() is False


class _GuardGate:
    def __init__(self):
        self.enabled = False
        self.note_calls = []
        self.enable_calls = []

    def is_kill_switch_enabled(self):
        return self.enabled

    def note_margin_observation(self, *, measured, reason=""):
        self.note_calls.append((measured, reason))

    def enable_kill_switch(self, reason="", by=""):
        self.enabled = True
        self.enable_calls.append((reason, by))


def _monitor_for_mitigation(tmp_path):
    return RealTimeRiskMonitor({
        "system": {"data_dir": str(tmp_path)},
        "risk_monitor": {"auto_mitigation": {
            "enabled": True, "emergency_stop_target": "kill_switch",
            "emergency_stop_min_hits": 1, "emergency_stop_debounce_window_sec": 600,
        }},
    })


def _margin_event(unknown):
    return RiskEvent(
        event_id="risk_margin_r251", event_type="risk_margin",
        level=RiskAlertLevel.EMERGENCY, dimension=RiskDimension.MARGIN,
        message="margin risk: 100.00% [UNKNOWN]" if unknown else "margin risk: 92.00%",
        value=1.0 if unknown else 0.92, threshold=0.7,
        details={"unknown": True, "margin_ratio": None} if unknown else {"margin_ratio": 0.92},
        mitigation=MitigationAction.EMERGENCY_STOP,
    )


def test_unknown_margin_mitigation_engages_guard_not_kill_switch(tmp_path):
    gate = _GuardGate()
    mon = _monitor_for_mitigation(tmp_path)
    mon.inject_dependencies(risk_gate=gate)
    event = _margin_event(unknown=True)
    result = asyncio.run(mon._mitigate_emergency_stop(event, "margin"))
    assert result == "transient_block:margin_unknown"
    assert gate.enabled is False and not gate.enable_calls
    assert gate.note_calls and gate.note_calls[-1][0] is False
    assert "UNKNOWN" in gate.note_calls[-1][1]


def test_measured_margin_emergency_still_arms_l0(tmp_path):
    gate = _GuardGate()
    mon = _monitor_for_mitigation(tmp_path)
    mon.inject_dependencies(risk_gate=gate)
    event = _margin_event(unknown=False)
    result = asyncio.run(mon._mitigate_emergency_stop(event, "margin"))
    assert result == "executed:kill_switch_frozen"
    assert gate.enabled is True
    assert gate.enable_calls and "margin" in gate.enable_calls[0][1]
    assert "unknown" not in gate.enable_calls[0][0].lower()
