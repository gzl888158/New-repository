"""r276: AGI-owned capital utilization allocation deepening tests."""
import asyncio
import json
from types import SimpleNamespace
from pathlib import Path

import pytest
import yaml

from kernel.capital_utilization_engine import (
    CapitalUtilizationEngine,
    UtilizationAction,
    UtilizationTier,
)
from orchestration.quant_agi_orchestrator._orchestrator import QuantAGIOrchestrator
from orchestration.quant_agi_orchestrator._utilization_allocation import (
    UtilizationAllocationMixin,
    build_utilization_actions,
)
from orchestration.scheduler._agi_orchestrator import AGIOrchestratorMixin
from risk.adaptive_controller import AdaptiveController

ROOT = Path(__file__).resolve().parents[2]


def _plan(weights):
    return {"strategy_allocations": {s: {"target_weight": w} for s, w in weights.items()}}


def _util(**kw):
    base = {
        "available": True,
        "current_utilization": 0.30,
        "dynamic_target": 0.70,
        "capacity_target": 0.75,
        "margin_reconciliation_ok": True,
        "recommended_action": "boost_moderate",
        "utilization_tier": "moderate_low",
        "strategy_targets": {"grid": 0.60, "ema_trend": 0.40},
    }
    base.update(kw)
    return base


def test_low_utilization_aligns_weights_toward_strategy_targets():
    acts = build_utilization_actions(_util(), _plan({"grid": 0.80, "ema_trend": 0.20}),
                                     min_gap=0.05, alpha=0.5, max_step=0.10)
    assert len(acts) == 1
    a = acts[0]
    assert a["type"] == "reallocate" and a["strategy"] == "ema_trend" and a["action"] == "increase"
    # delta=0.20, step=min(0.10, 0.10)=0.10 -> target 0.30
    assert a["target_allocation"] == pytest.approx(0.30)
    assert "agi_utilization_low" in a["reason"]


def test_high_utilization_trims_overweight_bounded():
    acts = build_utilization_actions(
        _util(current_utilization=0.90, dynamic_target=0.70, utilization_tier="high",
              recommended_action="reduce_moderate"),
        _plan({"grid": 0.80, "ema_trend": 0.20}), high_gap=0.05, alpha=0.5, max_step=0.10,
    )
    assert acts and acts[0]["action"] == "decrease"
    assert acts[0]["strategy"] == "grid"
    assert acts[0]["target_allocation"] == pytest.approx(0.70)


def test_emergency_reconciliation_and_capacity_guards():
    assert build_utilization_actions(_util(recommended_action="emergency_freeze"),
                                     _plan({"grid": 0.5, "ema_trend": 0.5})) == []
    assert build_utilization_actions(_util(margin_reconciliation_ok=False),
                                     _plan({"grid": 0.5, "ema_trend": 0.5})) == []
    # capacity_target caps target: current 0.72 vs cap 0.75 => gap 0.03 < min_gap => no action
    assert build_utilization_actions(
        _util(current_utilization=0.72, dynamic_target=0.95, capacity_target=0.75),
        _plan({"grid": 0.5, "ema_trend": 0.5})) == []


def test_mixin_respects_enabled_and_alerts():
    host = SimpleNamespace(config={"agi_orchestrator": {"utilization_allocation": {"enabled": True}}})
    host._utilization_allocation_cfg = lambda: UtilizationAllocationMixin._utilization_allocation_cfg(host)
    decision = {"capital_utilization": _util(), "allocation_plan": _plan({"grid": 0.8, "ema_trend": 0.2})}
    acts = UtilizationAllocationMixin._utilization_allocation_actions(host, decision)
    assert len(acts) == 1
    assert UtilizationAllocationMixin._utilization_allocation_actions(
        host, decision, [{"type": "capital_reconciliation_failed"}]) == []
    host.config = {"agi_orchestrator": {"utilization_allocation": {"enabled": False}}}
    assert UtilizationAllocationMixin._utilization_allocation_actions(host, decision) == []


