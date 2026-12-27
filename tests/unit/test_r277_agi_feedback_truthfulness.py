"""r277 AGI 执行反馈与效果闭环求真。

覆盖三处短板：
1. allocation grace 不再把启动后首次调仓的存量策略误判为新策略（曾把 AGI 减配反向钉回 base）；
2. AGI reallocate / idle_cash 部署器以真实权重变化回报 deployed，被吞掉/反向时降级；
3. 动作效果闭环剔除通知类与不可测健康度样本，避免 0/300 假起效率阻断恢复动作；
4. 利用率诊断优先消费 r276 capital_utilization 快照口径。
"""
import asyncio
import time
from collections import deque
from types import SimpleNamespace

import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
from orchestration.quant_agi_orchestrator._diagnostic_account_plugins import (
    diagnose_capital_utilization,
)
from orchestration.scheduler._agi_orchestrator import AGIOrchestratorMixin
from risk.adaptive_controller import AdaptiveController


# ── 1. allocation grace 语义 ──────────────────────────────────────

def _shift_ctrl(grace=900.0, max_shift=0.15):
    ctrl = AdaptiveController.__new__(AdaptiveController)
    ctrl.config = {"risk_budget": {"reallocation": {
        "max_shift_ratio": max_shift,
        "min_interval_sec": 0,
        "min_delta": 0.01,
        "new_strategy_grace_sec": grace,
    }}}
    ctrl._dynamic_allocations = {"grid": 0.5, "ema_trend": 0.5}
    ctrl._base_allocations = {"grid": 0.5, "ema_trend": 0.5}
    ctrl._allocation_history = []
    ctrl._is_strategy_enabled = lambda s: True
    return ctrl


def test_first_negative_shift_after_boot_applies_without_grace():
    ctrl = _shift_ctrl()
    ctrl._apply_allocation_shift({"grid": -0.15})
    # grid 0.5-0.15=0.35 / ema 0.5 → 归一化 0.35/0.85 与 0.5/0.85
    assert ctrl._dynamic_allocations["grid"] == pytest.approx(0.35 / 0.85)
    assert ctrl._dynamic_allocations["ema_trend"] == pytest.approx(0.5 / 0.85)
    assert ctrl._dynamic_allocations["grid"] < 0.5
    assert "grid" not in getattr(ctrl, "_allocation_grace_until", {})
    assert len(ctrl._allocation_history) == 1


def test_newly_enabled_strategy_still_gets_grace_and_pin():
    ctrl = _shift_ctrl()
    ctrl._dynamic_allocations = {"grid": 0.5, "ema_trend": 0.5, "trend": 0.0}
    ctrl._base_allocations = {"grid": 0.4, "ema_trend": 0.4, "trend": 0.2}
    enabled = {"grid", "ema_trend"}
    ctrl._is_strategy_enabled = lambda s: s in enabled
    ctrl._apply_allocation_shift({"grid": 0.05})
    assert "grid" not in ctrl._allocation_grace_until

    enabled.add("trend")
    ctrl._apply_allocation_shift({"trend": -0.10})
    assert "trend" in ctrl._allocation_grace_until
    assert ctrl._allocation_grace_until["trend"] > time.time()
    # 宽限期内新策略被钉回 base，且负向偏移未生效
    assert ctrl._dynamic_allocations["trend"] == pytest.approx(0.2)
    assert ctrl._dynamic_allocations["grid"] < 0.5


# ── 2. 部署器真实权重变化回报 ────────────────────────────────────

class _Host(AGIOrchestratorMixin):
    def __init__(self, controller):
        self.config = {"agi_orchestrator": {}}
        self.adaptive_controller = controller

    def _capital_reconciliation_failed(self) -> bool:
        return False


