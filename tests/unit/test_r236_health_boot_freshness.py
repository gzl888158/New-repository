"""r236: a pre-restart risk_gate snapshot must not make the new boot look ready.

Live 2026-12-24 11:10: r235 loaded with boot 682c030/pid23112.  At 11:10:38–48
/api/health returned status=ok, trading_ready=true using the OLD process's
risk_gate_status.json (last_update 11:09:59), while the new engine's risk was
still its zero seed and the gate had not yet been exported.  Only after the new
gate write at 11:11:54 was the engine really ready.  Readiness must additionally
require a gate snapshot from THIS boot, fresh relative to wall clock.
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from dashboard.trading_health_view import assess_trading_health

NOW = datetime(2026, 12, 24, 11, 10, 38)
BOOT = {"commit": "682c030", "pid": 23112, "recorded_at": "2026-12-24T11:10:33.000000"}
HEARTBEAT = {"pid": 23112, "start_time": "2026-12-24T11:10:34.900000",
             "last_update": "2026-12-24T11:10:38.000000", "status": "running"}


def _gate(last_update):
    return {
        "trading_paused": False, "pause_source": "none",
        "global": {"is_paused": False, "pause_reason": None},
        "l4": {"trading_paused": False}, "l5": {"emergency_triggered": False},
        "last_update": last_update,
    }


def _write(tmp_path, name, value):
    (tmp_path / name).write_text(json.dumps(value), encoding="utf-8")


def _dir(tmp_path, gate_update, boot=BOOT, hb=HEARTBEAT, kill=False):
    _write(tmp_path, "risk_gate_status.json", _gate(gate_update))
    _write(tmp_path, "kill_switch_state.json", {"enabled": kill})
    if boot is not None:
        _write(tmp_path, "boot_fingerprint.json", boot)
    if hb is not None:
        _write(tmp_path, "heartbeat.json", hb)
    return str(tmp_path)


def test_pre_boot_gate_snapshot_cannot_make_new_boot_ready(tmp_path):
    # Exactly the r235 load window: old gate 11:09:59, new boot 11:10:33/pid23112.
    out = assess_trading_health(
        _dir(tmp_path, "2026-12-24T11:09:59.000000"), now=NOW)
    assert out["trading_paused"] is False and out["kill_switch_enabled"] is False
    assert out["risk_state_fresh"] is False
    assert out["risk_state_reason"] == "pre_boot_snapshot"
    assert out["risk_state_age_seconds"] == pytest.approx(39.0)
    assert out["trading_ready"] is False, \
        "a gate written by the previous process is not current-boot readiness"
    assert out["trading_ready_reason"] == "pre_boot_snapshot"


def test_gate_written_after_new_boot_becomes_ready(tmp_path):
    out = assess_trading_health(
        _dir(tmp_path, "2026-12-24T11:11:54.000000"), now=datetime(2026, 12, 24, 11, 12, 0))
    assert out["risk_state_fresh"] is True
    assert out["risk_state_reason"] == "fresh"
    assert out["risk_state_age_seconds"] == pytest.approx(6.0)
    assert out["trading_ready"] is True and out["trading_ready_reason"] is None


def test_stale_gate_degrades_even_when_flags_are_unpaused(tmp_path):
    out = assess_trading_health(
        _dir(tmp_path, "2026-12-24T11:11:00.000000"), now=datetime(2026, 12, 24, 11, 15, 0))
    assert out["risk_state_fresh"] is False
    assert out["risk_state_reason"] == "stale_age"
    assert out["risk_state_age_seconds"] == pytest.approx(240.0)
    assert out["trading_ready"] is False


def test_future_gate_timestamp_is_not_trusted(tmp_path):
    out = assess_trading_health(
        _dir(tmp_path, "2026-12-24T11:12:38.000000"), now=NOW)
    assert out["risk_state_fresh"] is False
    assert out["risk_state_reason"] == "timestamp_in_future"
    assert out["trading_ready"] is False


@pytest.mark.parametrize("boot,hb,expected", [
    (None, None, "boot_metadata_missing"),
    (BOOT, None, "boot_metadata_missing"),
    ({**BOOT, "pid": 9752}, HEARTBEAT, "boot_pid_mismatch"),
])
def test_missing_or_mismatched_boot_identity_fails_closed(tmp_path, boot, hb, expected):
    out = assess_trading_health(
        _dir(tmp_path, "2026-12-24T11:10:34.000000", boot=boot, hb=hb), now=NOW)
    assert out["risk_state_fresh"] is False
    assert out["risk_state_reason"] == expected
    assert out["trading_ready"] is False


def test_missing_or_invalid_gate_timestamp_fails_closed(tmp_path):
    for value in (None, "", "not-a-time"):
        out = assess_trading_health(
            _dir(tmp_path, value), now=NOW)
        assert out["risk_state_fresh"] is False
        assert out["risk_state_reason"] == "timestamp_missing"
        assert out["risk_state_age_seconds"] is None
        assert out["trading_ready"] is False


def test_old_paused_semantics_and_derive_contract_remain_unchanged(tmp_path):
    # No side effects on r234's pure function or its pause fields.
    _write(tmp_path, "risk_gate_status.json", {
        "trading_paused": True, "pause_source": "global",
        "global": {"is_paused": True, "pause_reason": "Equity baseline unavailable; trading remains paused"},
        "l4": {"trading_paused": False}, "l5": {"emergency_triggered": False},
        "last_update": "2026-12-24T11:11:54",
    })
    _write(tmp_path, "kill_switch_state.json", {"enabled": False})
    _write(tmp_path, "boot_fingerprint.json", BOOT)
    _write(tmp_path, "heartbeat.json", HEARTBEAT)
    out = assess_trading_health(str(tmp_path), now=datetime(2026, 12, 24, 11, 12, 0))
    assert out["trading_paused"] is True
    assert out["pause_source"] == "global"
    assert out["pause_reason"] == "Equity baseline unavailable; trading remains paused"
    assert out["risk_state_fresh"] is True
    assert out["trading_ready"] is False, "fresh risk snapshot does not override global pause"
