"""r288 (P0-4): 豁免/丢弃 decrease 时清除陈旧 AGI 目标权重，避免棘轮继续反向拉权重。"""
from typing import Any, Dict, List

from loguru import logger


def clear_agi_target(ac: Any, strategy: str, reason: str = "") -> bool:
    """清除指定策略的陈旧 AGI 目标权重并持久化。"""
    if ac is None or not strategy:
        return False
    targets = getattr(ac, "_agi_allocation_targets", None)
    if not isinstance(targets, dict):
        return False
    removed = targets.pop(str(strategy), None)
    if removed is None:
        return False
    persist = getattr(ac, "_persist_dynamic_allocations", None)
    if callable(persist):
        persist()
    logger.info(f"[AGI-Act] cleared stale AGI target for {strategy}: "
                f"target={removed.get('target')} reason={reason}")
    return True


def clear_stale_agi_targets(orch: Any, dropped: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """被显式豁免/丢弃 decrease 的策略不再保留陈旧 AGI 目标。"""
    clearer = getattr(orch, "_allocation_target_clearer", None)
    if not callable(clearer):
        return []
    reasons = {
        "renormalization_priority_exempted",
        "decrease_target_above_current",
        "risk_response_priority_concentration",
        "risk_response_priority_decrease",
    }
    cleared: List[Dict[str, Any]] = []
    seen = set()
    for item in dropped or []:
        if item.get("action") != "decrease" or item.get("dropped_reason") not in reasons:
            continue
        strategy = str(item.get("strategy") or "")
        if not strategy or strategy in seen:
            continue
        seen.add(strategy)
        try:
            if clearer(strategy, str(item.get("dropped_reason"))):
                cleared.append({"strategy": strategy, "reason": item.get("dropped_reason")})
        except Exception as exc:
            logger.debug(f"[AGI-Act] clear stale AGI target failed for {strategy}: {exc}")
    return cleared
