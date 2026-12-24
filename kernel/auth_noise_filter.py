"""r234: drop caller-side ERROR copies of an already-observed auth circuit.

The private-auth breaker is a deliberate local fail-closed state.  While it is
open, callers that keep asking the client for balances/positions/orders receive
the structured ``auth_circuit_open`` response and often log it as an ERROR at
every poll tick.  The transition itself is already recorded by
``IpRejectionLedger`` (warning/critical) and the breaker skip is rate-limited by
the mixin.  Repeating the same structured error from every caller only buries
real alerts and fills the error log.

This module is a loguru sink filter, deliberately narrow:

* ERROR level only (WARNING/INFO/DEBUG/CRITICAL are untouched);
* the message must contain the exact structured code ``auth_circuit_open``;
* no module-specific allow-list is needed because only this structured code is
  produced by ``_auth_gate_blocked_response``.

A rare caller error that does not include the structured code is still kept;
so are the breaker's own rate-limited summary/critical records (they contain
``OKX-auth-circuit`` / ``OKX-50110``, not this code).
"""
from __future__ import annotations

from typing import Any, Mapping

AUTH_CIRCUIT_CODE = "auth_circuit_open"


def is_repeated_auth_circuit_error(record: Mapping[str, Any]) -> bool:
    """Return True only for ERROR records carrying the structured circuit code."""
    level = record.get("level")
    if isinstance(level, str):
        level_name = level
    else:
        level_name = getattr(level, "name", None) or (level or {}).get("name", "")
    if str(level_name).upper() != "ERROR":
        return False
    return AUTH_CIRCUIT_CODE in str(record.get("message", ""))


def keep_record_without_auth_circuit_noise(record: Mapping[str, Any]) -> bool:
    """loguru sink filter: False drops the record, True keeps it."""
    return not is_repeated_auth_circuit_error(record)
