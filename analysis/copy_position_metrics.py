"""带单员当前持仓的纯量化指标；不访问网络，不使用收益或胜率加权。"""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Set

_DIRECTIONS = {"long": "long", "buy": "long", "short": "short", "sell": "short"}
_NEUTRAL_REASONS = {
    "invalid_leverage", "invalid_margin", "invalid_open_time", "invalid_side",
    "leader_both_sides", "leader_direction_disagreement", "missing_symbol",
    "non_finite_value", "zero_margin", "balanced_margin",
}


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _round(value: float, digits: int = 6) -> float:
    return round(float(value), digits) if math.isfinite(value) else 0.0


def _age_hours(value: Any, observed_at: float) -> Optional[float]:
    timestamp = _finite(value)
    if timestamp is None or timestamp <= 0:
        return None
    if timestamp > 10_000_000_000:  # OKX openTime 为毫秒 epoch
        timestamp /= 1000.0
    age = observed_at - timestamp
    return age / 3600.0 if 0 <= age <= 100 * 365 * 24 else None


def _hhi(values: Iterable[float]) -> float:
    positive = [value for value in values if value > 0]
    total = sum(positive)
    return sum((value / total) ** 2 for value in positive) if total > 0 else 0.0


def _ages(values: List[float]) -> Dict[str, Optional[float]]:
    if not values:
        return {"age_median_hours": None, "age_max_hours": None}
    return {
        "age_median_hours": _round(statistics.median(values), 3),
        "age_max_hours": _round(max(values), 3),
    }


