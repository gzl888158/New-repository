"""r236: freshness/boot-identity gate for /api/health trading readiness.

The r234 health view trusted the boolean contents of risk_gate_status.json.
Right after a restart that file is still the previous engine's snapshot, so a
new boot briefly reported ready before its own risk gate had been exported.
Keep this small pure module outside the health view for isolated tests.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

RISK_STATE_MAX_AGE_SECONDS = 180.0
_BOOT_ALIGN_TOLERANCE_SECONDS = 2.0
_FUTURE_TOLERANCE_SECONDS = 5.0


def _parse_timestamp(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _result(fresh: bool, age: Optional[float], reason: str) -> Dict[str, Any]:
    return {
        "risk_state_fresh": fresh,
        "risk_state_age_seconds": round(age, 2) if age is not None else None,
        "risk_state_reason": reason,
    }


def assess_risk_snapshot_freshness(gate_status: Any, boot_fingerprint: Any,
                                   heartbeat: Any, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Require a fresh gate snapshot written by the current boot (pid+start match).

    Missing/corrupt metadata fails closed. A gate written before the current
    boot's fingerprint/heartbeat identity is stale even if less than the age
    limit; old kill_switch state is persistent config and is not age-gated.
    """
    now = now or datetime.now()
    gate = gate_status if isinstance(gate_status, dict) else None
    last_update = _parse_timestamp(gate.get("last_update")) if gate is not None else None
    if last_update is None:
        return _result(False, None, "timestamp_missing")

    boot = boot_fingerprint if isinstance(boot_fingerprint, dict) else {}
    hb = heartbeat if isinstance(heartbeat, dict) else {}
    boot_time = _parse_timestamp(boot.get("recorded_at"))
    heartbeat_start = _parse_timestamp(hb.get("start_time"))
    boot_pid, hb_pid = boot.get("pid"), hb.get("pid")
    if boot_time is None or heartbeat_start is None or boot_pid is None or hb_pid is None:
        age = (now - last_update).total_seconds()
        return _result(False, age, "boot_metadata_missing")
    if str(boot_pid) != str(hb_pid):
        age = (now - last_update).total_seconds()
        return _result(False, age, "boot_pid_mismatch")

    age = (now - last_update).total_seconds()
    current_boot_started = max(boot_time, heartbeat_start)
    if (current_boot_started - last_update).total_seconds() > _BOOT_ALIGN_TOLERANCE_SECONDS:
        return _result(False, age, "pre_boot_snapshot")
    if age < -_FUTURE_TOLERANCE_SECONDS:
        return _result(False, age, "timestamp_in_future")
    if age > RISK_STATE_MAX_AGE_SECONDS:
        return _result(False, age, "stale_age")
    return _result(True, age, "fresh")
