"""AGI 统筹能力深化（r263）。

把 AGI 从「单闭环决策」提升为「全策略 + 跨闭环 + 执行队列」统一统筹：
- build_orchestration_view(host, perception): 感知阶段汇总启用策略全集、贡献覆盖、
  持仓策略、震荡选择、顶层 AGI 联动状态与受限执行通道待确认队列（只读、fail-closed）。
- diagnose_coordination_gaps(host, perception, alerts): 诊断统筹缺口/联动信号
  （顶层资金侧重评估/暂停寻优标记、待确认动作积压、启用策略未纳入分配计划）。
- apply_coordination_to_decision(host, decision, perception, rationale): 决策阶段
  输出 coordination 统筹摘要（计划覆盖、未分配策略、联动/待确认状态）与决策理由。

约束：只读感知与既有状态，不改风控/分配权重/执行动作；所有输出 JSON-safe。
"""
from __future__ import annotations

from typing import Any, Dict, List

from utils.helpers import safe_float, safe_int

from ._serialization import _coerce_dict
from ._range_strategy import _enabled_strategy_names


def _normalize_linkage(raw: Any) -> Dict[str, Any]:
    data = _coerce_dict(raw)
    if not data:
        return {
            "available": False,
            "funding_rebalance_needed": False,
            "optimization_pause_advised": False,
            "optimization_advised": False,
            "health_grade": "N/A",
            "last_update": None,
        }
    return {
        "available": True,
        "funding_rebalance_needed": bool(data.get("funding_rebalance_needed", False)),
        "optimization_pause_advised": bool(data.get("optimization_pause_advised", False)),
        "optimization_advised": bool(data.get("optimization_advised", False)),
        "health_grade": str(data.get("health_grade") or "N/A"),
        "last_update": str(data["last_update"]) if data.get("last_update") else None,
    }


def _normalize_pending(raw: Any, stale_seconds: float) -> Dict[str, Any]:
    data = _coerce_dict(raw)
    if not data:
        return {
            "available": False,
            "count": 0,
            "by_type": {},
            "oldest_age_seconds": 0.0,
            "stale": False,
        }
    count = max(0, safe_int(data.get("count"), 0))
    by_type = {
        str(k): max(0, safe_int(v, 0))
        for k, v in _coerce_dict(data.get("by_type")).items()
    }
    oldest = max(0.0, safe_float(data.get("oldest_age_seconds"), 0.0))
    stale = bool(count > 0 and stale_seconds > 0 and oldest >= stale_seconds)
    return {
        "available": True,
        "count": count,
        "by_type": by_type,
        "oldest_age_seconds": round(oldest, 1),
        "stale": stale,
    }


def _provider_dict(host, attr: str) -> Dict[str, Any]:
    provider = getattr(host, attr, None)
    if not callable(provider):
        return {}
    try:
        raw = provider()
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def build_orchestration_view(host, perception: Dict[str, Any]) -> Dict[str, Any]:
    """构建感知阶段统筹视图（只读；任何 provider 异常降级为空）。"""
    perception = _coerce_dict(perception)
    contribution = _coerce_dict(perception.get("contribution"))
    contribution_names = sorted(
        str(k) for k in _coerce_dict(contribution.get("strategies")).keys()
        if str(k).strip()
    )
    enabled_set = _enabled_strategy_names(host)
    enabled_available = enabled_set is not None
    enabled_names = sorted(enabled_set) if enabled_set is not None else []
    enabled_without_contribution = (
        sorted(set(enabled_names) - set(contribution_names))
        if enabled_available else []
    )

    activity = _coerce_dict(perception.get("strategy_activity"))
    strategies_activity = _coerce_dict(activity.get("strategies"))
    open_position_strategies = sorted(
        str(name) for name, info in strategies_activity.items()
        if isinstance(info, dict) and bool(info.get("has_open_position"))
    )
    range_selection = _coerce_dict(activity.get("range_bound"))

    stale_seconds = safe_float(
        getattr(host, "_coordination_pending_stale_seconds", 3600.0), 3600.0)
    linkage = _normalize_linkage(
        _provider_dict(host, "_top_level_linkage_provider"))
    pending = _normalize_pending(
        _provider_dict(host, "_pending_actions_provider"), stale_seconds)

    return {
        "enabled_available": enabled_available,
        "enabled_strategies": enabled_names,
        "contribution_strategies": contribution_names,
        "enabled_without_contribution": enabled_without_contribution,
        "open_position_strategies": open_position_strategies,
        "range_bound_selected": range_selection.get("selected"),
        "top_level_linkage": linkage,
        "pending_actions": pending,
        "pending_stale_seconds": stale_seconds,
    }


