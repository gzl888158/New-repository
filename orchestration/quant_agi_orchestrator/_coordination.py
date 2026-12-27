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

import time
from typing import Any, Dict, List, Optional

from utils.helpers import safe_float, safe_int

from ._serialization import _coerce_dict
from ._range_strategy import _enabled_strategy_names

# r279: 统筹 advisory 的显式动作映射/豁免规则与通知冷却，避免每周期重复通知。
ADVISORY_RULES: Dict[str, Dict[str, Any]] = {
    "top_level_funding_rebalance": {
        "actionable": False,
        "dispatch": "observe_only",
        "waiver_reason": "no_top_level_rebalance_executor",
        "cooldown_seconds": 3600.0,
    },
    "top_level_optimization_pause": {
        "actionable": False,
        "dispatch": "alert_throttled",
        "waiver_reason": "ops_review_required",
        "cooldown_seconds": 3600.0,
    },
    "pending_actions_stale": {
        "actionable": True,
        "dispatch": "alert",
        "action_type": "pending_cleanup",
        "handler": "restricted_channel.expire_stale_pending",
        "cooldown_seconds": 300.0,
    },
    "enabled_strategy_unallocated": {
        "actionable": False,
        "dispatch": "alert_throttled",
        "waiver_reason": "cold_start_observation_in_plan",
        "cooldown_seconds": 3600.0,
    },
    "plan_actual_weight_gap": {
        "actionable": False,
        "dispatch": "observe_only",
        "waiver_reason": "reconciled_in_plan",
        "cooldown_seconds": 3600.0,
    },
    "top_level_optimization_advised": {
        "actionable": False,
        "dispatch": "observe_only",
        "waiver_reason": "idle_deploy_observed_no_auto_action",
        "cooldown_seconds": 3600.0,
    },
}


def advisory_rule(name: str) -> Dict[str, Any]:
    """返回 advisory 的规则副本（未知项按观测态显式豁免）。"""
    rule = ADVISORY_RULES.get(str(name))
    if rule is None:
        rule = {
            "actionable": False,
            "dispatch": "observe_only",
            "waiver_reason": "unknown_advisory",
            "cooldown_seconds": 3600.0,
        }
    return dict(rule)


def _advisory_cooldown_ready(host, name: str) -> bool:
    """按规则冷却时间节流 advisory 告警；首次必发，冷却期内静默。"""
    rule = ADVISORY_RULES.get(str(name)) or {}
    cooldown = max(0.0, safe_float(rule.get("cooldown_seconds"), 0.0))
    if cooldown <= 0:
        return True
    state = getattr(host, "_advisory_last_emitted", None)
    if not isinstance(state, dict):
        state = {}
        try:
            setattr(host, "_advisory_last_emitted", state)
        except Exception:
            return True
    now = time.time()
    last = safe_float(state.get(name), 0.0)
    if last > 0 and now - last < cooldown:
        return False
    state[name] = now
    return True


