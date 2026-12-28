"""r292 P1-6 动作起效率闭环：执行结果回写 efficacy + 多周期起效率汇总。

此前 efficacy 在动作生成后即登记基线，但执行层 rejected/skipped 的动作从未真正
起效，仍被当作效果样本参与 improvement_rate，导致「派发成功 ≠ 动作起效」且无法
回答「动作起效率」。这里补齐：
- annotate_pending_execution：按 decision_id + 动作类型顺序把执行状态回写 pending；
- is_not_started_item：被拒/跳过动作在评估时记 not_started，不计入效果分母；
- summarize_cycle_closure / summarize_action_start：给出起效率与告警口径。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

_NOTIFICATION_ACTION_TYPES = frozenset({"alert_action", "allocation_recommendation"})
_NOT_STARTED_STATUSES = frozenset({"rejected", "skipped", "not_deployed", "not_started"})
_EXEC_STATUSES = ("deployed", "queued", "rejected", "skipped")


def annotate_pending_execution(pending: Iterable[Dict[str, Any]], decision_id: Any,
                               action_results: Any) -> int:
    """把同一 decision_id 的执行结果按动作类型顺序回写到 pending efficacy 项。"""
    if not pending or not isinstance(action_results, list):
        return 0
    queues: Dict[str, List[str]] = {}
    for item in action_results:
        if not isinstance(item, dict):
            continue
        atype = str(item.get("type") or "unknown")
        queues.setdefault(atype, []).append(str(item.get("status") or "unknown"))
    matched = 0
    target = str(decision_id or "")
    for item in pending:
        if not isinstance(item, dict) or str(item.get("decision_id") or "") != target:
            continue
        if item.get("execution_status"):
            continue
        atype = str(item.get("action_type") or "unknown")
        queue = queues.get(atype) or []
        if not queue:
            continue
        item["execution_status"] = queue.pop(0)
        matched += 1
    return matched


def is_not_started_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if str(item.get("verdict") or "") == "not_started":
        return True
    return str(item.get("execution_status") or "") in _NOT_STARTED_STATUSES


def not_started_record(item: Dict[str, Any], cycle: int) -> Dict[str, Any]:
    """未起效动作的评估记录：保留 execution_status，标 not_started 不计入效果分母。"""
    return {
        **item,
        "current": None,
        "observed_delta": None,
        "verdict": "not_started",
        "measurable": False,
        "evaluated_cycle": int(cycle),
    }


def summarize_cycle_closure(actions: Any, execution_result: Any) -> Dict[str, Any]:
    """单周期闭环：生成动作 vs 执行结果（排除纯通知动作）。"""
    generated = len(actions) if isinstance(actions, list) else 0
    counts = {k: 0 for k in _EXEC_STATUSES}
    notified = 0
    reasons: Dict[str, int] = {}
    results = execution_result.get("action_results") if isinstance(execution_result, dict) else None
    if isinstance(results, list):
        for item in results:
            if not isinstance(item, dict):
                continue
            atype = str(item.get("type") or "")
            status = str(item.get("status") or "unknown")
            if atype in _NOTIFICATION_ACTION_TYPES:
                notified += 1
                continue
            if status in counts:
                counts[status] += 1
            if status in ("rejected", "skipped"):
                reason = str(item.get("reason") or status)[:120] or status
                reasons[reason] = reasons.get(reason, 0) + 1
    executable = sum(counts.values())
    start_rate: Optional[float] = round(counts["deployed"] / executable, 4) if executable else None
    return {
        "generated": generated,
        "executable": executable,
        **counts,
        "notified": notified,
        "start_rate": start_rate,
        "reject_reasons": reasons,
    }


def summarize_action_start(items: Any, window: int = 200,
                           min_samples: int = 3, threshold: float = 0.5) -> Dict[str, Any]:
    """多周期动作起效率：deployed/(deployed+queued+rejected+skipped)。"""
    seq = [x for x in (items or []) if isinstance(x, dict)]
    if window and len(seq) > window:
        seq = seq[-window:]
    counts = {k: 0 for k in _EXEC_STATUSES}
    by_type: Dict[str, Dict[str, int]] = {}
    for item in seq:
        status = str(item.get("execution_status") or "")
        if item.get("verdict") == "not_started" and status not in counts:
            status = "rejected"
        if status not in counts:
            continue
        counts[status] += 1
        atype = str(item.get("action_type") or "unknown")
        bucket = by_type.setdefault(atype, {k: 0 for k in _EXEC_STATUSES})
        bucket[status] += 1
    executable = sum(counts.values())
    start_rate: Optional[float] = round(counts["deployed"] / executable, 4) if executable else None
    for bucket in by_type.values():
        total = sum(bucket.values())
        bucket["start_rate"] = round(bucket["deployed"] / total, 4) if total else None
    alert = bool(executable >= max(1, int(min_samples))
                 and start_rate is not None and start_rate < float(threshold))
    out: Dict[str, Any] = {
        "samples": executable,
        **counts,
        "start_rate": start_rate,
        "by_action_type": by_type,
        "alert": alert,
    }
    if alert:
        out["alert_level"] = "critical" if counts["deployed"] == 0 else "warning"
        out["message"] = (
            f"动作执行起效率偏低 {start_rate:.0%}（{counts['deployed']}/{executable} 生效，"
            f"阈值 {float(threshold):.0%}）"
        )
    return out


def closure_alerts(efficacy: Any) -> List[Dict[str, Any]]:
    """把 efficacy.execution_closure 的告警转成诊断 alert。"""
    if not isinstance(efficacy, dict):
        return []
    closure = efficacy.get("execution_closure")
    if not isinstance(closure, dict) or not closure.get("alert"):
        return []
    return [{
        "level": str(closure.get("alert_level") or "warning"),
        "type": "action_start_inefficiency",
        "samples": int(closure.get("samples") or 0),
        "start_rate": closure.get("start_rate"),
        "deployed": int(closure.get("deployed") or 0),
        "rejected": int(closure.get("rejected") or 0),
        "skipped": int(closure.get("skipped") or 0),
        "message": str(closure.get("message") or "动作执行起效率偏低"),
    }]
