"""r263 AGI 统筹能力深化：全策略覆盖 + 跨闭环联动 + 待确认队列统筹。"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.restricted_execution_channel import RestrictedExecutionChannel
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
from orchestration.quant_agi_orchestrator._coordination import (
    apply_coordination_to_decision,
    build_orchestration_view,
    diagnose_coordination_gaps,
)
from orchestration.scheduler._agi_orchestrator import AGIOrchestratorMixin


# ── 感知统筹视图 ───────────────────────────────────────────────

def _view_host(**overrides):
    attrs = dict(
        _deployable_strategy_names_provider=lambda: [
            "grid", "trend", "donchian_breakout", "oscillation_harvest",
        ],
        _top_level_linkage_provider=lambda: {
            "funding_rebalance_needed": True,
            "optimization_pause_advised": True,
            "optimization_advised": False,
            "health_grade": "B",
            "last_update": "2026-12-26T09:50:00",
        },
        _pending_actions_provider=lambda: {
            "count": 2,
            "by_type": {"reallocate": 2},
            "oldest_age_seconds": 6000000.0,
        },
        _coordination_pending_stale_seconds=3600.0,
    )
    attrs.update(overrides)
    return SimpleNamespace(**attrs)


def _view_perception():
    return {
        "contribution": {"strategies": {"grid": {}, "trend": {}}},
        "strategy_activity": {
            "strategies": {
                "grid": {"has_open_position": True},
                "trend": {"has_open_position": False},
                "oscillation_harvest": {"has_open_position": False},
            },
            "range_bound": {"selected": "oscillation_harvest"},
        },
    }


def test_build_orchestration_view_collects_universe_linkage_and_pending():
    view = build_orchestration_view(_view_host(), _view_perception())
    assert view["enabled_available"] is True
    assert view["enabled_strategies"] == [
        "donchian_breakout", "grid", "oscillation_harvest", "trend",
    ]
    assert view["contribution_strategies"] == ["grid", "trend"]
    assert view["enabled_without_contribution"] == [
        "donchian_breakout", "oscillation_harvest",
    ]
    assert view["open_position_strategies"] == ["grid"]
    assert view["range_bound_selected"] == "oscillation_harvest"
    linkage = view["top_level_linkage"]
    assert linkage["available"] is True
    assert linkage["funding_rebalance_needed"] is True
    assert linkage["optimization_pause_advised"] is True
    assert linkage["health_grade"] == "B"
    pending = view["pending_actions"]
    assert pending["available"] is True
    assert pending["count"] == 2
    assert pending["by_type"] == {"reallocate": 2}
    assert pending["oldest_age_seconds"] == 6000000.0
    assert pending["stale"] is True


def test_build_orchestration_view_degrades_without_providers():
    view = build_orchestration_view(SimpleNamespace(), {"contribution": {}})
    assert view["enabled_available"] is False
    assert view["enabled_strategies"] == []
    assert view["enabled_without_contribution"] == []
    assert view["top_level_linkage"]["available"] is False
    assert view["top_level_linkage"]["funding_rebalance_needed"] is False
    assert view["pending_actions"]["available"] is False
    assert view["pending_actions"]["count"] == 0
    assert view["pending_actions"]["stale"] is False


def test_build_orchestration_view_empty_enabled_provider_is_authoritative():
    host = _view_host(_deployable_strategy_names_provider=lambda: [])
    view = build_orchestration_view(host, _view_perception())
    assert view["enabled_available"] is True
    assert view["enabled_strategies"] == []
    assert view["enabled_without_contribution"] == []


# ── 统筹缺口诊断 ──────────────────────────────────────────────

def _view_with(**overrides):
    base = {
        "enabled_without_contribution": ["donchian_breakout", "oscillation_harvest"],
        "top_level_linkage": {
            "available": True,
            "funding_rebalance_needed": True,
            "optimization_pause_advised": True,
            "optimization_advised": False,
            "health_grade": "B",
            "last_update": None,
        },
        "pending_actions": {
            "available": True,
            "count": 2,
            "by_type": {"reallocate": 2},
            "oldest_age_seconds": 7200.0,
            "stale": True,
        },
        "pending_stale_seconds": 3600.0,
    }
    base.update(overrides)
    return base


def test_diagnose_coordination_gaps_emits_all_four_alerts():
    alerts = []
    host = SimpleNamespace(
        _coordination_linkage_alert_enabled=True,
        _coordination_coverage_alert_enabled=True,
        _coordination_pending_stale_seconds=3600.0,
    )
    diagnose_coordination_gaps(
        host, {"orchestration_view": _view_with()}, alerts)
    by_type = {a["type"]: a for a in alerts}
    assert set(by_type) == {
        "top_level_funding_rebalance",
        "top_level_optimization_pause",
        "pending_actions_stale",
        "enabled_strategy_unallocated",
    }
    assert by_type["top_level_funding_rebalance"]["level"] == "info"
    assert by_type["top_level_optimization_pause"]["level"] == "warning"
    stale = by_type["pending_actions_stale"]
    assert stale["level"] == "warning"
    assert stale["pending_count"] == 2
    assert stale["oldest_age_seconds"] == 7200.0
    assert by_type["enabled_strategy_unallocated"]["strategies"] == [
        "donchian_breakout", "oscillation_harvest",
    ]


def test_diagnose_coordination_gaps_respects_flags_and_fresh_pending():
    alerts = []
    host = SimpleNamespace(
        _coordination_linkage_alert_enabled=False,
        _coordination_coverage_alert_enabled=False,
        _coordination_pending_stale_seconds=3600.0,
    )
    view = _view_with(
        top_level_linkage={
            "available": True, "funding_rebalance_needed": True,
            "optimization_pause_advised": True,
        },
        pending_actions={
            "available": True, "count": 1, "oldest_age_seconds": 10.0,
            "stale": False,
        },
    )
    diagnose_coordination_gaps(host, {"orchestration_view": view}, alerts)
    assert alerts == []
    # 无统筹视图时静默降级
    alerts2 = []
    diagnose_coordination_gaps(host, {}, alerts2)
    assert alerts2 == []


# ── 决策统筹摘要 ──────────────────────────────────────────────

def test_apply_coordination_to_decision_summary_and_rationale():
    host = SimpleNamespace(_coordination_pending_stale_seconds=3600.0)
    view = _view_with(enabled_strategies=[
        "grid", "trend", "donchian_breakout", "oscillation_harvest",
    ], open_position_strategies=["grid"], range_bound_selected="oscillation_harvest")
    decision = {
        "allocation_plan": {
            "strategy_allocations": {"grid": {"target_weight": 0.5}, "trend": {"target_weight": 0.5}},
        },
    }
    rationale = []
    apply_coordination_to_decision(
        host, decision, {"orchestration_view": view}, rationale)
    coord = decision["coordination"]
    assert coord["enabled_available"] is False  # view 未带 enabled_available 时默认 False
    assert coord["planned_strategies"] == ["grid", "trend"]
    assert coord["unallocated_strategies"] == ["donchian_breakout", "oscillation_harvest"]
    assert coord["allocation_coverage"] == pytest.approx(0.5)
    assert coord["open_position_strategies"] == ["grid"]
    assert coord["range_bound_selected"] == "oscillation_harvest"
    assert coord["top_level_linkage"]["funding_rebalance_needed"] is True
    assert coord["pending_actions"]["stale"] is True
    assert coord["advisories"] == [
        "top_level_funding_rebalance",
        "top_level_optimization_pause",
        "pending_actions_stale",
    ]
    joined = "\n".join(rationale)
    assert "统筹：2 个启用策略未纳入本轮分配计划" in joined
    assert "顶层联动标记资金侧重评估" in joined
    assert "顶层联动建议暂停自动寻优" in joined
    assert "受限执行通道存在 2 条待确认动作" in joined


def test_apply_coordination_to_decision_without_plan_and_without_view():
    host = SimpleNamespace(_coordination_pending_stale_seconds=3600.0)
    view = {"enabled_available": True, "enabled_strategies": ["grid", "trend"]}
    decision = {"allocation_plan": None}
    rationale = []
    apply_coordination_to_decision(
        host, decision, {"orchestration_view": view}, rationale)
    coord = decision["coordination"]
    assert coord["planned_strategies"] == []
    assert coord["unallocated_strategies"] == ["grid", "trend"]
    assert coord["allocation_coverage"] == 0.0
    assert any("未纳入本轮分配计划" in line for line in rationale)

    decision2 = {"allocation_plan": {"strategy_allocations": {"grid": {}}}}
    rationale2 = []
    apply_coordination_to_decision(host, decision2, {}, rationale2)
    assert decision2["coordination"]["enabled_strategies"] == []
    assert decision2["coordination"]["planned_strategies"] == ["grid"]
    assert decision2["coordination"]["unallocated_strategies"] == []
    assert rationale2 == []


# ── 编排器感知/决策/诊断集成 ───────────────────────────────────

def test_orchestrator_perceive_and_decide_carry_coordination():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {"coordination": {
        "pending_stale_seconds": 60,
        "coverage_alert_enabled": True,
        "linkage_alert_enabled": True,
    }}})
    orch.set_deployable_strategy_names_provider(
        lambda: ["grid", "trend", "donchian_breakout"])
    orch.set_top_level_linkage_provider(lambda: {
        "funding_rebalance_needed": True,
        "optimization_pause_advised": True,
        "health_grade": "C",
    })
    orch.set_pending_actions_provider(lambda: {
        "count": 2, "by_type": {"reallocate": 2}, "oldest_age_seconds": 120.0,
    })
    perception = asyncio.run(orch._perceive())
    view = perception["orchestration_view"]
    assert view["enabled_available"] is True
    assert view["enabled_strategies"] == ["donchian_breakout", "grid", "trend"]
    assert view["top_level_linkage"]["funding_rebalance_needed"] is True
    assert view["pending_actions"]["count"] == 2
    assert view["pending_actions"]["stale"] is True
    json.dumps(perception, allow_nan=False)

    decision = asyncio.run(orch._decide(perception))
    coord = decision["coordination"]
    assert coord["enabled_strategies"] == ["donchian_breakout", "grid", "trend"]
    assert coord["unallocated_strategies"] == ["donchian_breakout", "grid", "trend"]
    assert "top_level_funding_rebalance" in coord["advisories"]
    assert "pending_actions_stale" in coord["advisories"]
    assert any("统筹：" in line for line in decision["rationale"])


def test_orchestrator_diagnose_emits_coordination_alerts():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {"coordination": {
        "pending_stale_seconds": 60,
        "coverage_alert_enabled": True,
        "linkage_alert_enabled": True,
    }}})
    host = _view_host(
        _coordination_pending_stale_seconds=60.0,
        _pending_actions_provider=lambda: {
            "count": 2, "by_type": {"reallocate": 2}, "oldest_age_seconds": 120.0,
        },
    )
    view = build_orchestration_view(host, _view_perception())
    perception = {
        "equity": 1000.0,
        "total_capital": 1000.0,
        "used_margin": 0.0,
        "unrealized_pnl": 0.0,
        "contribution": {"available": True, "strategies": {}},
        "market_regime": {"regime": "range_bound", "strength": 0.4, "confidence": 0.7},
        "equity_status": {
            "mode": "normal", "max_drawdown_pct": 0.0,
            "consecutive_up": 0, "consecutive_down": 0,
        },
        "opening_readiness": {},
        "capital_reconciliation": {},
        "freeze_state": {},
        "orchestration_view": view,
    }
    alerts = orch._diagnose(perception)
    types = {a.get("type") for a in alerts}
    assert "top_level_funding_rebalance" in types
    assert "top_level_optimization_pause" in types
    assert "pending_actions_stale" in types
    assert "enabled_strategy_unallocated" in types


# ── 受限执行通道待确认摘要 ─────────────────────────────────────

def test_pending_summary_missing_file_returns_zero(tmp_path):
    channel = RestrictedExecutionChannel(pending_path=str(tmp_path / "none.json"))
    summary = channel.get_pending_summary()
    assert summary == {"count": 0, "by_type": {}, "oldest_age_seconds": 0.0}


def test_pending_summary_counts_types_and_oldest_age(tmp_path):
    pending_path = tmp_path / "pending.json"
    old_ts = (datetime.now() - timedelta(hours=2)).isoformat()
    recent_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    items = [
        {"trace_id": "t1", "type": "reallocate", "timestamp": old_ts},
        {"trace_id": "t2", "type": "reallocate", "timestamp": "bad-ts"},
        {"trace_id": "t3", "type": "alert_action", "timestamp": recent_ts},
        "not-a-dict",
    ]
    pending_path.write_text(json.dumps(items), encoding="utf-8")
    channel = RestrictedExecutionChannel(pending_path=str(pending_path))
    summary = channel.get_pending_summary()
    assert summary["count"] == 3
    assert summary["by_type"] == {"reallocate": 2, "alert_action": 1}
    assert 7100 <= summary["oldest_age_seconds"] <= 7300
    # 只读：不修改文件
    assert json.loads(pending_path.read_text(encoding="utf-8")) == items


# ── Scheduler 快照注入辅助 ─────────────────────────────────────

def test_scheduler_linkage_and_pending_snapshots():
    fake = SimpleNamespace(
        top_level_agi=SimpleNamespace(
            get_linkage_state=lambda: {
                "funding_rebalance_needed": True, "health_grade": "B",
            }),
        restricted_execution_channel=SimpleNamespace(
            get_pending_summary=lambda: {
                "count": 1, "by_type": {"reallocate": 1},
                "oldest_age_seconds": 10.0,
            }),
    )
    linkage = AGIOrchestratorMixin._agi_top_level_linkage_snapshot(fake)
    assert linkage["funding_rebalance_needed"] is True
    assert linkage["health_grade"] == "B"
    pending = AGIOrchestratorMixin._agi_pending_actions_snapshot(fake)
    assert pending["count"] == 1

    empty = SimpleNamespace()
    assert AGIOrchestratorMixin._agi_top_level_linkage_snapshot(empty) == {}
    assert AGIOrchestratorMixin._agi_pending_actions_snapshot(empty) == {}

    def _boom():
        raise RuntimeError("boom")

    broken = SimpleNamespace(
        top_level_agi=SimpleNamespace(get_linkage_state=_boom),
        restricted_execution_channel=SimpleNamespace(get_pending_summary=_boom),
    )
    assert AGIOrchestratorMixin._agi_top_level_linkage_snapshot(broken) == {}
    assert AGIOrchestratorMixin._agi_pending_actions_snapshot(broken) == {}
