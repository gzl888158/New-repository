"""SignalProcessor 的 AGI 上下文窄适配器，保持超长主函数不继续膨胀。"""
from typing import Any, Dict

from loguru import logger


def build_agi_context(processor, signal: Dict[str, Any], strategy: str) -> bool:
    service = getattr(processor, "_decision_context_service", None)
    if service is None:
        return True
    try:
        service.build(signal)
        return True
    except Exception as exc:
        logger.warning(f"AGI decision context build failed: {exc}")
        if not service.enforce_for(strategy):
            return True
        processor._push_dead_letter(signal, "decision_context_build_failed")
        return False


def finalize_agi_context(processor, signal: Dict[str, Any]) -> bool:
    service = getattr(processor, "_decision_context_service", None)
    if service is None:
        return True
    try:
        service.finalize(signal)
    except Exception as exc:
        logger.warning(f"AGI decision context bridge failed: {exc}")
        if service.enforce_for(str(signal.get("strategy_name") or "")):
            processor._push_dead_letter(signal, "decision_context_finalize_failed")
            return False
    error = signal.get("decision_context_error")
    if not error:
        return True
    processor._push_dead_letter(signal, str(error))
    return False