def diagnose_coordination_gaps(host, perception: Dict[str, Any],
                               alerts: List[Dict[str, Any]]) -> None:
    """诊断统筹缺口/跨闭环联动信号（仅追加只读告警，不生成执行动作）。"""
    if not isinstance(alerts, list):
        return
    view = _coerce_dict(_coerce_dict(perception).get("orchestration_view"))
    if not view:
        return
    linkage = _coerce_dict(view.get("top_level_linkage"))
    if bool(getattr(host, "_coordination_linkage_alert_enabled", True)):
        if bool(linkage.get("funding_rebalance_needed")):
            alerts.append({
                "level": "info",
                "type": "top_level_funding_rebalance",
                "message": (
                    "顶层联动标记资金侧重评估生效：本周期按最新贡献与分配计划重新统筹"
                ),
            })
        if bool(linkage.get("optimization_pause_advised")):
            alerts.append({
                "level": "warning",
                "type": "top_level_optimization_pause",
                "message": (
                    "顶层联动建议暂停自动寻优：运维侧策略异常告警增加，"
                    "请复核参数调整建议（不影响风险收敛动作）"
                ),
            })

    pending = _coerce_dict(view.get("pending_actions"))
    count = max(0, safe_int(pending.get("count"), 0))
    oldest = max(0.0, safe_float(pending.get("oldest_age_seconds"), 0.0))
    stale_seconds = max(0.0, safe_float(
        view.get("pending_stale_seconds"),
        safe_float(getattr(host, "_coordination_pending_stale_seconds", 3600.0), 3600.0),
    ))
    if count > 0 and stale_seconds > 0 and oldest >= stale_seconds:
        alerts.append({
            "level": "warning",
            "type": "pending_actions_stale",
            "pending_count": count,
            "oldest_age_seconds": round(oldest, 1),
            "message": (
                f"受限执行通道待确认动作 {count} 条，最久已等待 "
                f"{oldest / 3600.0:.1f} 小时（≥{stale_seconds / 3600.0:.1f}h），"
                "建议人工确认或清理"
            ),
        })

    gap = view.get("enabled_without_contribution")
    gap_list = [str(n) for n in gap if str(n).strip()] if isinstance(gap, list) else []
    if gap_list and bool(getattr(host, "_coordination_coverage_alert_enabled", True)):
        alerts.append({
            "level": "info",
            "type": "enabled_strategy_unallocated",
            "strategies": gap_list,
            "message": (
                f"启用策略 {gap_list} 无 24h 贡献记录，未纳入资金分配计划"
                "（观测/冷启动态，不自动增配）"
            ),
        })


def apply_coordination_to_decision(host, decision: Dict[str, Any],
                                   perception: Dict[str, Any],
                                   rationale: List[str]) -> None:
    """决策阶段输出 coordination 统筹摘要与决策理由（只读，不改分配权重）。"""
    if not isinstance(decision, dict):
        return
    view = _coerce_dict(_coerce_dict(perception).get("orchestration_view"))
    enabled = view.get("enabled_strategies")
    enabled_list = sorted(
        {str(n) for n in enabled if str(n).strip()}
    ) if isinstance(enabled, list) else []
    plan = _coerce_dict(decision.get("allocation_plan"))
    allocs = _coerce_dict(plan.get("strategy_allocations"))
    planned = sorted(str(k) for k in allocs.keys() if str(k).strip())
    unallocated = sorted(set(enabled_list) - set(planned)) if enabled_list else []
    coverage = (
        round(len(set(enabled_list) & set(planned)) / len(enabled_list), 4)
        if enabled_list else 0.0
    )

    linkage = _normalize_linkage(view.get("top_level_linkage"))
    pending = _normalize_pending(
        view.get("pending_actions"),
        safe_float(getattr(host, "_coordination_pending_stale_seconds", 3600.0), 3600.0),
    )
    open_positions = view.get("open_position_strategies")
    advisories: List[str] = []
    if linkage.get("funding_rebalance_needed"):
        advisories.append("top_level_funding_rebalance")
    if linkage.get("optimization_pause_advised"):
        advisories.append("top_level_optimization_pause")
    if pending.get("stale"):
        advisories.append("pending_actions_stale")

    decision["coordination"] = {
        "enabled_available": bool(view.get("enabled_available", False)),
        "enabled_strategies": enabled_list,
        "planned_strategies": planned,
        "unallocated_strategies": unallocated,
        "allocation_coverage": coverage,
        "open_position_strategies": (
            [str(n) for n in open_positions] if isinstance(open_positions, list) else []
        ),
        "range_bound_selected": view.get("range_bound_selected"),
        "top_level_linkage": linkage,
        "pending_actions": pending,
        "advisories": advisories,
    }

    if not isinstance(rationale, list):
        return
    if unallocated:
        rationale.append(
            f"统筹：{len(unallocated)} 个启用策略未纳入本轮分配计划 "
            f"{unallocated[:5]}（无 24h 贡献或观测/冷启动态，不自动增配）"
        )
    if linkage.get("funding_rebalance_needed"):
        rationale.append(
            "统筹：顶层联动标记资金侧重评估生效，本周期已按最新贡献重新计算分配"
        )
    if linkage.get("optimization_pause_advised"):
        rationale.append(
            "统筹：顶层联动建议暂停自动寻优（仅提示，不影响风险收敛动作）"
        )
    if pending.get("stale"):
        rationale.append(
            f"统筹：受限执行通道存在 {pending['count']} 条待确认动作"
            f"（最久 {pending['oldest_age_seconds'] / 3600.0:.1f}h），待人工确认"
        )