def _leader_directions(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    margins: Dict[str, Dict[str, float]] = defaultdict(lambda: {"long": 0.0, "short": 0.0})
    for row in rows:
        margins[row["leader_code"]][row["side"]] += row["margin"]
    return margins


def _symbol_metrics(symbol: str, rows: List[Dict[str, Any]], reasons: Set[str]) -> Dict[str, Any]:
    long_margin = sum(row["margin"] for row in rows if row["side"] == "long")
    short_margin = sum(row["margin"] for row in rows if row["side"] == "short")
    total_margin = long_margin + short_margin
    leader_margins = _leader_directions(rows)
    active = {code: value for code, value in leader_margins.items()
              if value["long"] > 0 or value["short"] > 0}
    long_leaders = sum(1 for value in active.values()
                       if value["long"] > 0 and value["short"] == 0)
    short_leaders = sum(1 for value in active.values()
                        if value["short"] > 0 and value["long"] == 0)
    if any(value["long"] > 0 and value["short"] > 0 for value in active.values()):
        reasons.add("leader_both_sides")
    if long_leaders and short_leaders:
        reasons.add("leader_direction_disagreement")
    if rows and total_margin <= 0:
        reasons.add("zero_margin")
    score = (long_margin - short_margin) / total_margin if total_margin > 0 else 0.0
    if total_margin > 0 and score == 0:
        reasons.add("balanced_margin")
    direction = "neutral" if reasons & _NEUTRAL_REASONS else ("long" if score > 0 else "short")
    weighted_leverage = sum(row["margin"] * row["leverage"] for row in rows)
    denominator = sum(row["margin"] for row in rows)
    active_count = len(active)
    return {
        "symbol": symbol,
        "direction": direction,
        "net_direction_score": _round(score),
        "long_margin_usdt": _round(long_margin),
        "short_margin_usdt": _round(short_margin),
        "total_margin_usdt": _round(total_margin),
        "margin_consensus": _round(max(long_margin, short_margin) / total_margin) if total_margin else 0.0,
        "leader_consensus": _round(max(long_leaders, short_leaders) / active_count) if active_count else 0.0,
        "long_leader_count": long_leaders,
        "short_leader_count": short_leaders,
        "leader_count": active_count,
        "position_count": len(rows),
        "weighted_leverage": _round(weighted_leverage / denominator, 4) if denominator else 0.0,
        "max_leverage": _round(max((row["leverage"] for row in rows), default=0.0), 4),
        **_ages([row["age_hours"] for row in rows if row["age_hours"] is not None]),
        "reason_codes": sorted(reasons),
    }


def _clean_position(raw: Dict[str, Any], leader_code: str, observed_at: float,
                    reasons: Set[str]) -> Optional[Dict[str, Any]]:
    side = _DIRECTIONS.get(str(raw.get("side") or "").lower())
    margin = _finite(raw.get("margin_usdt"))
    leverage = _finite(raw.get("leverage"))
    age = _age_hours(raw.get("open_time"), observed_at)
    if side is None:
        reasons.add("invalid_side")
    if margin is None:
        reasons.add("non_finite_value")
    elif margin < 0:
        reasons.add("invalid_margin")
    if leverage is None:
        reasons.add("non_finite_value")
    elif leverage < 0 or (margin is not None and margin > 0 and leverage == 0):
        reasons.add("invalid_leverage")
    if age is None:
        reasons.add("invalid_open_time")
    if side is None or margin is None or margin < 0 or leverage is None or leverage < 0:
        return None
    if margin > 0 and leverage == 0:
        return None
    return {"leader_code": leader_code, "side": side, "margin": margin,
            "leverage": leverage, "age_hours": age}


def build_position_metrics(leaders: List[Dict[str, Any]], observed_at: float) -> Dict[str, Any]:
    """聚合已规范化持仓；冲突或数据缺陷只降质量，不推测方向。"""
    now = _finite(observed_at)
    if now is None or now <= 0:
        raise ValueError("observed_at must be a finite positive epoch timestamp")
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    symbol_reasons: Dict[str, Set[str]] = defaultdict(set)
    global_reasons: Set[str] = set()
    for leader in leaders if isinstance(leaders, list) else []:
        if not isinstance(leader, dict):
            global_reasons.add("invalid_leader")
            continue
        code = str(leader.get("unique_code") or "")
        positions = leader.get("positions")
        if not isinstance(positions, list):
            global_reasons.add("missing_positions")
            continue
        for raw in positions:
            if not isinstance(raw, dict):
                global_reasons.add("invalid_position")
                continue
            symbol = str(raw.get("inst_id") or "").strip().upper()
            if not symbol:
                global_reasons.add("missing_symbol")
                continue
            reasons = symbol_reasons[symbol]
            row = _clean_position(raw, code, now, reasons)
            if row is not None:
                groups[symbol].append(row)
    symbols = {symbol: _symbol_metrics(symbol, groups[symbol], symbol_reasons[symbol])
               for symbol in sorted(set(groups) | set(symbol_reasons))}
    rows = [row for group in groups.values() for row in group]
    margins = [row["margin"] for row in rows]
    total_margin = sum(margins)
    leader_totals: Dict[str, float] = defaultdict(float)
    for row in rows:
        leader_totals[row["leader_code"]] += row["margin"]
    if not rows:
        global_reasons.add("no_positions")
    totals = {
        "position_count": len(rows),
        "long_margin_usdt": _round(sum(row["margin"] for row in rows if row["side"] == "long")),
        "short_margin_usdt": _round(sum(row["margin"] for row in rows if row["side"] == "short")),
        "total_margin_usdt": _round(total_margin),
        "weighted_leverage": _round(sum(row["margin"] * row["leverage"] for row in rows) / total_margin, 4) if total_margin else 0.0,
        "max_leverage": _round(max((row["leverage"] for row in rows), default=0.0), 4),
        "symbol_concentration_hhi": _round(_hhi(item["total_margin_usdt"] for item in symbols.values())),
        "leader_concentration_hhi": _round(_hhi(leader_totals.values())),
        **_ages([row["age_hours"] for row in rows if row["age_hours"] is not None]),
    }
    return {"schema": "copy_position_snapshot.v1", "observed_at": _round(now, 3),
            "symbols": symbols, "totals": totals, "reason_codes": sorted(global_reasons)}
