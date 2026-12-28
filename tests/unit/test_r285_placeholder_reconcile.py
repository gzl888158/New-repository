"""r285: 占位策略（sync/manual_override）不得生成可部署权重动作或劫持 risk_response 仲裁。

实盘 2026-12-28 证据：sync（外部同步/手工占位标签，不在资金池内）触发
possible_consecutive_losses → risk_response decrease；r283 的 risk_response 优先规则
据此把 grid 的 give_back_guard_severe decrease 以 risk_response_priority_decrease
丢弃，导致利润严重回吐的策略无法减仓，权重随后被 DynamicAllocator 拉回 ~0.50。
"""
import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


def _orch(tmp_path, enabled=("grid", "ema_trend")):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "action_reconciliation": {"enabled": True},
    }})
    if enabled is not None:
        orch._deployable_strategy_names_provider = lambda: list(enabled)
    return orch


def test_placeholder_sync_risk_response_does_not_suppress_grid_give_back(tmp_path):
    orch = _orch(tmp_path)
    actions = [
        {"type": "param_adjust", "strategy": "sync", "param": "leverage", "value": 1.0,
         "reason": "param_adaptation:proxy_feedback_low: 策略 sync 累计亏损"},
        {"type": "reallocate", "strategy": "sync", "action": "decrease",
         "target_allocation": 0.1,
         "reason": "risk_response:possible_consecutive_losses: 策略 sync 累计亏损"},
        {"type": "reallocate", "strategy": "grid", "action": "increase",
         "target_allocation": 0.5414, "reason": "agi_utilization_low: 利用率偏低"},
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.1, "reason": "strategy_fee_ratio_guard: 手续费侵蚀过高"},
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.02, "reason": "give_back_guard_severe: 利润严重回吐"},
    ]
    kept = orch._reconcile_actions(actions)
    realloc = [a for a in kept if a.get("type") == "reallocate"]
    assert len(realloc) == 1
    assert realloc[0]["strategy"] == "grid"
    assert realloc[0]["target_allocation"] == pytest.approx(0.02)
    assert realloc[0]["reason"].startswith("give_back_guard_severe")
    assert not [a for a in kept if a.get("strategy") == "sync"]

    recon = orch._last_reconciliation
    assert recon["risk_response_priority_strategies"] == []
    assert recon["renormalized_decrease"] == []
    reasons = {(d["type"], d["strategy"], d["dropped_reason"]) for d in recon["dropped"]}
    assert ("reallocate", "sync", "placeholder_strategy_not_in_pool") in reasons
    assert ("param_adjust", "sync", "placeholder_strategy_not_in_pool") in reasons
    assert ("reallocate", "grid", "risk_reduce_priority") in reasons
    assert ("reallocate", "grid", "reallocate_dedup") in reasons


def test_placeholder_actions_dropped_but_alert_action_kept(tmp_path):
    orch = _orch(tmp_path)
    actions = [
        {"type": "param_adjust", "strategy": "manual_override", "param": "leverage",
         "value": 1.0, "reason": "param_adaptation:strategy_declining"},
        {"type": "alert_action", "level": "warning", "alert_type": "possible_consecutive_losses",
         "strategy": "sync", "detail": "占位标签告警仍需留痕"},
    ]
    kept = orch._reconcile_actions(actions)
    assert [a["type"] for a in kept] == ["alert_action"]
    assert orch._last_reconciliation["dropped"][0]["dropped_reason"] == \
        "placeholder_strategy_not_in_pool"


def test_out_of_pool_risk_response_does_not_hijack_priority(tmp_path):
    orch = _orch(tmp_path)
    actions = [
        {"type": "reallocate", "strategy": "external_sync", "action": "decrease",
         "target_allocation": 0.1,
         "reason": "risk_response:possible_consecutive_losses: 池外标签"},
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.02,
         "reason": "give_back_guard_severe: 利润严重回吐"},
    ]
    kept = orch._reconcile_actions(actions)
    by = {a["strategy"]: a for a in kept if a.get("type") == "reallocate"}
    assert "grid" in by
    assert by["grid"]["target_allocation"] == pytest.approx(0.02)
    assert orch._last_reconciliation["risk_response_priority_strategies"] == []
    assert not any(
        d.get("strategy") == "grid" and d.get("dropped_reason", "").startswith("risk_response_priority")
        for d in orch._last_reconciliation["dropped"]
    )
