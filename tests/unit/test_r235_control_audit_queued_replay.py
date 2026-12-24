"""r235: a queued-control notification is not proof the engine processed the command.

Live 2026-12-24 10:30:27: dashboard wrote a ``queued:control_channel...`` audit row
for the operator-authorized L0 release before the engine's lazily-created gate
was initialized.  ``ControlCommandGate._replay`` replayed that queued row as
"already processed", so the engine skipped the only copy of the command as
``duplicate_skipped`` and L0 remained armed until a second request id was sent.
Replay must ignore non-terminal queued notifications but keep deduping actual
applied/processed rows across restarts.
"""
from __future__ import annotations

import json

from core.control_audit import ControlCommandGate, append_control_audit
from core.control_channel import CommandDispatcher, send_command


def _rows(path):
    return [json.loads(x) for x in open(path, encoding="utf-8") if x.strip()]


def test_queued_dashboard_notification_is_not_treated_as_processed(tmp_path):
    audit = str(tmp_path / "control_audit.jsonl")
    rid = "r235-queued-1"
    append_control_audit(
        "kill_switch_toggle", {"enable": False},
        "queued:control_channel:applied:operator_token",
        request_id=rid, source="dashboard_http", audit_path=audit,
    )

    fresh_gate = ControlCommandGate(audit_path=audit)
    assert fresh_gate.should_process(rid) is True, \
        "dashboard's queued notification must not poison the engine's fresh idempotency gate"

    fresh_gate.record("kill_switch_toggle", {"enable": False},
                      "applied:proof_verified", request_id=rid, source="dashboard")
    restarted_gate = ControlCommandGate(audit_path=audit)
    assert restarted_gate.should_process(rid) is False, \
        "a real processed audit row must keep cross-restart idempotency"


def test_lazy_gate_replay_does_not_starve_dispatcher_of_queued_command(tmp_path):
    channel = str(tmp_path / "control_commands.jsonl")
    offset = str(tmp_path / "control_channel_offset.json")
    audit = str(tmp_path / "control_audit.jsonl")
    rid = send_command(
        "kill_switch_toggle", {"enable": False, "reason": "r235 regression"},
        request_id="r235-queued-2", channel_path=channel,
    )
    append_control_audit(
        "kill_switch_toggle", {"enable": False},
        "queued:control_channel:applied:operator_token",
        request_id=rid, source="dashboard_http", audit_path=audit,
    )

    # Reproduce live order: command + notification exist before the engine's
    # lazy gate is first constructed.
    gate = ControlCommandGate(audit_path=audit)
    calls = []
    dispatcher = CommandDispatcher(gate, channel_path=channel, offset_path=offset)
    dispatcher.register("kill_switch_toggle", lambda p: calls.append(p) or "applied:proof_verified")
    dispatcher.poll()

    assert calls == [{"enable": False, "reason": "r235 regression"}], \
        "queued command must be consumed exactly once despite the queued audit row"
    results = [r["result"] for r in _rows(audit)]
    assert "queued:control_channel:applied:operator_token" in results
    assert results.count("applied:proof_verified") == 1

    dispatcher.poll()  # same channel offset: no duplicate
    assert len(calls) == 1
