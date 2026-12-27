"""r281 AGI 运维短板深化：alert_action 冷却、execution_starvation 诊断、利用率 min_gap 相对化与代理达成率。"""
import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
from orchestration.quant_agi_orchestrator._proxy_feedback import build_proxy_feedback
from orchestration.quant_agi_orchestrator._utilization_allocation import (
    build_utilization_actions,
)


def _orch(tmp_path):
    return QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
    }})


# ── 1. alert_action 冷却去重 ─────────────────────────────────────

def test_alert_action_throttle_cools_down_warning_but_not_critical(tmp_path):
    orch = _orch(tmp_path)
    orch._cycle_count = 100
    orch._last_reconciliation = {"kept_count": 2}
    actions = [
        {"type": "alert_action", "level": "warning", "alert_type": "low_capital_utilization"},
        {"type": "alert_action", "level": "critical", "alert_type": "opening_execution_blocked"},
        {"type": "reallocate", "strategy": "grid", "action": "decrease", "target_allocation": 0.1},
    ]
    first = orch._throttle_alert_actions(actions)
    assert [a.get("alert_type") or a.get("type") for a in first] == [
        "low_capital_utilization", "opening_execution_blocked", "reallocate"]

    orch._cycle_count = 105
    second = orch._throttle_alert_actions(actions)
    assert [a.get("alert_type") or a.get("type") for a in second] == [
        "opening_execution_blocked", "reallocate"]
    assert orch._last_alert_throttle["suppressed_count"] == 1
    assert orch._last_alert_throttle["suppressed"][0]["alert_type"] == "low_capital_utilization"
    assert orch._last_reconciliation["alert_throttle"]["suppressed_count"] == 1

    orch._cycle_count = 112
    third = orch._throttle_alert_actions(actions)
    assert [a.get("alert_type") or a.get("type") for a in third] == [
        "low_capital_utilization", "opening_execution_blocked", "reallocate"]


def test_alert_action_throttle_separates_keys_by_alert_type(tmp_path):
    orch = _orch(tmp_path)
    orch._cycle_count = 10
    actions = [
        {"type": "alert_action", "level": "warning", "alert_type": "a", "strategy": "grid"},
        {"type": "alert_action", "level": "warning", "alert_type": "b", "strategy": "grid"},
    ]
    assert len(orch._throttle_alert_actions(actions)) == 2
    orch._cycle_count = 11
    kept = orch._throttle_alert_actions(actions)
    assert kept == []


# ── 2. execution_starvation 诊断 ─────────────────────────────────

def test_execution_starvation_diagnostic_replaces_generic_utilization_alert(tmp_path):
    orch = _orch(tmp_path)
    perception = {"opening_readiness": {"signal_rejections": {
        "total": 91800,
        "top_by_reason": {
            "signal_density": 110346, "callback": 95234,
            "pending_entry_exists": 66230, "signal_quality_low": 55263,
            "anti_harvest_negative_net_expectancy": 34752, "other": 1,
        },
        "top_by_strategy_reason": {
            "grid": {"anti_harvest_negative_net_expectancy": 34752,
                     "anti_harvest_cost_exceeds_spacing": 1280},
            "ema_trend": {"high_value_symbol_low_equity": 10197,
                          "capital_focus_symbol_not_focused": 10147},
        },
    }}}
    alerts = [
        {"level": "warning", "type": "low_capital_utilization", "message": "旧告警"},
        {"level": "warning", "type": "high_concentration", "message": "保留"},
    ]
    assert orch._diagnose_execution_starvation(perception, alerts) is True
    types = [a.get("type") for a in alerts]
    assert "low_capital_utilization" not in types
    assert "high_concentration" in types
    starvation = next(a for a in alerts if a.get("type") == "execution_starvation")
    assert starvation["level"] == "warning"
    assert starvation["rejection_total"] == 91800
    assert starvation["top_reasons"]["signal_density"] == 110346
    assert len(starvation["top_reasons"]) == 5
    assert starvation["top_by_strategy_reason"]["grid"][
        "anti_harvest_negative_net_expectancy"] == 34752
    assert "91800" in starvation["message"]
    assert starvation["actionable"] is True
    recs = {r["strategy"]: r for r in starvation["recommendations"]}
    assert recs["grid"]["suggested_action"] == "param_adjust"
    assert recs["grid"]["reason"] == "anti_harvest_negative_net_expectancy"
    assert recs["ema_trend"]["suggested_action"] == "waive"
    assert recs["ema_trend"]["reason"] == "high_value_symbol_low_equity"