def test_reallocate_deployer_reports_applied_delta():
    ctrl = _shift_ctrl()
    host = _Host(ctrl)
    result = asyncio.run(host._reallocate_deployer(
        {"strategy": "grid", "target_allocation": 0.1}
    ))
    assert result["deployed"] is True
    assert result["before"] == pytest.approx(0.5)
    assert result["after"] == pytest.approx(0.35 / 0.85)
    assert result["after"] < result["before"]
    assert result["applied"] == pytest.approx(result["after"] - result["before"])


def test_reallocate_deployer_suppressed_is_not_deployed():
    ctrl = _shift_ctrl()
    ctrl._allocation_known_enabled = {"grid", "ema_trend"}
    ctrl._allocation_grace_until = {"grid": time.time() + 900}
    host = _Host(ctrl)
    result = asyncio.run(host._reallocate_deployer(
        {"strategy": "grid", "target_allocation": 0.1}
    ))
    assert result["deployed"] is False
    assert result["reason"] == "allocation_shift_no_effect"
    assert ctrl._dynamic_allocations["grid"] == pytest.approx(0.5)


def test_reallocate_deployer_already_at_target():
    ctrl = _shift_ctrl()
    ctrl._dynamic_allocations = {"grid": 0.1, "ema_trend": 0.9}
    host = _Host(ctrl)
    result = asyncio.run(host._reallocate_deployer(
        {"strategy": "grid", "target_allocation": 0.1}
    ))
    assert result["deployed"] is False
    assert result["reason"] == "already_at_target"


def test_idle_cash_deployer_no_effect_is_not_deployed():
    class _NoopCtrl:
        _dynamic_allocations = {"grid": 0.5, "ema_trend": 0.5}

        def _apply_allocation_shift(self, shifts):
            return None

    host = _Host(_NoopCtrl())
    result = asyncio.run(host._idle_cash_deployer({"strategy": "grid"}))
    assert result["deployed"] is False
    assert result["reason"] == "allocation_shift_no_effect"


def test_idle_cash_deployer_reports_effective_boost():
    ctrl = _shift_ctrl()
    host = _Host(ctrl)
    result = asyncio.run(host._idle_cash_deployer({"strategy": "grid"}))
    assert result["deployed"] is True
    assert result["after"] > result["before"]


# ── 3. 动作效果闭环去毒 ──────────────────────────────────────────

def _eff_orch(tmp_path, **cfg_overrides):
    cfg = {
        "enabled": True,
        "eval_window_cycles": 2,
        "tolerance": 0.05,
        "min_samples": 2,
        "low_efficacy_threshold": 0.3,
    }
    cfg.update(cfg_overrides)
    return QuantAGIOrchestrator(config={
        "agi_orchestrator": {
            "state_path": str(tmp_path / "state.json"),
            "min_health_sample": 10,
            "action_efficacy": cfg,
        }
    })


def _perception(portfolio=0.5, grid=0.4, *, trades=20, grid_trades=20, grid_grade=None):
    item = {"health_score": grid, "total_trades": grid_trades}
    if grid_grade is not None:
        item["health_grade"] = grid_grade
    return {
        "equity": 100.0,
        "contribution": {
            "overall_health_score": portfolio,
            "total_trades": trades,
            "strategies": {"grid": item},
        },
    }


def test_notification_actions_not_registered(tmp_path):
    orch = _eff_orch(tmp_path)
    assert orch._efficacy_register(
        [{"type": "alert_action"}, {"type": "allocation_recommendation"}],
        _perception(), cycle=1,
    ) == 0
    assert orch._efficacy_register(
        [{"type": "reallocate", "strategy": "grid"}], _perception(), cycle=1
    ) == 1


def test_unmeasurable_health_not_registered(tmp_path):
    orch = _eff_orch(tmp_path)
    # 健康度 N/A / 成交不足 min_health_sample(10) → 不可测，不登记
    assert orch._efficacy_register(
        [{"type": "reallocate", "strategy": "grid"}],
        _perception(grid=0.0, grid_grade="N/A", grid_trades=2), cycle=1,
    ) == 0
    assert orch._efficacy_register(
        [{"type": "reallocate", "strategy": "grid"}],
        _perception(grid=0.0, grid_trades=2), cycle=1,
    ) == 0
    assert orch._efficacy_register(
        [{"type": "allocation_auto_action"}],
        _perception(portfolio=0.0, trades=2), cycle=1,
    ) == 0


