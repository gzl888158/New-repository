"""r279 低成交期代理反馈（proxy feedback）。

当健康度不可测（total_trades < min_health_sample 或 health_grade=N/A）时，
用不依赖健康度的可观测代理指标驱动反思/效果闭环：
- execution_success：可执行动作的真实执行成功率（排除通知类；deployed + 0.5*queued）
- alert_resolution：上一周期告警在本周期的消除比例
- utilization_gap：利用率 gap 相对上周期收敛程度（gap <= min_gap 记满分）
- weight_tracking：上一周期分配计划权重 vs 当前实时部署权重的一致度
- projection_accuracy：推算中位偏差接近 1 的程度（样本充足且非低置信时）

聚合分数 score ∈ [0,1]；无可用分量时 available=False、score=None（保持中性，不编造）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Set

from utils.helpers import safe_float, safe_int

from ._serialization import _coerce_dict

_NOTIFICATION_ACTION_TYPES = frozenset({"alert_action", "allocation_recommendation"})

_COMPONENT_WEIGHTS = {
    "execution_success": 0.3,
    "alert_resolution": 0.2,
    "utilization_gap": 0.2,
    "weight_tracking": 0.2,
    "projection_accuracy": 0.1,
}


def _execution_success_component(last_execution_result: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(last_execution_result, dict):
        return None
    action_results = last_execution_result.get("action_results")
    if not isinstance(action_results, list) or not action_results:
        return None
    counts = {"deployed": 0, "notified": 0, "rejected": 0, "queued": 0}
    for item in action_results:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "") in _NOTIFICATION_ACTION_TYPES:
            continue
        status = str(item.get("status") or "unknown")
        if status in counts:
            counts[status] += 1
    total = counts["deployed"] + counts["notified"] + counts["rejected"] + counts["queued"]
    if total <= 0:
        return None
    return max(0.0, min(1.0, (counts["deployed"] + 0.5 * counts["queued"]) / total))


def _alert_resolution_component(prev_alert_types: Optional[Any],
                                cur_alert_types: Optional[Any]) -> Optional[float]:
    if not prev_alert_types:
        return None
    prev_set = {str(t) for t in prev_alert_types if str(t).strip()}
    if not prev_set:
        return None
    cur_set = {str(t) for t in (cur_alert_types or []) if str(t).strip()}
    return max(0.0, min(1.0, len(prev_set - cur_set) / len(prev_set)))


def _utilization_gap_component(perception: Dict[str, Any], prev_gap: Optional[float],
                               min_gap: float) -> Optional[float]:
    util = _coerce_dict(perception.get("capital_utilization"))
    if not util or util.get("available") is False:
        return None
    current = safe_float(
        util.get("current_utilization", util.get("utilization_rate")), 0.0)
    target = safe_float(
        util.get("dynamic_target", util.get("target_utilization")), 0.0)
    cap_raw = util.get("capacity_target")
    if cap_raw is not None:
        cap = safe_float(cap_raw, 0.0)
        if cap > 0:
            target = min(target, cap)
    if target > 0:
        # r281: 达成率口径；util=0% 时不因 target<min_gap 被误判满分
        return max(0.0, min(1.0, current / target))
    gap_raw = util.get("utilization_gap")
    if gap_raw is None:
        gap_raw = current - target
    gap = abs(safe_float(gap_raw, 0.0))
    if gap <= max(0.0, min_gap):
        return 1.0
    if prev_gap is None or safe_float(prev_gap, 0.0) <= 1e-9:
        return None
    improvement = (safe_float(prev_gap, 0.0) - gap) / safe_float(prev_gap, 0.0)
    return max(0.0, min(1.0, 0.5 + 0.5 * improvement))


def _plan_weights(report: Dict[str, Any]) -> Dict[str, float]:
    decision = _coerce_dict(_coerce_dict(report).get("decision"))
    plan = _coerce_dict(decision.get("allocation_plan"))
    allocs = _coerce_dict(plan.get("strategy_allocations"))
    weights: Dict[str, float] = {}
    for name, info in allocs.items():
        if isinstance(info, dict):
            weights[str(name)] = max(0.0, safe_float(info.get("target_weight"), 0.0))
        elif isinstance(info, (int, float)):
            weights[str(name)] = max(0.0, safe_float(info, 0.0))
    return weights


def _weight_tracking_component(perception: Dict[str, Any],
                               report: Dict[str, Any]) -> Optional[float]:
    live = _coerce_dict(perception.get("allocation_weights"))
    if not live or live.get("available") is False:
        return None
    live_w = _coerce_dict(live.get("weights"))
    actual = {
        str(k): max(0.0, safe_float(v, 0.0))
        for k, v in live_w.items() if safe_float(v, 0.0) > 0
    }
    plan_w = _plan_weights(report)
    if not actual or not plan_w:
        return None
    keys = set(plan_w) | set(actual)
    error = 0.5 * sum(abs(plan_w.get(k, 0.0) - actual.get(k, 0.0)) for k in keys)
    return max(0.0, min(1.0, 1.0 - error))


def _projection_component(prev_accuracy: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(prev_accuracy, dict):
        return None
    samples = safe_int(prev_accuracy.get("sample_count"), 0)
    if samples <= 0 or bool(prev_accuracy.get("low_confidence", False)):
        return None
    bias = safe_float(prev_accuracy.get("median_bias_ratio"), 1.0)
    if abs(bias) < 1e-6:
        # 低成交期实际盈亏未变动（bias=0）属退化样本，不当作预测完全失准
        return None
    return max(0.0, min(1.0, 1.0 - min(1.0, abs(bias - 1.0))))


def build_proxy_feedback(
    perception: Dict[str, Any],
    report: Dict[str, Any],
    *,
    last_execution_result: Optional[Dict[str, Any]] = None,
    prev_alert_types: Optional[Set[str]] = None,
    cur_alert_types: Optional[Set[str]] = None,
    prev_util_gap: Optional[float] = None,
    prev_projection_accuracy: Optional[Dict[str, Any]] = None,
    min_utilization_gap: float = 0.05,
) -> Dict[str, Any]:
    """构建低成交期代理反馈快照（JSON-safe，无可用分量时 available=False）。"""
    components: Dict[str, Optional[float]] = {
        "execution_success": _execution_success_component(last_execution_result),
        "alert_resolution": _alert_resolution_component(prev_alert_types, cur_alert_types),
        "utilization_gap": _utilization_gap_component(
            perception, prev_util_gap, min_utilization_gap),
        "weight_tracking": _weight_tracking_component(perception, report),
        "projection_accuracy": _projection_component(prev_projection_accuracy),
    }
    available = {
        key: round(float(val), 4)
        for key, val in components.items() if val is not None
    }
    total_w = sum(_COMPONENT_WEIGHTS[key] for key in available)
    score = None
    if total_w > 0:
        score = round(
            sum(available[key] * _COMPONENT_WEIGHTS[key] for key in available) / total_w, 4)
    return {
        "available": score is not None,
        "score": score,
        "components": available,
        "sample_count": len(available),
    }
