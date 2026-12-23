"""r229: pure parsers for scheduler-side strategy/rule health telemetry.

Live evidence before this fix:
- trend / ema_trend store `_last_signal_time` as `Dict[str, datetime]`; the
  StrategyManager heartbeat loop only accepted numeric dict values and logged
  "dict is empty, skipping heartbeat check", so trend heartbeats were never checked.
- RuleEngine.get_rule_stats() exposes `matched_count`; the maintenance loop read
  `s["matches"]` and raised KeyError on every cycle, silently skipping low-precision
  rule analysis.

Both helpers here are pure and side-effect free, keeping scheduling code small and
making the parsing rules unit-testable without starting an engine.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


def normalize_signal_time(value: Any) -> Optional[datetime]:
    """Best-effort convert one strategy timestamp to a naive local datetime."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            stamp = float(value)
            if not math.isfinite(stamp) or stamp <= 0:
                return None
            dt = datetime.fromtimestamp(stamp)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def latest_strategy_signal_time(raw: Any) -> Optional[datetime]:
    """Return the newest timestamp in a strategy's `_last_signal_time` value.

    Supports both shapes in production: grid (symbol -> epoch float, plus optional
    `_heartbeat`) and trend/ema_trend (symbol -> datetime / ISO string).
    """
    if isinstance(raw, dict):
        parsed = [normalize_signal_time(v) for v in raw.values()]
        valid = [v for v in parsed if v is not None]
        return max(valid) if valid else None
    return normalize_signal_time(raw)


def low_precision_rules(stats: Optional[Dict[str, Any]], *, min_matches: int = 50,
                        precision_threshold: float = 0.3
                        ) -> List[Tuple[str, float, int]]:
    """Extract (rule_id, precision, matches) for low-precision active rules.

    Handles the real `get_rule_stats()` schema (`matched_count`) and the legacy
    `matches` spelling so a telemetry schema drift can never abort the whole
    low-precision analysis again.
    """
    result: List[Tuple[str, float, int]] = []
    for rid, entry in (stats or {}).items():
        if not isinstance(entry, dict):
            continue
        raw_matches = entry.get("matched_count", entry.get("matches", 0))
        try:
            matches = int(raw_matches or 0)
            precision = float(entry.get("precision", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if matches > min_matches and precision < precision_threshold:
            result.append((str(rid), precision, matches))
    return result
