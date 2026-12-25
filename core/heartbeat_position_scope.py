# -*- coding: utf-8 -*-
"""r255: fail-closed scope for heartbeat when one symbol/side has multiple positions.

OKX long/short mode can hold an engine-managed isolated position and a manual
cross position for the same instId+posSide. Heartbeat TP/SL orders are keyed
only by symbol+side, so right-sizing either one can cancel the other's stop.
Until ownership is position-mode aware, skip automated protection mutation for
the ambiguous bucket; leave all existing exchange-side stops untouched.
"""
from __future__ import annotations
from collections import Counter
from typing import Any, Dict, Iterable, Set, Tuple


def _side(pos: Dict[str, Any]) -> str:
    raw = str(pos.get("posSide", "net") or "net")
    if raw in ("long", "short"):
        return raw
    return "long" if float(pos.get("pos", 0) or 0) >= 0 else "short"


def ambiguous_position_buckets(positions: Iterable[Dict[str, Any]]) -> Set[Tuple[str, str]]:
    """Return (instId, long/short) buckets containing more than one live position."""
    counts: Counter = Counter()
    for p in positions or []:
        if not isinstance(p, dict) or float(p.get("pos", 0) or 0) == 0:
            continue
        inst = str(p.get("instId") or "")
        if inst:
            counts[(inst, _side(p))] += 1
    return {key for key, n in counts.items() if n > 1}