def test_legacy_poisoned_history_excluded_from_summary(tmp_path):
    orch = _eff_orch(tmp_path)
    _, history = orch._efficacy_state()
    for _ in range(231):
        history.append({
            "action_type": "alert_action", "metric": "portfolio_health",
            "baseline": 0.0, "current": 0.0, "verdict": "unchanged",
        })
    for _ in range(69):
        history.append({
            "action_type": "reallocate", "metric": "strategy_health",
            "strategy": "grid", "baseline": 0.0, "current": 0.0, "verdict": "unchanged",
        })
    summary = orch._efficacy_summary()
    assert summary["samples"] == 0
    assert summary["raw_samples"] == 300
    assert summary["unmeasurable"] == 300
    assert summary["alert"] is False
    assert orch._efficacy_growth_suppressed() is False


def test_unmeasurable_at_eval_drops_pending(tmp_path):
    orch = _eff_orch(tmp_path)
    assert orch._efficacy_register(
        [{"type": "reallocate", "strategy": "grid"}], _perception(grid=0.4), cycle=1
    ) == 1
    summary = orch._efficacy_evaluate(
        _perception(grid=0.0, grid_grade="N/A", grid_trades=2), cycle=3
    )
    assert summary["unmeasurable_this_cycle"] == 1
    assert summary["evaluated_this_cycle"] == 0
    assert summary["samples"] == 0
    assert summary["pending"] == 0
    assert summary["alert"] is False


def test_measurable_samples_still_trigger_low_efficacy_alert(tmp_path):
    orch = _eff_orch(tmp_path)
    for cycle in (1, 3, 5):
        orch._efficacy_register(
            [{"type": "reallocate", "strategy": "grid"}], _perception(grid=0.5), cycle=cycle
        )
        orch._efficacy_evaluate(_perception(grid=0.4), cycle=cycle + 2)
    summary = orch._efficacy_summary()
    assert summary["samples"] == 3
    assert summary["deteriorated"] == 3
    assert summary["alert"] is True


# ── 4. 利用率诊断口径 ────────────────────────────────────────────

def _util_host(**overrides):
    base = dict(
        utilization_low_threshold=0.10,
        _utilization_guard_enabled=True,
        _utilization_high_threshold=0.80,
        _utilization_trend_enabled=True,
        _utilization_trend_window=3,
        _utilization_history=deque(maxlen=3),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_diagnosis_prefers_utilization_snapshot_over_zero_used_margin():
    host = _util_host()
    alerts = []
    perception = {
        "equity": 279.47,
        "used_margin": 0.0,
        "capital_utilization": {"available": True, "current_utilization": 0.0043},
    }
    diagnose_capital_utilization(host, perception, 279.47, {}, None, alerts)
    low = [a for a in alerts if a["type"] == "low_capital_utilization"]
    assert len(low) == 1
    assert low[0]["utilization"] == pytest.approx(0.0043)
    assert "0.4%" in low[0]["message"]


def test_diagnosis_falls_back_when_snapshot_unavailable():
    host = _util_host()
    alerts = []
    perception = {
        "equity": 1000.0,
        "used_margin": 900.0,
        "capital_utilization": {"available": False, "current_utilization": 0.0},
    }
    diagnose_capital_utilization(host, perception, 1000.0, {}, None, alerts)
    high = [a for a in alerts if a["type"] == "high_capital_utilization"]
    assert len(high) == 1
    assert high[0]["utilization"] == pytest.approx(0.9)


def test_diagnosis_no_source_no_alert():
    host = _util_host()
    alerts = []
    diagnose_capital_utilization(host, {}, None, {}, None, alerts)
    assert alerts == []
