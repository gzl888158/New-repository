"""r234: trading-readiness view for the liveness-only /api/health endpoint.

Kept outside the already-long health_routes.register_routes function so the
complexity freeze gate stays meaningful.  File reads are isolated here and
missing/corrupt risk state is reported as unknown/not ready, never as healthy.
"""
import json
import os

from kernel.pause_state import derive_pause_state
from dashboard.health_freshness import assess_risk_snapshot_freshness


def _load_json_object(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def derive_trading_health(gate_status, kill_switch_state):
    """Return readiness fields; ready only when gate says unpaused and L0 is known unarmed."""
    gate = gate_status if isinstance(gate_status, dict) else None
    gate_present = gate is not None
    pause = derive_pause_state(gate)
    paused = bool(pause["effective_paused"]) if gate_present else None
    kill_raw = kill_switch_state.get("enabled") if isinstance(kill_switch_state, dict) else None
    kill_enabled = bool(kill_raw) if kill_raw is not None else None
    ready = bool(gate_present and paused is False and kill_enabled is False)
    reason = None
    if gate_present and pause.get("source") == "global":
        reason = (pause.get("global") or {}).get("pause_reason")
    return {
        "trading_ready": ready,
        "trading_paused": paused,
        "pause_source": pause.get("source", "missing"),
        "pause_reason": reason,
        "kill_switch_enabled": kill_enabled,
        "risk_state_updated_at": gate.get("last_update") if gate_present else None,
    }


def assess_trading_health(data_dir, now=None):
    """Read risk snapshots from data_dir and return the additive health fields."""
    gate_status = _load_json_object(os.path.join(data_dir, "risk_gate_status.json"))
    kill_state = _load_json_object(os.path.join(data_dir, "kill_switch_state.json"))
    boot = _load_json_object(os.path.join(data_dir, "boot_fingerprint.json"))
    heartbeat = _load_json_object(os.path.join(data_dir, "heartbeat.json"))
    result = derive_trading_health(gate_status, kill_state)
    freshness = assess_risk_snapshot_freshness(gate_status, boot, heartbeat, now=now)
    result.update(freshness)
    if freshness["risk_state_fresh"] is not True:
        result["trading_ready"] = False
        result["trading_ready_reason"] = freshness["risk_state_reason"]
    else:
        result["trading_ready_reason"] = None if result["trading_ready"] else "risk_gate_or_kill_switch_not_ready"
    return result
