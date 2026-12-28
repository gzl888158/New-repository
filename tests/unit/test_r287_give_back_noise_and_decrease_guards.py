"""r287: P0-2 give_back 微额噪声门槛 + P0-3 全启用减仓归一语义修正。"""
import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


def _give_back_orch(tmp_path, **overrides):
    cfg = {"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "give_back_guard": {
            "enabled": True, "give_back_threshold": 0.2, "reduce_target": 0.1,
            "severe_enabled": True, "severe_threshold": 0.5, "severe_reduce_target": 0.02,
            "critical_enabled": True, "critical_threshold": 0.8,
        },
    }}
    cfg["agi_orchestrator"]["give_back_guard"].update(overrides)
    return QuantAGIOrchestrator(config=cfg)


def _perception(total_pnl, total_trades=10):
    return {
        "equity": 1000.0,
        "used_margin": 100.0,
        "market_regime": {"regime": "range_bound", "strength": 0.4, "confidence": 0.6},
        "contribution": {"strategies": {"grid": {
            "total_pnl": total_pnl,
            "health_grade": "B",
            "lifecycle": "mature",
            "trend": "stable",
            "total_trades": total_trades,
        }}},
        "freeze_state": {},
    }


def test_p0_2_micro_peak_below_floor_does_not_trigger_give_back(tmp_path):
    orch = _give_back_orch(tmp_path)
    assert orch._give_back_min_peak_pnl_usdt == 0.5
    assert orch._give_back_min_give_back_pnl_usdt == 0.1
    assert orch._give_back_escalation_min_trades == 3
    orch._strategy_pnl_peak["grid"] = 0.02
    alerts = orch._diagnose(_perception(total_pnl=0.01))
    assert not [a for a in alerts if str(a.get("type", "")).startswith("pnl_give_back")]
    assert orch._strategy_pnl_peak["grid"] == pytest.approx(0.02)


def test_p0_2_micro_give_back_amount_below_floor_does_not_trigger(tmp_path):
    orch = _give_back_orch(tmp_path, give_back_threshold=0.001)
    orch._strategy_pnl_peak["grid"] = 10.0
    alerts = orch._diagnose(_perception(total_pnl=9.95))  # 回吐 0.05 < 0.1
    assert not [a for a in alerts if a.get("type") == "pnl_give_back"]
    alerts2 = orch._diagnose(_perception(total_pnl=9.8))  # 回吐 0.2 ≥ 0.1
    assert [a for a in alerts2 if a.get("type") == "pnl_give_back"]


def test_p0_2_low_trade_sample_suppresses_severe_and_critical(tmp_path):
    orch = _give_back_orch(tmp_path)
    orch._strategy_pnl_peak["grid"] = 10.0
    low = orch._diagnose(_perception(total_pnl=1.0, total_trades=2))  # 回吐 90%
    types = {a.get("type") for a in low}
    assert "pnl_give_back" in types
    assert "pnl_give_back_severe" not in types
    assert "pnl_give_back_critical" not in types
    high = orch._diagnose(_perception(total_pnl=1.0, total_trades=3))
    types2 = {a.get("type") for a in high}
    assert {"pnl_give_back", "pnl_give_back_severe", "pnl_give_back_critical"} <= types2


def _reconcile_orch(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "action_reconciliation": {"enabled": True},
    }})
    orch._deployable_strategy_names_provider = lambda: ["grid", "ema_trend"]
    return orch


def _decision(grid_w, ema_w):
    return {"allocation_plan": {"strategy_allocations": {
        "grid": {"target_weight": grid_w},
        "ema_trend": {"target_weight": ema_w},
    }}}


def test_p0_3_renormalization_never_raises_decrease_target_above_current(tmp_path):
    """实盘 cycle 7477 复现：grid give_back 0.02 + ema concentration 0.2，归一 0.0909/0.9091；
    ema 0.9091 > 当前 0.612 必须显式豁免，保留 grid give_back 0.02，绝不变反向加仓。"""
    orch = _reconcile_orch(tmp_path)
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.02, "reason": "give_back_guard_severe"},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.2,
         "reason": "portfolio_concentration_trend: 组合集中度连续上升"},
    ]
    kept = orch._reconcile_actions(actions, _decision(0.388027, 0.611973))
    realloc = [a for a in kept if a.get("type") == "reallocate"]
    assert len(realloc) == 1
    assert realloc[0]["strategy"] == "grid"
    assert realloc[0]["target_allocation"] == pytest.approx(0.02)
    assert realloc[0]["reconciled_reason"] == "all_enabled_decrease_priority_kept"
    dropped = orch._last_reconciliation["dropped"]
    assert any(d.get("dropped_reason") == "renormalization_priority_exempted"
               and d.get("strategy") == "ema_trend" for d in dropped)
    for a in realloc:
        assert a["target_allocation"] <= _decision(0.388027, 0.611973)[
            "allocation_plan"]["strategy_allocations"][a["strategy"]]["target_weight"] + 1e-6
    assert any(r.get("strategy") == "ema_trend" and r.get("exempted") is True
               for r in orch._last_reconciliation["renormalized_decrease"])


def test_p0_3_risk_response_beats_cost_decrease_in_priority(tmp_path):
    orch = _reconcile_orch(tmp_path)
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.5,
         "reason": "risk_response:possible_consecutive_losses: 策略 grid 累计亏损"},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.1, "reason": "strategy_fee_ratio_guard: 手续费占比过高"},
    ]
    kept = orch._reconcile_actions(actions, _decision(0.6, 0.4))
    realloc = [a for a in kept if a.get("type") == "reallocate"]
    assert len(realloc) == 1
    assert realloc[0]["strategy"] == "grid"
    assert realloc[0]["target_allocation"] == pytest.approx(0.5)
    dropped = orch._last_reconciliation["dropped"]
    assert any(d.get("strategy") == "ema_trend"
               and d.get("dropped_reason") in (
                   "risk_response_priority_decrease", "renormalization_priority_exempted")
               for d in dropped)


def test_p0_3_single_decrease_above_current_is_dropped(tmp_path):
    orch = _reconcile_orch(tmp_path)
    actions = [{
        "type": "reallocate", "strategy": "grid", "action": "decrease",
        "target_allocation": 0.5, "reason": "give_back_guard_severe",
    }]
    kept = orch._reconcile_actions(actions, _decision(0.3, 0.7))
    assert not [a for a in kept if a.get("type") == "reallocate"]
    dropped = orch._last_reconciliation["dropped"]
    assert dropped[0]["dropped_reason"] == "decrease_target_above_current"
