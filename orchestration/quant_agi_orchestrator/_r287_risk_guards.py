"""r287: AGI 减仓仲裁与 give_back 噪声门槛辅助（新逻辑独立成模块，避免存量冻结文件膨胀）。"""
from typing import Any, Dict, List, Optional

from loguru import logger

from utils.helpers import safe_float, safe_int

from ._range_strategy import _enabled_strategy_names


def give_back_guard_thresholds(host: Any):
    """返回 (peak 金额门槛, 最小回吐金额, severe/critical 最小样本笔数)。"""
    peak_floor = safe_float(getattr(host, "_give_back_min_peak_pnl_usdt", 0.5), 0.5)
    min_gb = safe_float(getattr(host, "_give_back_min_give_back_pnl_usdt", 0.1), 0.1)
    esc_trades = safe_int(getattr(host, "_give_back_escalation_min_trades", 3), 3)
    return peak_floor, min_gb, esc_trades


def _reconcile_current_weights(orch: Any, decision: Optional[Dict[str, Any]],
                               enabled: List[str]) -> Dict[str, float]:
    """读取调仓前当前权重（优先决策计划，其次 DynamicAllocator）。"""
    current: Dict[str, float] = {}
    allocs = ((decision or {}).get("allocation_plan") or {}).get("strategy_allocations") or {}
    if isinstance(allocs, dict):
        for sname, info in allocs.items():
            if isinstance(info, dict):
                w = safe_float(info.get("target_weight"), -1.0)
                if w >= 0:
                    current[str(sname)] = w
    if not current:
        try:
            current = {str(k): safe_float(v, -1.0) for k, v in
                       (orch._current_weights(enabled) or {}).items() if safe_float(v, -1.0) >= 0}
        except Exception:
            current = {}
    return current


def _decrease_priority(action: Dict[str, Any]) -> int:
    """减仓风险优先级（越小越高）：risk_response 0 > give_back/止损 1 > 集中度/成本 2。"""
    reason = str(action.get("reason") or "")
    if reason.startswith("risk_response:"):
        return 0
    if any(k in reason for k in ("give_back", "stop_loss", "net_exposure", "tail_risk", "resonance")):
        return 1
    return 2


def renormalize_all_enabled_decreases(orch: Any, best_realloc: Dict[str, Dict[str, Any]],
                                       decision: Optional[Dict[str, Any]] = None,
                                       dropped: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """r279/r287: 全启用集体减仓归一；归一目标不得高于当前权重，否则按风险优先级豁免。"""
    renormalized: List[Dict[str, Any]] = []
    try:
        enabled = _enabled_strategy_names(orch)
        if not enabled:
            return renormalized
        current = _reconcile_current_weights(orch, decision, enabled)
        decreases = [a for a in best_realloc.values()
                     if a.get("action") == "decrease" and str(a.get("strategy") or "") in enabled]
        if len(decreases) >= 2 and len(decreases) == len(enabled):
            raw_targets = {str(a.get("strategy")): max(0.0, safe_float(a.get("target_allocation"), 0.0))
                           for a in decreases}
            group = list(raw_targets.keys())
            while len(group) >= 2:
                total = sum(raw_targets[s] for s in group)
                if not (0.0 < total < 1.0 - 1e-9):
                    break
                norm = {s: round(raw_targets[s] / total, 4) for s in group}
                exceed = [s for s in group if current.get(s) is not None and norm[s] > current[s] + 1e-6]
                if not exceed:
                    for sname in group:
                        action = best_realloc[sname]
                        action["target_allocation_raw"] = raw_targets[sname]
                        action["target_allocation"] = norm[sname]
                        action["reconciled_reason"] = "all_enabled_decrease_renormalized"
                        renormalized.append({"strategy": sname, "raw_target": raw_targets[sname],
                                             "target": norm[sname]})
                    break
                low = max(group, key=lambda s: (_decrease_priority(best_realloc[s]),
                                                 1 if s in exceed else 0))
                action = best_realloc.pop(low)
                if dropped is not None:
                    dropped.append({**action, "dropped_reason": "renormalization_priority_exempted",
                                    "normalized_target": norm.get(low),
                                    "current_weight": round(current.get(low, -1.0), 4)})
                renormalized.append({"strategy": low, "raw_target": raw_targets[low], "target": None,
                                     "exempted": True, "normalized_target": norm.get(low),
                                     "current_weight": round(current.get(low, -1.0), 4)})
                group.remove(low)
            if len(group) == 1:
                sname = group[0]
                action = best_realloc[sname]
                raw_t = raw_targets[sname]
                cur = current.get(sname)
                if cur is not None and raw_t > cur + 1e-6:
                    if dropped is not None:
                        dropped.append({**action, "dropped_reason": "decrease_target_above_current",
                                        "current_weight": round(cur, 4)})
                    best_realloc.pop(sname, None)
                else:
                    action["target_allocation_raw"] = raw_t
                    action["reconciled_reason"] = "all_enabled_decrease_priority_kept"
                    renormalized.append({"strategy": sname, "raw_target": raw_t, "target": raw_t})
            logger.info("[AGI-Act] all-enabled decrease reconciled: "
                        f"raw={raw_targets} result={renormalized}")
        for sname, action in list(best_realloc.items()):
            if action.get("action") != "decrease":
                continue
            cur = current.get(str(sname))
            if cur is None:
                continue
            target = safe_float(action.get("target_allocation"), cur)
            if target > cur + 1e-6:
                if dropped is not None:
                    dropped.append({**action, "dropped_reason": "decrease_target_above_current",
                                    "current_weight": round(cur, 4)})
                best_realloc.pop(sname, None)
    except Exception as exc:
        logger.debug(f"[AGI-Act] decrease renormalization skipped: {exc}")
    return renormalized
