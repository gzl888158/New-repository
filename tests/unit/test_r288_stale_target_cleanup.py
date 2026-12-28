"""r288 (P0-4): 豁免/丢弃 decrease 时清除陈旧 AGI 目标，避免棘轮继续拉权重。"""
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
from orchestration.quant_agi_orchestrator._r288_stale_target_cleanup import (
    clear_agi_target,
    clear_stale_agi_targets,
)


class _FakeController:
    def __init__(self):
        self._agi_allocation_targets = {
            "grid": {"target": 0.0909, "expires_ts": 9999999999.0},
            "ema_trend": {"target": 0.2, "expires_ts": 9999999999.0},
        }
        self.persisted = 0

    def _persist_dynamic_allocations(self):
        self.persisted += 1


def test_clear_agi_target_removes_and_persists():
    ac = _FakeController()
    assert clear_agi_target(ac, "grid", "test") is True
    assert "grid" not in ac._agi_allocation_targets
    assert "ema_trend" in ac._agi_allocation_targets
    assert ac.persisted == 1
    assert clear_agi_target(ac, "grid") is False
    assert clear_agi_target(None, "grid") is False


def _orch(tmp_path, clearer):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "action_reconciliation": {"enabled": True},
    }})
    orch._deployable_strategy_names_provider = lambda: ["grid", "ema_trend"]
    orch.set_allocation_target_clearer(clearer)
    return orch


def _decision(grid_w, ema_w):
    return {"allocation_plan": {"strategy_allocations": {
        "grid": {"target_weight": grid_w},
        "ema_trend": {"target_weight": ema_w},
    }}}


def test_reconcile_exempted_decrease_clears_stale_target(tmp_path):
    calls = []

    def clearer(strategy, reason):
        calls.append((strategy, reason))
        return True

    orch = _orch(tmp_path, clearer)
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.1, "reason": "strategy_fee_ratio_guard: 手续费占比过高"},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.2,
         "reason": "portfolio_concentration_trend: 组合集中度连续上升"},
    ]
    kept = orch._reconcile_actions(actions, _decision(0.15, 0.85))
    assert [a["strategy"] for a in kept if a.get("type") == "reallocate"] == ["ema_trend"]
    assert calls == [("grid", "renormalization_priority_exempted")]
    assert orch._last_reconciliation["cleared_stale_targets"] == [
        {"strategy": "grid", "reason": "renormalization_priority_exempted"}
    ]


def test_reconcile_risk_response_dropped_counterpart_clears_stale_target(tmp_path):
    calls = []
    orch = _orch(tmp_path, lambda s, r: calls.append((s, r)) or True)
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "decrease",
         "target_allocation": 0.1,
         "reason": "risk_response:possible_consecutive_losses: 策略 grid 累计亏损"},
        {"type": "reallocate", "strategy": "ema_trend", "action": "decrease",
         "target_allocation": 0.2,
         "reason": "portfolio_concentration_trend: 组合集中度连续上升"},
    ]
    orch._reconcile_actions(actions, _decision(0.5, 0.5))
    assert calls == [("ema_trend", "risk_response_priority_concentration")]


def test_reconcile_kept_decrease_does_not_clear_target(tmp_path):
    calls = []
    orch = _orch(tmp_path, lambda s, r: calls.append((s, r)) or True)
    actions = [{
        "type": "reallocate", "strategy": "ema_trend", "action": "decrease",
        "target_allocation": 0.2,
        "reason": "portfolio_concentration_trend: 组合集中度连续上升",
    }]
    orch._reconcile_actions(actions, _decision(0.15, 0.85))
    assert calls == []
    assert orch._last_reconciliation["cleared_stale_targets"] == []


def test_clear_stale_targets_noop_without_clearer():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {}})
    dropped = [{"action": "decrease", "strategy": "grid",
                "dropped_reason": "renormalization_priority_exempted"}]
    assert clear_stale_agi_targets(orch, dropped) == []