def test_execution_starvation_diagnostic_skips_below_threshold(tmp_path):
    orch = _orch(tmp_path)
    perception = {"opening_readiness": {"signal_rejections": {
        "total": 99, "top_by_reason": {"signal_density": 99},
    }}}
    alerts = [{"level": "warning", "type": "low_capital_utilization"}]
    assert orch._diagnose_execution_starvation(perception, alerts) is False
    assert [a["type"] for a in alerts] == ["low_capital_utilization"]


# ── 3. 利用率 min_gap 相对化 + 代理达成率 ─────────────────────────

def test_utilization_min_gap_scales_with_nano_capacity_target():
    util = {
        "available": True, "margin_reconciliation_ok": True,
        "recommended_action": "boost_aggressive", "utilization_tier": "critical_low",
        "current_utilization": 0.0, "dynamic_target": 0.0107,
        "capacity_target": 0.0107, "utilization_gap": 0.0107,
        "strategy_targets": {"grid": 0.6},
    }
    plan = {"strategy_allocations": {
        "grid": {"target_weight": 0.1056}, "ema_trend": {"target_weight": 0.8944},
    }}
    actions = build_utilization_actions(util, plan, min_gap=0.05)
    assert len(actions) == 1
    assert actions[0]["strategy"] == "grid"
    assert actions[0]["action"] == "increase"
    assert actions[0]["target_allocation"] > 0.1056
    assert "agi_utilization_low" in actions[0]["reason"]

    util["current_utilization"] = 0.0107
    util["utilization_gap"] = 0.0
    assert build_utilization_actions(util, plan, min_gap=0.05) == []


def test_projection_accuracy_excludes_zero_activity_legacy_samples(tmp_path):
    orch = _orch(tmp_path)
    orch._projection_min_accuracy_samples = 2
    orch._decision_quality_use_cycle_pnl = True
    orch._last_decision_total_pnl = 100.0
    orch._last_projection = {
        "available": True, "projection_cycle": 1, "regime": "trend_up",
        "total": {"base_case": {"per_cycle": -0.01}},
    }
    orch._projection_accuracy.extend(
        [{"actual": 0.0, "bias_ratio": -0.0, "regime": "trend_up"}] * 16
        + [{"actual": -0.01, "bias_ratio": -0.45, "regime": "trend_up"}] * 2
    )
    acc = orch._track_projection_accuracy({"contribution": {"total_pnl": 100.0}})
    assert acc["raw_sample_count"] == 18
    assert acc["sample_count"] == 2
    assert acc["median_bias_ratio"] == pytest.approx(-0.45)
    assert acc["low_confidence"] is False
    assert acc["correction_factor"] == pytest.approx(0.5)
    assert len(acc["history"]) == 2

    orch._projection_min_accuracy_samples = 3
    acc2 = orch._track_projection_accuracy({"contribution": {"total_pnl": 100.0}})
    assert acc2["sample_count"] == 2
    assert acc2["low_confidence"] is True
    assert acc2["correction_factor"] == pytest.approx(1.0)
    assert acc2["median_bias_ratio"] == pytest.approx(1.0)


def test_proxy_utilization_component_uses_achievement_ratio():
    base = {"available": True, "dynamic_target": 0.0107, "capacity_target": 0.0107}
    zero = build_proxy_feedback(
        {"capital_utilization": {**base, "current_utilization": 0.0,
                                 "utilization_gap": 0.0107}}, {})
    assert zero["components"]["utilization_gap"] == pytest.approx(0.0)
    assert zero["score"] == pytest.approx(0.0)

    half = build_proxy_feedback(
        {"capital_utilization": {**base, "current_utilization": 0.0043,
                                 "utilization_gap": 0.0064}}, {})
    assert half["components"]["utilization_gap"] == pytest.approx(0.4019)
