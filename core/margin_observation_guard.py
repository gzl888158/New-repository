# -*- coding: utf-8 -*-
"""r251: transient fail-closed guard for unmeasurable margin/account observations.

An UNKNOWN margin reading must block NEW entries immediately, but it is not a
measured threshold breach. Previously it was represented as a saturated
EMERGENCY score and armed the persistent L0 KillSwitch; two proxy blips in ten
minutes then required operator tokens to resume even though real margin usage
was around 1%. This in-memory guard is fail-closed while observation is blind
and auto-clears on the next valid measurement. It never disables a real L0
armed for an actual risk breach.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict


class MarginObservationGuard:
    """Thread-safe state shared by RiskMonitor (writer) and RiskGate (reader)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._unknown = False
        self._reason = ""
        self._unknown_since: float | None = None
        self._last_observation_at: float | None = None
        self._last_recovery_at: float | None = None
        self._unknown_episodes = 0
        self._recoveries = 0

    def note_observation(self, *, measured: bool, reason: str = "") -> None:
        """Record a successful measurement or an unavailable observation."""
        now = time.time()
        with self._lock:
            self._last_observation_at = now
            if measured:
                if self._unknown:
                    self._unknown = False
                    self._reason = ""
                    self._unknown_since = None
                    self._last_recovery_at = now
                    self._recoveries += 1
            else:
                if not self._unknown:
                    self._unknown = True
                    self._unknown_since = now
                    self._unknown_episodes += 1
                self._reason = str(reason or "margin observation unavailable")[:500]

    def is_blocking(self) -> bool:
        with self._lock:
            return self._unknown

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "unknown": self._unknown,
                "blocking_new_entries": self._unknown,
                "reason": self._reason,
                "unknown_since": self._unknown_since,
                "last_observation_at": self._last_observation_at,
                "last_recovery_at": self._last_recovery_at,
                "unknown_episodes": self._unknown_episodes,
                "recoveries": self._recoveries,
                "auto_recover": True,
            }