def reconcile_plan_with_live_weights(
    plan: Dict[str, Any],
    enabled_names: List[str],
    perception: Dict[str, Any],
    rationale: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """r279: 统一分配计划与实际部署权重口径。

    - 启用策略无 24h 贡献（冷启动/观测态）时纳入计划：
      有实时部署权重 → 以实际权重作为观测权重，并按剩余份额等比缩放已覆盖策略权重；
      无实时权重 → 以 0 权重观测纳入，不改动既有权重。
    - 标注 cold_start/source 字段，并输出计划权重与实际权重差异（max_gap）。
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("strategy_allocations"), dict):
        return {}
    allocs = plan["strategy_allocations"]
    enabled = [str(n) for n in (enabled_names or []) if str(n).strip()]
    live = _coerce_dict(_coerce_dict(perception).get("allocation_weights"))
    live_raw = _coerce_dict(live.get("weights")) if live.get("available") is not False else {}
    live_weights = {
        str(k): max(0.0, safe_float(v, 0.0)) for k, v in live_raw.items()
    }
    missing = [n for n in enabled if n not in allocs]
    cold_start: List[str] = []
    if missing:
        cold_with_live = [n for n in missing if live_weights.get(n, 0.0) > 0]
        cold_zero = [n for n in missing if live_weights.get(n, 0.0) <= 0]
        planned_names = [n for n in allocs.keys() if isinstance(allocs.get(n), dict)]
        planned_total = sum(
            max(0.0, safe_float((allocs[n] or {}).get("target_weight"), 0.0))
            for n in planned_names
        )
        cold_live_total = sum(min(1.0, live_weights.get(n, 0.0)) for n in cold_with_live)
        remain = max(0.0, 1.0 - cold_live_total)
        scale = (remain / planned_total) if planned_total > 1e-9 else 0.0
        for n in cold_with_live:
            w = min(1.0, live_weights.get(n, 0.0))
            allocs[n] = {
                "target_weight": round(w, 6),
                "cold_start": True,
                "source": "live_observation",
                "note": "无 24h 贡献记录，按实时部署权重观测纳入计划",
            }
            cold_start.append(n)
        if cold_with_live and planned_names:
            for n in planned_names:
                info = allocs.get(n)
                if isinstance(info, dict):
                    old_w = max(0.0, safe_float(info.get("target_weight"), 0.0))
                    info["target_weight"] = round(old_w * scale, 6)
        for n in cold_zero:
            allocs[n] = {
                "target_weight": 0.0,
                "cold_start": True,
                "source": "cold_start_observation",
                "note": "无 24h 贡献记录且无实时权重，按 0 权重观测纳入计划",
            }
            cold_start.append(n)
        if cold_start and isinstance(rationale, list):
            rationale.append(
                f"统筹：冷启动策略 {cold_start} 按观测权重纳入分配计划（不自动增配）")
    actual = {k: v for k, v in live_weights.items() if v > 0}
    plan_weights: Dict[str, float] = {}
    for n, info in allocs.items():
        if isinstance(info, dict):
            plan_weights[str(n)] = max(0.0, safe_float(info.get("target_weight"), 0.0))
    max_gap = 0.0
    if plan_weights and actual:
        keys = set(plan_weights) | set(actual)
        max_gap = max(abs(plan_weights.get(k, 0.0) - actual.get(k, 0.0)) for k in keys)
    if cold_start:
        plan["plan_actual_reconciled"] = True
        plan["cold_start_strategies"] = cold_start
    plan["plan_actual_max_gap"] = round(max_gap, 6)
    plan["plan_actual_weights"] = {
        "plan": {k: round(v, 6) for k, v in plan_weights.items()},
        "actual": {k: round(v, 6) for k, v in actual.items()},
    }
    return {
        "cold_start": cold_start,
        "max_gap": round(max_gap, 6),
        "actual_available": bool(actual),
    }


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
        if bool(linkage.get("funding_rebalance_needed")) and _advisory_cooldown_ready(
                host, "top_level_funding_rebalance"):
            alerts.append({
                "level": "info",
                "type": "top_level_funding_rebalance",
                "actionable": False,
                "advisory_status": "waived",
                "waiver_reason": "no_top_level_rebalance_executor",
                "dispatch": "observe_only",
                "message": (
                    "顶层联动标记资金侧重评估生效：本周期按最新贡献与分配计划重新统筹"
                    "（仅观测：无顶层再平衡执行器，已显式豁免动作）"
                ),
            })
        if bool(linkage.get("optimization_pause_advised")) and _advisory_cooldown_ready(
                host, "top_level_optimization_pause"):
            alerts.append({
                "level": "warning",
                "type": "top_level_optimization_pause",
                "actionable": False,
                "advisory_status": "waived",
                "waiver_reason": "ops_review_required",
                "dispatch": "alert_throttled",
                "message": (
                    "顶层联动建议暂停自动寻优：运维侧策略异常告警增加，"
                    "请复核参数调整建议（不影响风险收敛动作；已显式豁免动作，冷却 3600s）"
                ),
            })

    pending = _coerce_dict(view.get("pending_actions"))
    count = max(0, safe_int(pending.get("count"), 0))
    oldest = max(0.0, safe_float(pending.get("oldest_age_seconds"), 0.0))
    stale_seconds = max(0.0, safe_float(
        view.get("pending_stale_seconds"),
        safe_float(getattr(host, "_coordination_pending_stale_seconds", 3600.0), 3600.0),
    ))
    if count > 0 and stale_seconds > 0 and oldest >= stale_seconds and _advisory_cooldown_ready(
            host, "pending_actions_stale"):
        alerts.append({
            "level": "warning",
            "type": "pending_actions_stale",
            "pending_count": count,
            "oldest_age_seconds": round(oldest, 1),
            "actionable": True,
            "action_type": "pending_cleanup",
            "handler": "restricted_channel.expire_stale_pending",
            "message": (
                f"受限执行通道待确认动作 {count} 条，最久已等待 "
                f"{oldest / 3600.0:.1f} 小时（≥{stale_seconds / 3600.0:.1f}h），"
                "建议人工确认或清理（已映射 expire_stale_pending 自动清理）"
            ),
        })

    gap = view.get("enabled_without_contribution")
    gap_list = [str(n) for n in gap if str(n).strip()] if isinstance(gap, list) else []
    if gap_list and bool(getattr(host, "_coordination_coverage_alert_enabled", True)) and \
            _advisory_cooldown_ready(host, "enabled_strategy_unallocated"):
        live = _coerce_dict(_coerce_dict(perception).get("allocation_weights"))
        live_w = _coerce_dict(live.get("weights")) if live.get("available") is not False else {}
        observed = {
            n: round(safe_float(live_w.get(n), 0.0), 6)
            for n in gap_list if safe_float(live_w.get(n), 0.0) > 0
        }
        alert = {
            "level": "info",
            "type": "enabled_strategy_unallocated",
            "strategies": gap_list,
            "actionable": False,
            "waiver_reason": "cold_start_observation_in_plan",
        }
        if observed:
            alert["observed_weights"] = observed
            alert["message"] = (
                f"启用策略 {gap_list} 无 24h 贡献记录，冷启动观测态；"
                f"已按实时权重 {observed} 纳入分配计划（不自动增配）"
            )
        else:
            alert["message"] = (
                f"启用策略 {gap_list} 无 24h 贡献记录，未纳入资金分配计划"
                "（观测/冷启动态，不自动增配）"
            )
        alerts.append(alert)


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
    plan_actual_raw = _coerce_dict(plan.get("plan_actual_weights"))
    plan_actual = {
        "reconciled": bool(plan.get("plan_actual_reconciled", False)),
        "cold_start_strategies": [
            str(n) for n in (plan.get("cold_start_strategies") or [])
        ],
        "max_gap": round(safe_float(plan.get("plan_actual_max_gap"), 0.0), 6),
        "plan_weights": _coerce_dict(plan_actual_raw.get("plan")),
        "actual_weights": _coerce_dict(plan_actual_raw.get("actual")),
    }
    gap_threshold = safe_float(
        getattr(host, "_coordination_weight_gap_advisory_threshold", 0.15), 0.15)
    advisories: List[str] = []
    if linkage.get("funding_rebalance_needed"):
        advisories.append("top_level_funding_rebalance")
    if linkage.get("optimization_pause_advised"):
        advisories.append("top_level_optimization_pause")
    if pending.get("stale"):
        advisories.append("pending_actions_stale")
    if plan_actual["max_gap"] > gap_threshold:
        advisories.append("plan_actual_weight_gap")
    advisory_plan = {
        name: {
            "status": "open" if rule.get("actionable") else "waived",
            **rule,
        }
        for name, rule in ((n, advisory_rule(n)) for n in advisories)
    }
    # r283: optimization_advised 纳入 advisory_plan 显式豁免（不重复进 advisories 列表）
    if linkage.get("optimization_advised"):
        advisory_plan["top_level_optimization_advised"] = {
            "status": "waived",
            **advisory_rule("top_level_optimization_advised"),
        }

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
        "advisory_plan": advisory_plan,
        "plan_actual_weights": plan_actual,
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
            "（仅观测：无顶层再平衡执行器，已显式豁免动作）"
        )
    if linkage.get("optimization_pause_advised"):
        rationale.append(
            "统筹：顶层联动建议暂停自动寻优（仅提示，不影响风险收敛动作；"
            "已显式豁免动作，冷却 3600s）"
        )
    if pending.get("stale"):
        rationale.append(
            f"统筹：受限执行通道存在 {pending['count']} 条待确认动作"
            f"（最久 {pending['oldest_age_seconds'] / 3600.0:.1f}h），待人工确认"
            "（已映射 expire_stale_pending 自动清理）"
        )