def test_scheduler_utilization_snapshot_normalizes_gap():
    ctrl = SimpleNamespace(get_capital_utilization=lambda: {
        "status": "normal", "utilization_rate": 0.42, "target_utilization": 0.70,
        "total_equity": 250.0, "strategy_targets": {"grid": 1.0},
        "margin_reconciliation_ok": True,
    })
    host = SimpleNamespace(adaptive_controller=ctrl)
    snap = AGIOrchestratorMixin._agi_capital_utilization_snapshot(host)
    assert snap["available"] is True
    assert snap["current_utilization"] == pytest.approx(0.42)
    assert snap["dynamic_target"] == pytest.approx(0.70)
    assert snap["utilization_gap"] == pytest.approx(0.28)
    ctrl2 = SimpleNamespace(get_capital_utilization=lambda: {"status": "warming_up", "target_utilization": 0.7})
    snap2 = AGIOrchestratorMixin._agi_capital_utilization_snapshot(SimpleNamespace(adaptive_controller=ctrl2))
    assert snap2["available"] is False


def test_agi_perceives_and_carries_capital_utilization():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {"enabled": True}})
    orch.set_capital_utilization_provider(lambda: {
        "available": True, "current_utilization": 0.35, "dynamic_target": 0.7,
        "utilization_gap": 0.35, "strategy_targets": {"grid": 0.7, "ema_trend": 0.3},
    })
    perception = asyncio.run(orch._perceive())
    assert perception["capital_utilization"]["utilization_gap"] == pytest.approx(0.35)
    json.dumps(perception, allow_nan=False)
    decision = asyncio.run(orch._decide(perception))
    assert decision["capital_utilization"]["current_utilization"] == pytest.approx(0.35)


def test_agi_owns_utilization_skips_direct_allocation_shift():
    calls = []
    report = SimpleNamespace(
        dynamic_target=0.70, utilization_tier=UtilizationTier.MODERATE_LOW,
        recommended_action=UtilizationAction.BOOST_MODERATE, capital_efficiency=0.0,
        utilization_trend=0.0, utilization_volatility=0.0, volatility_regime="normal",
        session="unknown", strategy_targets={"grid": 1.0}, capacity_target=0.75,
        uncapped_target=0.75, max_deployable_notional=0.0, per_order_notional_cap=0.0,
        deployed_notional=0.0, deployed_notional_ratio=0.0, position_boost=1.0,
        allocation_shift={"grid": 0.05},
    )
    engine = SimpleNamespace(analyze=lambda **kw: report)
    ctrl = AdaptiveController.__new__(AdaptiveController)
    ctrl.config = {"agi_orchestrator": {"enabled": True, "utilization_allocation": {"enabled": True}}}
    ctrl._utilization_engine = engine
    ctrl._capital_utilization = {}
    ctrl._latest_utilization_report = None
    ctrl._get_atr_ratio = lambda: 1.0
    ctrl._get_recent_strategy_pnl = lambda: {}
    ctrl._get_total_drawdown_pct = lambda: 0.0
    ctrl._cap_position_boost_by_risk_budget = lambda x: x
    ctrl._apply_allocation_shift = lambda *a, **k: calls.append((a, k))
    ctrl._run_utilization_engine_analysis(
        250.0, 80.0, 170.0, {"grid": 80.0}, 80.0, 0.0, True, 0.32, 0.0)
    assert calls == []
    assert ctrl._capital_utilization["utilization_tier"] == "moderate_low"
    # legacy behavior preserved when AGI utilization allocation is disabled
    ctrl.config = {"agi_orchestrator": {"enabled": True, "utilization_allocation": {"enabled": False}}}
    ctrl._run_utilization_engine_analysis(
        250.0, 80.0, 170.0, {"grid": 80.0}, 80.0, 0.0, True, 0.32, 0.0)
    assert len(calls) == 1


def test_r276_config_pins():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    agi = cfg["agi_orchestrator"]
    ua = agi["utilization_allocation"]
    assert agi["enabled"] is True and agi["autonomous"] is True
    assert ua["enabled"] is True
    assert ua["min_gap"] == 0.05 and ua["high_gap"] == 0.05
    assert ua["max_step"] == 0.10 and ua["max_actions"] == 2
