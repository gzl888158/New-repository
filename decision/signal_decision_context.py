"""信号决策上下文纯契约：不依赖交易、Web 或存储服务。"""
import copy
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


SCHEMA_VERSION = "agi_signal.v1"
_DIRECTION_ALIASES = {
    "long": "long",
    "buy": "long",
    "short": "short",
    "sell": "short",
}


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _normalize_direction(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return _DIRECTION_ALIASES.get(value.strip().lower())


def _parse_datetime(value: Any) -> Optional[datetime]:
    """兼容 aware/naive datetime、ISO 字符串和 epoch 秒。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        timestamp = _finite_float(value)
        if timestamp is None:
            return None
        try:
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        timestamp = _finite_float(text)
        if timestamp is not None:
            try:
                return datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_now(now: Any) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    resolved = _parse_datetime(now)
    if resolved is None:
        raise ValueError("now 必须是 ISO 时间、epoch 秒或 datetime")
    return resolved


def _iso_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _json_safe(value: Any) -> Any:
    """递归清除 NaN/Inf，并把非 JSON 原生值降级为字符串。"""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        parsed = _parse_datetime(value)
        return _iso_time(parsed) if parsed is not None else None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _empty_evidence() -> Dict[str, Any]:
    return {"direction": None, "adx": None, "observed_at": None, "votes": {}}


def build_direction_consensus(
    evidence: Dict[str, Dict[str, Any]],
    requested_direction: str,
    required_timeframes: Tuple[str, ...] = ("1H", "4H"),
    min_direction_score: float = 0.35,
    min_adx: float = 25.0,
    max_evidence_age_seconds: float = 900.0,
    now: Any = None,
) -> Dict[str, Any]:
    """融合多周期方向；任何证据缺陷都 fail-closed 为 neutral。"""
    now_dt = _resolve_now(now)
    score_floor = _finite_float(min_direction_score)
    adx_floor = _finite_float(min_adx)
    max_age = _finite_float(max_evidence_age_seconds)
    if score_floor is None or score_floor < 0:
        raise ValueError("min_direction_score 必须是有限非负数")
    if adx_floor is None or adx_floor < 0:
        raise ValueError("min_adx 必须是有限非负数")
    if max_age is None or max_age < 0:
        raise ValueError("max_evidence_age_seconds 必须是有限非负数")

    source = evidence if isinstance(evidence, dict) else {}
    clean_evidence: Dict[str, Any] = {}
    reasons: List[str] = []
    timeframe_directions: List[str] = []
    timeframes = tuple(str(item) for item in required_timeframes)
    if not timeframes:
        reasons.append("missing_timeframes")

    for timeframe in timeframes:
        raw = source.get(timeframe)
        if not isinstance(raw, dict):
            reasons.append("missing_timeframe:{}".format(timeframe))
            clean_evidence[timeframe] = _empty_evidence()
            continue

        direction_score = _finite_float(raw.get("direction"))
        adx = _finite_float(raw.get("adx"))
        observed_at = _parse_datetime(raw.get("observed_at"))
        votes = raw.get("votes") if isinstance(raw.get("votes"), dict) else {}
        clean_evidence[timeframe] = {
            "direction": direction_score,
            "adx": adx,
            "observed_at": _iso_time(observed_at) if observed_at is not None else None,
            "votes": _json_safe(votes),
        }

        if direction_score is None or adx is None:
            reasons.append("non_finite_evidence:{}".format(timeframe))
        if observed_at is None:
            reasons.append("invalid_observed_at:{}".format(timeframe))
        if direction_score is None or adx is None or observed_at is None:
            continue

        age = (now_dt - observed_at).total_seconds()
        if age > max_age:
            reasons.append("stale_evidence:{}".format(timeframe))
            continue
        if direction_score == 0:
            reasons.append("neutral_evidence:{}".format(timeframe))
            continue
        if abs(direction_score) < score_floor:
            reasons.append("weak_direction:{}".format(timeframe))
        if adx < adx_floor:
            reasons.append("weak_adx:{}".format(timeframe))
        timeframe_directions.append("long" if direction_score > 0 else "short")

    distinct_directions = set(timeframe_directions)
    if len(distinct_directions) > 1:
        reasons.append("timeframe_conflict")
    if reasons:
        return {
            "direction": "neutral",
            "accepted": False,
            "reasons": reasons,
            "evidence": clean_evidence,
        }
    if len(distinct_directions) != 1 or len(timeframe_directions) != len(timeframes):
        return {
            "direction": "neutral",
            "accepted": False,
            "reasons": ["insufficient_direction_evidence"],
            "evidence": clean_evidence,
        }

    consensus_direction = next(iter(distinct_directions))
    requested = _normalize_direction(requested_direction)
    if requested is None:
        return {
            "direction": consensus_direction,
            "accepted": False,
            "reasons": ["invalid_requested_direction"],
            "evidence": clean_evidence,
        }
    if requested != consensus_direction:
        return {
            "direction": consensus_direction,
            "accepted": False,
            "reasons": ["requested_direction_mismatch"],
            "evidence": clean_evidence,
        }
    return {
        "direction": consensus_direction,
        "accepted": True,
        "reasons": [],
        "evidence": clean_evidence,
    }


def _compute_gross_outcomes(direction: str, price: float, quantity: float,
                            take_profit: float, stop_loss: float) -> Optional[Tuple[float, float]]:
    side = _normalize_direction(direction)
    numbers = [_finite_float(value) for value in (price, quantity, take_profit, stop_loss)]
    if side is None or any(value is None or value <= 0 for value in numbers):
        return None
    current_price, qty, tp, sl = numbers
    if side == "long":
        if tp <= current_price or sl >= current_price:
            return None
        return (tp - current_price) * qty, (current_price - sl) * qty
    if tp >= current_price or sl <= current_price:
        return None
    return (current_price - tp) * qty, (sl - current_price) * qty


def compute_net_ev(
    direction: str,
    price: float,
    quantity: float,
    take_profit: float,
    stop_loss: float,
    probability: Optional[float],
    fees: float,
    slippage: float,
    funding: float = 0.0,
    spread: float = 0.0,
) -> Optional[float]:
    """计算 USDT 净期望；任何输入非法均返回 None。"""
    side = _normalize_direction(direction)
    p = _finite_float(probability)
    if side is None or p is None or not 0.0 <= p <= 1.0:
        return None
    outcomes = _compute_gross_outcomes(direction, price, quantity, take_profit, stop_loss)
    if outcomes is None:
        return None
    gross_profit, gross_loss = outcomes
    costs = [_finite_float(value) for value in (fees, slippage, funding, spread)]
    if any(value is None or value < 0 for value in costs):
        return None

    net_ev = p * gross_profit - (1.0 - p) * gross_loss - sum(costs)
    return net_ev if math.isfinite(net_ev) else None


def build_signal_decision_context(
    signal: Dict[str, Any],
    direction_result: Dict[str, Any],
    regime: str = "",
    raw_confidence: float = 0.0,
    rule_version: str = "rules.v1",
    now: Any = None,
    ttl_seconds: float = 120.0,
) -> Dict[str, Any]:
    """构建默认 shadow 上下文；不生成或伪造任何 ID、校准概率。"""
    created_dt = _resolve_now(now)
    ttl = _finite_float(ttl_seconds)
    if ttl is None or ttl < 0:
        raise ValueError("ttl_seconds 必须是有限非负数")
    source = signal if isinstance(signal, dict) else {}
    consensus = direction_result if isinstance(direction_result, dict) else {}
    reasons = consensus.get("reasons", [])
    if isinstance(reasons, (list, tuple)):
        direction_reasons = [str(reason) for reason in reasons]
    elif reasons:
        direction_reasons = [str(reasons)]
    else:
        direction_reasons = []
    confidence = _finite_float(raw_confidence)

    context = {
        "schema_version": SCHEMA_VERSION,
        "trace_id": source.get("trace_id"),
        "signal_id": source.get("signal_id"),
        "symbol": source.get("symbol", ""),
        "strategy": source.get("strategy") or source.get("strategy_name") or "",
        "created_at": _iso_time(created_dt),
        "expires_at": _iso_time(created_dt + timedelta(seconds=ttl)),
        "requested_direction": source.get("direction"),
        "direction": _normalize_direction(consensus.get("direction")) or "neutral",
        "direction_accepted": consensus.get("accepted") is True,
        "direction_reasons": direction_reasons,
        "timeframe_evidence": _json_safe(consensus.get("evidence", {})),
        "regime": regime or "",
        "raw_confidence": confidence,
        "calibrated_probability": None,
        "calibration_status": "insufficient_samples",
        "calibration_score": None,
        "calibration_sample_count": 0,
        "calibration_version": None,
        "net_ev_usdt": None,
        "risk_flags": [] if confidence is not None else ["invalid_raw_confidence"],
        "rule_version": rule_version,
    }
    return _json_safe(context)


def _sample_count(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def finalize_decision_context(
    context: Dict[str, Any],
    signal: Dict[str, Any],
    calibration: Optional[Dict[str, Any]] = None,
    costs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """返回上下文的深拷贝，用最新校准、成本和信号数量计算净 EV。"""
    finalized = copy.deepcopy(context)
    if calibration is not None:
        status = calibration.get("status") or "insufficient_samples"
        probability = _finite_float(calibration.get("probability"))
        calibrated = status == "calibrated" and probability is not None and 0.0 <= probability <= 1.0
        finalized["calibrated_probability"] = probability if calibrated else None
        finalized["calibration_score"] = _finite_float(calibration.get("raw_score"))
        finalized["calibration_status"] = str(status)
        finalized["calibration_sample_count"] = _sample_count(calibration.get("sample_count"))
        finalized["calibration_version"] = _json_safe(calibration.get("version"))
        if "reliability" in calibration:
            finalized["calibration_reliability"] = _json_safe(calibration.get("reliability"))

    latest = signal if isinstance(signal, dict) else {}
    latest_costs = costs if isinstance(costs, dict) else {}
    outcomes = _compute_gross_outcomes(
        latest.get("direction"), latest.get("price"), latest.get("quantity"),
        latest.get("take_profit"), latest.get("stop_loss"))
    finalized["gross_take_profit_usdt"] = outcomes[0] if outcomes is not None else None
    finalized["gross_stop_loss_usdt"] = outcomes[1] if outcomes is not None else None
    cost_values = {
        key: _finite_float(latest_costs.get(key))
        for key in ("fees", "slippage", "funding", "spread")
    }
    finalized["costs"] = cost_values
    finalized["net_ev_usdt"] = compute_net_ev(
        direction=latest.get("direction"),
        price=latest.get("price"),
        quantity=latest.get("quantity"),
        take_profit=latest.get("take_profit"),
        stop_loss=latest.get("stop_loss"),
        probability=finalized.get("calibrated_probability"),
        fees=cost_values["fees"],
        slippage=cost_values["slippage"],
        funding=cost_values["funding"],
        spread=cost_values["spread"],
    )
    return finalized


def _has_id(value: Any) -> bool:
    return value is not None and bool(str(value).strip())


def _validate_ids(context: Dict[str, Any], errors: List[str]) -> None:
    if not _has_id(context.get("trace_id")):
        errors.append("MISSING_TRACE_ID")
    if not _has_id(context.get("signal_id")):
        errors.append("MISSING_SIGNAL_ID")


def _validate_time(context: Dict[str, Any], now: Any, errors: List[str]) -> None:
    created_at = _parse_datetime(context.get("created_at"))
    expires_at = _parse_datetime(context.get("expires_at"))
    if created_at is None:
        errors.append("INVALID_CREATED_AT")
    if expires_at is None:
        errors.append("INVALID_EXPIRES_AT")
    if created_at is None or expires_at is None:
        return
    if expires_at <= created_at:
        errors.append("INVALID_EXPIRES_AT")
        return
    current = _resolve_now(now)
    if current < created_at:
        errors.append("CONTEXT_NOT_YET_VALID")
    if current >= expires_at:
        errors.append("CONTEXT_EXPIRED")


def _validate_evidence(context: Dict[str, Any], errors: List[str]) -> None:
    evidence = context.get("timeframe_evidence")
    if not isinstance(evidence, dict) or not evidence:
        errors.append("MISSING_TIMEFRAME_EVIDENCE")
        return
    for timeframe in sorted(evidence):
        item = evidence[timeframe]
        if not isinstance(item, dict):
            errors.append("INVALID_TIMEFRAME_EVIDENCE:{}".format(timeframe))
            continue
        for field in ("direction", "adx"):
            value = item.get(field)
            if value is not None and _finite_float(value) is None:
                errors.append("INVALID_TIMEFRAME_EVIDENCE:{}".format(timeframe))
                break


def validate_decision_context(
    context: Dict[str, Any],
    is_close: bool = False,
    now: Any = None,
    enforce: bool = False,
) -> List[str]:
    """返回稳定原因码；平仓刻意绕开开仓结构和时间门槛。"""
    if not isinstance(context, dict):
        return ["INVALID_CONTEXT"]
    errors: List[str] = []
    _validate_ids(context, errors)
    if is_close:
        return errors

    if context.get("schema_version") != SCHEMA_VERSION:
        errors.append("INVALID_SCHEMA_VERSION")
    if not isinstance(context.get("symbol"), str) or not context.get("symbol").strip():
        errors.append("MISSING_SYMBOL")
    if not isinstance(context.get("strategy"), str) or not context.get("strategy").strip():
        errors.append("MISSING_STRATEGY")

    requested = _normalize_direction(context.get("requested_direction"))
    direction = _normalize_direction(context.get("direction"))
    if requested is None:
        errors.append("INVALID_REQUESTED_DIRECTION")
    if context.get("direction") != "neutral" and direction is None:
        errors.append("INVALID_DIRECTION")
    accepted = context.get("direction_accepted")
    if not isinstance(accepted, bool):
        errors.append("INVALID_DIRECTION_ACCEPTED")
    elif accepted and (direction is None or direction != requested):
        errors.append("DIRECTION_MISMATCH")
    if not isinstance(context.get("direction_reasons"), list):
        errors.append("INVALID_DIRECTION_REASONS")
    if not isinstance(context.get("risk_flags"), list):
        errors.append("INVALID_RISK_FLAGS")
    if _finite_float(context.get("raw_confidence")) is None:
        errors.append("INVALID_RAW_CONFIDENCE")
    if "costs" in context:
        costs = context.get("costs")
        if not isinstance(costs, dict):
            errors.append("INVALID_COSTS")
        else:
            for field in ("fees", "slippage", "funding", "spread"):
                value = _finite_float(costs.get(field))
                if value is None or value < 0:
                    errors.append("INVALID_COST:{}".format(field))

    _validate_time(context, now, errors)
    _validate_evidence(context, errors)

    if "calibrated_probability" not in context:
        errors.append("MISSING_CALIBRATED_PROBABILITY")
    elif context["calibrated_probability"] is not None:
        probability = _finite_float(context["calibrated_probability"])
        if probability is None or not 0.0 <= probability <= 1.0:
            errors.append("INVALID_CALIBRATED_PROBABILITY")
    if not isinstance(context.get("calibration_status"), str) or not context.get("calibration_status"):
        errors.append("MISSING_CALIBRATION_STATUS")
    if "net_ev_usdt" not in context:
        errors.append("MISSING_NET_EV_USDT")
    elif context["net_ev_usdt"] is not None and _finite_float(context["net_ev_usdt"]) is None:
        errors.append("INVALID_NET_EV_USDT")

    if enforce:
        if accepted is not True:
            errors.append("DIRECTION_NOT_ACCEPTED")
        for flag in context.get("risk_flags") or []:
            errors.append("RISK_FLAG:{}".format(flag))
        if context.get("calibration_status") != "calibrated":
            errors.append("CALIBRATION_REQUIRED")
        probability = _finite_float(context.get("calibrated_probability"))
        if probability is None or not 0.0 <= probability <= 1.0:
            errors.append("CALIBRATED_PROBABILITY_REQUIRED")
        if "net_ev_usdt" in context:
            net_ev = _finite_float(context.get("net_ev_usdt"))
            if net_ev is None:
                errors.append("NET_EV_REQUIRED")
            elif net_ev <= 0:
                errors.append("NET_EV_NOT_POSITIVE")
    return errors
