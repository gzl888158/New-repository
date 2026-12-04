"""执行侧 AGI 契约适配器；校验函数由装配层注入，避免 execution 依赖 decision。"""
from typing import Any, Dict

from loguru import logger

from kernel.direction_unifier import DirectionUnifier


def agi_order_context(order: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "confidence": order.get("confidence", 0.0),
        "trace_id": order.get("trace_id", ""),
        "signal_id": order.get("signal_id", ""),
        "decision_context": order.get("decision_context"),
    }


def wire_agi_execution_guard(executor, validator) -> None:
    executor._agi_decision_context_validator = validator


def reject_invalid_agi_context(executor, signal: Dict[str, Any], is_close: bool) -> bool:
    config = (getattr(executor, "config", {}) or {}).get("agi_signal", {}) or {}
    strategy = signal.get("strategy_name", "")
    enforced = (not is_close and str(config.get("mode", "shadow")).lower() == "enforce"
                and strategy in set(config.get("enforce_strategies") or []))
    if not enforced:
        return False
    context = signal.get("decision_context")
    validator = getattr(executor, "_agi_decision_context_validator", None)
    if not callable(validator):
        errors = ["AGI_VALIDATOR_UNAVAILABLE"]
    elif not isinstance(context, dict):
        errors = ["MISSING_DECISION_CONTEXT"]
    else:
        errors = validator(context, enforce=True)
    if isinstance(context, dict):
        for field in ("trace_id", "signal_id", "symbol"):
            if str(context.get(field) or "") != str(signal.get(field) or ""):
                errors.append(f"EXECUTION_{field.upper()}_MISMATCH")
        if str(context.get("strategy") or "") != strategy:
            errors.append("EXECUTION_STRATEGY_MISMATCH")
        raw_direction = signal.get("direction", "")
        if raw_direction in ("long", "short", "buy", "sell"):
            if context.get("direction") != DirectionUnifier.normalize(raw_direction):
                errors.append("EXECUTION_DIRECTION_MISMATCH")
    if not errors:
        return False
    logger.warning(
        f"AGI enforce rejected {signal.get('symbol', '')} {strategy}: {sorted(set(errors))}")
    executor._record_open_rejection(
        strategy, "agi_decision_context", "decision_context_invalid")
    return True
