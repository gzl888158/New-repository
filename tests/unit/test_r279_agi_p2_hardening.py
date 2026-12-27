"""r279 AGI 剩余 P2 深化：plan/实际权重双口径、低成交期代理反馈、advisory 闭环。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
from orchestration.quant_agi_orchestrator._coordination import (
    ADVISORY_RULES,
    advisory_rule,
    apply_coordination_to_decision,
    diagnose_coordination_gaps,
    reconcile_plan_with_live_weights,
)
from orchestration.quant_agi_orchestrator._proxy_feedback import build_proxy_feedback


# ── 1. plan vs 实际部署权重双口径 ────────────────────────────────

def test_reconcile_plan_includes_cold_start_with_live_weights():
    plan = {"strategy_allocations": {"grid": {"target_weight": 1.0}}}
    perception = {
        "allocation_weights": {
            "available": True,
            "weights": {"grid": 0.49, "ema_trend": 0.51},
        }
    }
    rationale = []
    result = reconcile_plan_with_live_weights(
        plan, ["grid", "ema_trend"], perception, rationale)
    assert result["cold_start"] == ["ema_trend"]
    assert result["actual_available"] is True
    allocs = plan["strategy_allocations"]
    assert allocs["ema_trend"]["cold_start"] is True
    assert allocs["ema_trend"]["source"] == "live_observation"
    assert allocs["ema_trend"]["target_weight"] == pytest.approx(0.51)
    assert allocs["grid"]["target_weight"] == pytest.approx(0.49)
    assert plan["plan_actual_reconciled"] is True
    assert plan["cold_start_strategies"] == ["ema_trend"]
    assert plan["plan_actual_max_gap"] == pytest.approx(0.0, abs=1e-6)
    assert any("冷启动策略" in line for line in rationale)


def test_reconcile_plan_without_live_weights_adds_zero_observation():
    plan = {"strategy_allocations": {"grid": {"target_weight": 1.0}}}
    result = reconcile_plan_with_live_weights(plan, ["grid", "ema_trend"], {}, None)
    allocs = plan["strategy_allocations"]
    assert result["cold_start"] == ["ema_trend"]
    assert allocs["ema_trend"]["target_weight"] == 0.0
    assert allocs["ema_trend"]["source"] == "cold_start_observation"
    assert allocs["grid"]["target_weight"] == pytest.approx(1.0)


def _view(**overrides):
    base = {
        "enabled_available": True,
        "enabled_strategies": ["grid", "ema_trend"],
        "contribution_strategies": ["grid"],
        "enabled_without_contribution": [],
        "open_position_strategies": [],
        "range_bound_selected": None,
        "top_level_linkage": {
            "available": True,
            "funding_rebalance_needed": False,
            "optimization_pause_advised": False,
            "optimization_advised": False,
            "health_grade": "N/A",
            "last_update": None,
        },
        "pending_actions": {
            "available": True, "count": 0, "by_type": {},
            "oldest_age_seconds": 0.0, "stale": False,
        },
        "pending_stale_seconds": 3600.0,
    }
    base.update(overrides)
    return base


def test_apply_coordination_exposes_plan_actual_and_advisory_plan():
    host = SimpleNamespace(_coordination_pending_stale_seconds=3600.0)
    plan = {"strategy_allocations": {"grid": {"target_weight": 1.0}}}
    perception = {
        "allocation_weights": {
            "available": True, "weights": {"grid": 0.49, "ema_trend": 0.51},
        }
    }
    reconcile_plan_with_live_weights(plan, ["grid", "ema_trend"], perception, [])
    decision = {"allocation_plan": plan}
    apply_coordination_to_decision(
        host, decision, {"orchestration_view": _view()}, [])
    coord = decision["coordination"]
    assert coord["unallocated_strategies"] == []
    assert coord["allocation_coverage"] == pytest.approx(1.0)
    assert coord["plan_actual_weights"]["reconciled"] is True
    assert coord["plan_actual_weights"]["cold_start_strategies"] == ["ema_trend"]
    assert coord["plan_actual_weights"]["max_gap"] == pytest.approx(0.0, abs=1e-6)
    assert coord["plan_actual_weights"]["plan_weights"]["ema_trend"] == pytest.approx(0.51)
    assert coord["advisories"] == []


def test_plan_actual_gap_advisory_is_explicit_waiver():
    host = SimpleNamespace(_coordination_pending_stale_seconds=3600.0)
    decision = {"allocation_plan": {
        "strategy_allocations": {"grid": {"target_weight": 1.0}},
        "plan_actual_max_gap": 0.5,
        "plan_actual_weights": {"plan": {"grid": 1.0}, "actual": {"grid": 0.5}},
    }}
    apply_coordination_to_decision(
        host, decision, {"orchestration_view": _view()}, [])
    coord = decision["coordination"]
    assert "plan_actual_weight_gap" in coord["advisories"]
    meta = coord["advisory_plan"]["plan_actual_weight_gap"]
    assert meta["status"] == "waived"
    assert meta["actionable"] is False
    assert meta["waiver_reason"] == "reconciled_in_plan"


class _FakeAllocator:
    def compute_allocation_plan(self, **kwargs):
        return {"strategy_allocations": {"grid": {"target_weight": 1.0}}}


def test_decide_reconciles_enabled_strategies_not_only_deployable(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
    }})
    orch.dynamic_allocator = _FakeAllocator()
    perception = {
        "equity": 100.0, "total_capital": 100.0,
        "market_regime": {"regime": "range_bound"},
        "contribution": {"strategies": {"grid": {"health_score": 70.0, "total_trades": 20}}},
        "allocation_weights": {
            "available": True, "weights": {"grid": 0.49, "ema_trend": 0.51},
        },
        "orchestration_view": _view(enabled_without_contribution=["ema_trend"]),
    }
    decision = asyncio.run(orch._decide(perception, None))
    allocs = decision["allocation_plan"]["strategy_allocations"]
    assert allocs["ema_trend"]["cold_start"] is True
    assert allocs["ema_trend"]["target_weight"] == pytest.approx(0.51)
    assert allocs["grid"]["target_weight"] == pytest.approx(0.49)
    coord = decision["coordination"]
    assert coord["unallocated_strategies"] == []
    assert coord["allocation_coverage"] == pytest.approx(1.0)
    assert coord["plan_actual_weights"]["max_gap"] == pytest.approx(0.0, abs=1e-6)


# ── 2. 低成交期代理反馈 ──────────────────────────────────────────

def test_build_proxy_feedback_components_and_score():
    perception = {
        "capital_utilization": {
            "available": True, "current_utilization": 0.0043,
            "dynamic_target": 0.0107, "utilization_gap": 0.0064,
        },
        "allocation_weights": {
            "available": True, "weights": {"grid": 0.5, "ema_trend": 0.5},
        },
    }
    report = {"decision": {"allocation_plan": {"strategy_allocations": {
        "grid": {"target_weight": 0.5}, "ema_trend": {"target_weight": 0.5},
    }}}}
    last_exec = {"action_results": [
        {"type": "reallocate", "status": "deployed"},
        {"type": "reallocate", "status": "notified"},
        {"type": "alert_action", "status": "notified"},
    ]}
    proxy = build_proxy_feedback(
        perception, report,
        last_execution_result=last_exec,
        prev_alert_types={"a", "b"}, cur_alert_types={"b"},
        prev_projection_accuracy={
            "sample_count": 10, "low_confidence": False, "median_bias_ratio": 1.1,
        },
        min_utilization_gap=0.05,
    )
    assert proxy["available"] is True
    comp = proxy["components"]
    assert comp["execution_success"] == pytest.approx(0.5)
    assert comp["alert_resolution"] == pytest.approx(0.5)
    assert comp["utilization_gap"] == pytest.approx(0.4019)
    assert comp["weight_tracking"] == pytest.approx(1.0)
    assert comp["projection_accuracy"] == pytest.approx(0.9)
    assert proxy["score"] == pytest.approx(0.6204, abs=1e-4)


def test_build_proxy_feedback_unavailable_when_no_signals():
    proxy = build_proxy_feedback({}, {})
    assert proxy["available"] is False
    assert proxy["score"] is None
    assert proxy["components"] == {}


def test_build_proxy_feedback_ignores_zero_realized_projection_bias():
    proxy = build_proxy_feedback(
        {}, {},
        prev_projection_accuracy={
            "sample_count": 20, "low_confidence": False, "median_bias_ratio": -0.0,
        },
    )
    assert "projection_accuracy" not in proxy["components"]
    assert proxy["available"] is False


def test_enhanced_rebalance_respects_agi_ratchet():
    from risk._adaptive_sizing import AdaptiveSizingMixin

    class _Host(AdaptiveSizingMixin):
        def __init__(self):
            self._dynamic_allocations = {"grid": 0.3779, "ema_trend": 0.6221}
            self._base_allocations = {"grid": 0.5, "ema_trend": 0.5}
            self._allocation_smoothing_new_weight = 0.3
            self._equity_monitor = None
            self._allocation_history = []
            self.ratchet_calls = []

        def _analyze_strategy_performance(self):
            return {"grid": {}, "ema_trend": {}}

        def _is_strategy_enabled(self, name):
            return True

        def _calculate_performance_scores(self, perf):
            return {"grid": 0.5, "ema_trend": 0.5}

        def _calculate_risk_parity_allocation(self, perf):
            return {"grid": 0.5, "ema_trend": 0.5}

        def _blend_allocation_methods(self, a, b):
            return {"grid": 0.5, "ema_trend": 0.5}

        def _calculate_volatility_adjusted_allocations(self, base):
            return dict(base)

        def _calculate_regime_scores(self):
            return {"grid": 0.5, "ema_trend": 0.5}

        def _strategy_deployability(self, name):
            return 1.0

        def _apply_agi_allocation_ratchet(self, weights, enabled_names):
            self.ratchet_calls.append((dict(weights), list(enabled_names)))
            old_grid = self._dynamic_allocations["grid"]
            if weights["grid"] > old_grid:
                weights["grid"] = old_grid
                weights["ema_trend"] = 1.0 - old_grid
            return True

    host = _Host()
    asyncio.run(host._enhanced_rebalance_allocations())
    assert host.ratchet_calls
    assert host._dynamic_allocations["grid"] == pytest.approx(0.3779)
    assert host._dynamic_allocations["ema_trend"] == pytest.approx(0.6221)


def test_reflect_uses_proxy_when_health_unmeasurable(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "min_health_sample": 10,
    }})
    perception = {
        "equity": 100.0,
        "contribution": {
            "total_trades": 2, "overall_health_score": 0.0, "total_pnl": -0.1,
            "strategies": {"grid": {"health_score": 0.0, "total_trades": 2, "health_grade": "N/A"}},
        },
        "capital_utilization": {"available": True, "utilization_gap": 0.004},
        "allocation_weights": {"available": True, "weights": {"grid": 0.5}},
        "proxy_feedback": {
            "available": True, "score": 0.8,
            "components": {"weight_tracking": 1.0}, "sample_count": 1,
        },
    }
    report = {
        "cycle": 5, "decision_id": "d1",
        "actions": [{"type": "reallocate", "strategy": "grid", "action": "decrease"}],
        "reflection": {},
        "decision": {"allocation_plan": {"strategy_allocations": {
            "grid": {"target_weight": 0.5},
        }}},
    }
    orch._reflect(report, perception, [])
    refl = report["reflection"]
    assert refl["health_grade"] == "N/A"
    assert refl["health_measurable"] is False
    assert refl["score_source"] == "proxy"
    assert refl["proxy_feedback"]["score"] == pytest.approx(0.8)
    # 0.5 + (0.8-0.5)*0.6 = 0.68；风险偏好 = 0.5*0.5 + 0.5*(0.5+0.3*0.2) = 0.53
    assert refl["decision_quality"] == pytest.approx(0.68)
    assert refl["risk_appetite"] == pytest.approx(0.53)
    pending, _ = orch._efficacy_state()
    assert len(pending) == 1
    assert pending[0]["metric"] == "proxy_weight_tracking"
    assert pending[0]["baseline"] == pytest.approx(1.0)


def test_reflect_keeps_health_source_when_measurable(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "min_health_sample": 10,
    }})
    perception = {
        "equity": 100.0,
        "contribution": {
            "total_trades": 20, "overall_health_score": 80.0, "total_pnl": 1.0,
            "strategies": {},
        },
        "proxy_feedback": {"available": False, "score": None, "components": {}},
    }
    report = {
        "cycle": 5, "decision_id": "d1", "actions": [], "reflection": {},
        "decision": {"allocation_plan": None},
    }
    orch._reflect(report, perception, [])
    refl = report["reflection"]
    assert refl["health_measurable"] is True
    assert refl["score_source"] == "health"
    assert refl["decision_quality"] == pytest.approx(0.5)


def test_reconcile_all_enabled_decrease_deadlock_renormalizes(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "action_reconciliation": {"enabled": True},
    }})
    orch._deployable_strategy_names_provider = lambda: ["grid", "ema_trend"]
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.1},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.2},
    ]
    kept = orch._reconcile_actions(actions)
    by = {a["strategy"]: a for a in kept if a.get("type") == "reallocate"}
    assert by["grid"]["target_allocation"] == pytest.approx(0.3333)
    assert by["ema_trend"]["target_allocation"] == pytest.approx(0.6667)
    assert by["grid"]["target_allocation_raw"] == pytest.approx(0.1)
    assert by["grid"]["reconciled_reason"] == "all_enabled_decrease_renormalized"
    assert len(orch._last_reconciliation["renormalized_decrease"]) == 2


def test_reconcile_risk_response_suppresses_concentration_counterpart(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "action_reconciliation": {"enabled": True},
    }})
    orch._deployable_strategy_names_provider = lambda: ["grid", "ema_trend"]
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.1,
         "reason": "risk_response:possible_consecutive_losses: 策略 grid 累计亏损"},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.2,
         "reason": "portfolio_concentration_trend: 组合集中度连续上升，降低 ema_trend 权重"},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.3,
         "reason": "diversification: 集中度过高，降低 ema_trend 权重"},
    ]
    kept = orch._reconcile_actions(actions)
    realloc = [a for a in kept if a.get("type") == "reallocate"]
    assert len(realloc) == 1
    assert realloc[0]["strategy"] == "grid"
    assert realloc[0]["target_allocation"] == pytest.approx(0.1)
    dropped = orch._last_reconciliation["dropped"]
    assert {d["dropped_reason"] for d in dropped} == {
        "risk_response_priority_concentration", "reallocate_dedup"}
    assert orch._last_reconciliation["risk_response_priority_strategies"] == ["grid"]
    assert orch._last_reconciliation["renormalized_decrease"] == []


def test_reconcile_risk_response_suppresses_net_exposure_guard_counterpart(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "action_reconciliation": {"enabled": True},
    }})
    orch._deployable_strategy_names_provider = lambda: ["grid", "ema_trend"]
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.1,
         "reason": "risk_response:possible_consecutive_losses: 策略 grid 累计亏损"},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.15,
         "reason": "net_exposure_guard: 组合方向性失衡，收敛最高权重策略敞口"},
    ]
    kept = orch._reconcile_actions(actions)
    realloc = [a for a in kept if a.get("type") == "reallocate"]
    assert len(realloc) == 1
    assert realloc[0]["strategy"] == "grid"
    assert realloc[0]["target_allocation"] == pytest.approx(0.1)
    dropped = orch._last_reconciliation["dropped"]
    assert dropped[0]["dropped_reason"] == "risk_response_priority_decrease"
    assert orch._last_reconciliation["renormalized_decrease"] == []


def test_reconcile_concentration_actions_renormalize_without_risk_response(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "action_reconciliation": {"enabled": True},
    }})
    orch._deployable_strategy_names_provider = lambda: ["grid", "ema_trend"]
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.3, "reason": "diversification: 集中度过高"},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.3,
         "reason": "portfolio_concentration_trend: 组合集中度连续上升"},
    ]
    kept = orch._reconcile_actions(actions)
    by = {a["strategy"]: a for a in kept if a.get("type") == "reallocate"}
    assert by["grid"]["target_allocation"] == pytest.approx(0.5)
    assert by["ema_trend"]["target_allocation"] == pytest.approx(0.5)
    assert orch._last_reconciliation["risk_response_priority_strategies"] == []


def test_reconcile_single_decrease_not_renormalized(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "action_reconciliation": {"enabled": True},
    }})
    orch._deployable_strategy_names_provider = lambda: ["grid", "ema_trend"]
    actions = [{
        "type": "reallocate", "strategy": "grid", "action": "decrease",
        "target_allocation": 0.1,
    }]
    kept = orch._reconcile_actions(actions)
    assert kept[0]["target_allocation"] == pytest.approx(0.1)
    assert "reconciled_reason" not in kept[0]


def test_perceive_attaches_proxy_feedback_and_allocation_weights():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {}})
    orch.set_allocation_weights_provider(lambda: {
        "weights": {"grid": 0.5, "ema_trend": 0.5}, "timestamp": "2026-12-27T14:30:00",
    })
    perception = asyncio.run(orch._perceive())
    assert "proxy_feedback" in perception
    assert "allocation_weights" in perception
    json.dumps(perception, allow_nan=False)


# ── 3. 顶层联动与统筹 advisory 闭环 ──────────────────────────────

def test_advisory_rules_explicit_mapping_and_waiver():
    assert ADVISORY_RULES["top_level_funding_rebalance"]["actionable"] is False
    assert ADVISORY_RULES["top_level_funding_rebalance"]["waiver_reason"] == \
        "no_top_level_rebalance_executor"
    assert ADVISORY_RULES["top_level_funding_rebalance"]["dispatch"] == "observe_only"
    stale = ADVISORY_RULES["pending_actions_stale"]
    assert stale["actionable"] is True
    assert stale["action_type"] == "pending_cleanup"
    assert stale["handler"] == "restricted_channel.expire_stale_pending"
    assert advisory_rule("unknown_x")["waiver_reason"] == "unknown_advisory"


def test_diagnose_advisory_throttled_within_cooldown():
    host = SimpleNamespace(
        _coordination_linkage_alert_enabled=True,
        _coordination_coverage_alert_enabled=True,
        _coordination_pending_stale_seconds=3600.0,
    )
    view = _view(
        top_level_linkage={
            "available": True, "funding_rebalance_needed": True,
            "optimization_pause_advised": True,
        },
    )
    alerts1 = []
    diagnose_coordination_gaps(host, {"orchestration_view": view}, alerts1)
    by_type = {a["type"]: a for a in alerts1}
    assert by_type["top_level_funding_rebalance"]["actionable"] is False
    assert by_type["top_level_funding_rebalance"]["waiver_reason"] == \
        "no_top_level_rebalance_executor"
    assert by_type["top_level_optimization_pause"]["waiver_reason"] == "ops_review_required"
    alerts2 = []
    diagnose_coordination_gaps(host, {"orchestration_view": view}, alerts2)
    assert alerts2 == []


def test_diagnose_pending_stale_maps_to_cleanup_handler():
    host = SimpleNamespace(
        _coordination_linkage_alert_enabled=False,
        _coordination_coverage_alert_enabled=False,
        _coordination_pending_stale_seconds=60.0,
    )
    view = _view(
        pending_stale_seconds=60.0,
        pending_actions={
            "available": True, "count": 2, "by_type": {"reallocate": 2},
            "oldest_age_seconds": 120.0, "stale": True,
        },
    )
    alerts = []
    diagnose_coordination_gaps(host, {"orchestration_view": view}, alerts)
    stale = [a for a in alerts if a["type"] == "pending_actions_stale"][0]
    assert stale["actionable"] is True
    assert stale["action_type"] == "pending_cleanup"
    assert stale["handler"] == "restricted_channel.expire_stale_pending"


def test_diagnose_enabled_unallocated_marks_observed_weights():
    host = SimpleNamespace(
        _coordination_linkage_alert_enabled=False,
        _coordination_coverage_alert_enabled=True,
        _coordination_pending_stale_seconds=3600.0,
    )
    view = _view(enabled_without_contribution=["ema_trend"])
    perception = {
        "orchestration_view": view,
        "allocation_weights": {"available": True, "weights": {"ema_trend": 0.51}},
    }
    alerts = []
    diagnose_coordination_gaps(host, perception, alerts)
    alert = [a for a in alerts if a["type"] == "enabled_strategy_unallocated"][0]
    assert alert["observed_weights"] == {"ema_trend": 0.51}
    assert "已按实时权重" in alert["message"]
    assert alert["actionable"] is False


def test_apply_coordination_advisory_plan_statuses():
    host = SimpleNamespace(_coordination_pending_stale_seconds=3600.0)
    view = _view(
        top_level_linkage={
            "available": True, "funding_rebalance_needed": True,
            "optimization_pause_advised": True,
        },
        pending_actions={
            "available": True, "count": 2, "by_type": {"reallocate": 2},
            "oldest_age_seconds": 7200.0, "stale": True,
        },
    )
    decision = {"allocation_plan": {"strategy_allocations": {
        "grid": {"target_weight": 0.5}, "ema_trend": {"target_weight": 0.5},
    }}}
    rationale = []
    apply_coordination_to_decision(host, decision, {"orchestration_view": view}, rationale)
    coord = decision["coordination"]
    plan = coord["advisory_plan"]
    assert plan["top_level_funding_rebalance"]["status"] == "waived"
    assert plan["top_level_funding_rebalance"]["actionable"] is False
    assert plan["top_level_optimization_pause"]["status"] == "waived"
    assert plan["pending_actions_stale"]["status"] == "open"
    assert plan["pending_actions_stale"]["action_type"] == "pending_cleanup"
    joined = "\n".join(rationale)
    assert "已显式豁免动作" in joined
    assert "expire_stale_pending" in joined
