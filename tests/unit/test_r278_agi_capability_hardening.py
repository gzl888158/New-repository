"""r278 AGI 短板深化：目标权重仲裁、趋势去噪、实时 HHI、pending TTL 与告警降噪。"""
import asyncio
import json
import time
from collections import deque
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from core.restricted_execution_channel import RestrictedExecutionChannel
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
from orchestration.quant_agi_orchestrator._diagnostic_account_plugins import (
    diagnose_capital_utilization,
    diagnose_contribution_metrics,
)
from orchestration.scheduler._agi_orchestrator import AGIOrchestratorMixin
from risk.adaptive_controller import AdaptiveController


# ── 1. AGI 目标权重持久化/仲裁 ───────────────────────────────────

def _shift_ctrl():
    ctrl = AdaptiveController.__new__(AdaptiveController)
    ctrl.config = {"risk_budget": {"reallocation": {
        "max_shift_ratio": 0.15,
        "min_interval_sec": 0,
        "min_delta": 0.01,
        "new_strategy_grace_sec": 0,
    }}}
    ctrl._dynamic_allocations = {"grid": 0.40, "ema_trend": 0.60}
    ctrl._base_allocations = {"grid": 0.40, "ema_trend": 0.60}
    ctrl._allocation_history = []
    ctrl._is_strategy_enabled = lambda s: True
    return ctrl


class _Host(AGIOrchestratorMixin):
    def __init__(self, controller, config=None):
        self.config = config or {"agi_orchestrator": {"allocation_target_ttl_seconds": 600}}
        self.adaptive_controller = controller

    def _capital_reconciliation_failed(self) -> bool:
        return False


def test_ratchet_blocks_pullback_toward_dynamic_target():
    ctrl = _shift_ctrl()
    ctrl.set_agi_allocation_target("grid", 0.1, ttl_seconds=600)
    weights = {"grid": 0.48, "ema_trend": 0.52}
    changed = ctrl._apply_agi_allocation_ratchet(weights, ["grid", "ema_trend"])
    assert changed is True
    assert weights["grid"] == pytest.approx(0.40)
    assert weights["ema_trend"] == pytest.approx(0.60)


def test_ratchet_allows_movement_toward_target():
    ctrl = _shift_ctrl()
    ctrl.set_agi_allocation_target("grid", 0.1, ttl_seconds=600)
    weights = {"grid": 0.30, "ema_trend": 0.70}
    changed = ctrl._apply_agi_allocation_ratchet(weights, ["grid", "ema_trend"])
    assert changed is False
    assert weights["grid"] == pytest.approx(0.30)


def test_ratchet_floor_for_increase_target():
    ctrl = _shift_ctrl()
    ctrl.set_agi_allocation_target("grid", 0.8, ttl_seconds=600)
    weights = {"grid": 0.30, "ema_trend": 0.70}
    changed = ctrl._apply_agi_allocation_ratchet(weights, ["grid", "ema_trend"])
    assert changed is True
    assert weights["grid"] == pytest.approx(0.40)
    assert weights["ema_trend"] == pytest.approx(0.60)


def test_ratchet_ignores_expired_target():
    ctrl = _shift_ctrl()
    ctrl._agi_allocation_targets = {
        "grid": {"target": 0.1, "set_ts": time.time() - 900, "expires_ts": time.time() - 1}
    }
    assert ctrl.get_agi_allocation_targets() == {}
    weights = {"grid": 0.48, "ema_trend": 0.52}
    assert ctrl._apply_agi_allocation_ratchet(weights, ["grid", "ema_trend"]) is False
    assert weights["grid"] == pytest.approx(0.48)


def test_reallocate_deployer_registers_target_override():
    ctrl = _shift_ctrl()
    host = _Host(ctrl)
    result = asyncio.run(host._reallocate_deployer(
        {"strategy": "grid", "target_allocation": 0.1}
    ))
    assert result["deployed"] is True
    assert result["override_registered"] is True
    active = ctrl.get_agi_allocation_targets()
    assert active["grid"]["target"] == pytest.approx(0.1)
    assert active["grid"]["expires_ts"] > time.time()


def test_reallocate_deployer_refreshes_override_when_at_target():
    ctrl = _shift_ctrl()
    ctrl._dynamic_allocations = {"grid": 0.1, "ema_trend": 0.9}
    host = _Host(ctrl)
    result = asyncio.run(host._reallocate_deployer(
        {"strategy": "grid", "target_allocation": 0.1}
    ))
    assert result["deployed"] is False
    assert result["reason"] == "already_at_target"
    assert result["override_refreshed"] is True
    assert "grid" in ctrl.get_agi_allocation_targets()


def test_scheduler_allocation_weights_snapshot_filters_positive():
    ctrl = SimpleNamespace(get_allocations=lambda: {"grid": 0.4, "ema_trend": 0.6, "zero": 0.0})
    host = _Host(ctrl)
    snap = host._agi_allocation_weights_snapshot()
    assert snap["weights"] == {"grid": 0.4, "ema_trend": 0.6}
    assert snap["timestamp"]


# ── 2. utilization_rising 去噪 ───────────────────────────────────

def _util_host(**overrides):
    base = dict(
        utilization_low_threshold=0.10,
        _utilization_guard_enabled=True,
        _utilization_high_threshold=0.80,
        _utilization_trend_enabled=True,
        _utilization_trend_window=3,
        _utilization_trend_min_utilization=0.05,
        _utilization_trend_min_step=0.005,
        _utilization_history=deque(maxlen=3),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _feed_util(host, values):
    alerts = []
    for v in values:
        step = []
        perception = {"capital_utilization": {"available": True, "current_utilization": v}}
        diagnose_capital_utilization(host, perception, None, {}, None, step)
        alerts.extend(step)
    return alerts


def test_utilization_rising_ignores_micro_noise():
    host = _util_host()
    alerts = _feed_util(host, [0.0042, 0.0043, 0.0044])
    assert not [a for a in alerts if a["type"] == "utilization_rising"]


def test_utilization_rising_requires_min_step():
    host = _util_host()
    alerts = _feed_util(host, [0.20, 0.201, 0.202])
    assert not [a for a in alerts if a["type"] == "utilization_rising"]


def test_utilization_rising_fires_on_meaningful_rise():
    host = _util_host()
    alerts = _feed_util(host, [0.06, 0.07, 0.08])
    rising = [a for a in alerts if a["type"] == "utilization_rising"]
    assert len(rising) == 1
    assert rising[0]["utilization"] == pytest.approx(0.08)


def test_utilization_trend_guard_config_defaults_and_override():
    default_orch = QuantAGIOrchestrator(config={"agi_orchestrator": {}})
    assert default_orch._utilization_trend_min_utilization == pytest.approx(0.05)
    assert default_orch._utilization_trend_min_step == pytest.approx(0.005)
    custom = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "utilization_trend_guard": {
            "enabled": True, "min_utilization": 0.2, "min_step": 0.02,
        }
    }})
    assert custom._utilization_trend_min_utilization == pytest.approx(0.2)
    assert custom._utilization_trend_min_step == pytest.approx(0.02)


# ── 3. 实时 HHI 集中度 ───────────────────────────────────────────

def test_live_concentration_overrides_stale_snapshot():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {}})
    orch.set_allocation_weights_provider(lambda: {
        "weights": {"grid": 0.49, "ema_trend": 0.51},
        "timestamp": "2026-12-27T14:00:00",
    })
    contrib = {"concentration": 1.0}
    orch._apply_live_concentration(contrib)
    assert contrib["concentration"] == pytest.approx(0.5002, abs=1e-3)
    assert contrib["concentration_source"] == "live_allocations"
    assert contrib["concentration_timestamp"] == "2026-12-27T14:00:00"


def test_live_concentration_falls_back_without_provider():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {}})
    contrib = {"concentration": 0.9}
    orch._apply_live_concentration(contrib)
    assert contrib["concentration"] == pytest.approx(0.9)
    assert contrib["concentration_source"] == "contribution_snapshot"


def test_high_concentration_alert_carries_source_and_live_hhi_suppresses():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "concentration_high_threshold": 0.6,
    }})
    alerts = []
    diagnose_contribution_metrics(orch, {}, {
        "concentration": 0.8,
        "concentration_source": "live_allocations",
        "concentration_timestamp": "2026-12-27T14:00:00",
    }, alerts)
    high = [a for a in alerts if a["type"] == "high_concentration"]
    assert len(high) == 1
    assert high[0]["concentration_source"] == "live_allocations"

    alerts_live = []
    diagnose_contribution_metrics(orch, {}, {
        "concentration": 0.5002,
        "concentration_source": "live_allocations",
    }, alerts_live)
    assert not [a for a in alerts_live if a["type"] == "high_concentration"]


# ── 4. pending TTL + spot_overweight 降噪 ────────────────────────

def _channel_with_pending(tmp_path, items, ttl=3600.0):
    path = tmp_path / "agi_pending_actions.json"
    path.write_text(json.dumps(items), encoding="utf-8")
    return RestrictedExecutionChannel(
        pending_path=str(path),
        autonomous=True,
        always_require_confirmation=[],
        pending_ttl_seconds=ttl,
    )


def _pending_item(trace_id, ts, status="pending"):
    return {
        "trace_id": trace_id,
        "type": "reallocate",
        "cycle": 1,
        "timestamp": ts,
        "status": status,
        "action": {"type": "reallocate", "strategy": "spot_grid", "target_allocation": 0.1},
    }


def test_expire_stale_pending_marks_expired(tmp_path):
    old_ts = (datetime.now() - timedelta(hours=48)).isoformat()
    fresh_ts = datetime.now().isoformat()
    ch = _channel_with_pending(tmp_path, [
        _pending_item("old", old_ts),
        _pending_item("fresh", fresh_ts),
    ])
    result = ch.expire_stale_pending()
    assert result["expired"] == 1
    assert result["expired_trace_ids"] == ["old"]
    assert result["remaining_pending"] == 1
    assert [it["trace_id"] for it in ch.list_pending("pending")] == ["fresh"]
    expired = ch.list_pending("expired")
    assert len(expired) == 1 and expired[0]["expired_reason"].startswith("ttl_exceeded")
    assert ch.get_stats()["expired"] == 1
    assert ch.expire_stale_pending()["expired"] == 0


def test_expire_stale_pending_disabled_with_zero_ttl(tmp_path):
    old_ts = (datetime.now() - timedelta(hours=48)).isoformat()
    ch = _channel_with_pending(tmp_path, [_pending_item("old", old_ts)], ttl=0.0)
    assert ch.expire_stale_pending()["expired"] == 0
    assert len(ch.list_pending("pending")) == 1


def test_pending_summary_counts_only_pending(tmp_path):
    fresh_ts = datetime.now().isoformat()
    ch = _channel_with_pending(tmp_path, [
        _pending_item("p", fresh_ts, "pending"),
        _pending_item("c", fresh_ts, "confirmed"),
        _pending_item("r", fresh_ts, "rejected"),
    ])
    summary = ch.get_pending_summary()
    assert summary["count"] == 1
    assert summary["by_type"] == {"reallocate": 1}


def test_route_expires_stale_pending_before_routing(tmp_path):
    old_ts = (datetime.now() - timedelta(hours=48)).isoformat()
    ch = _channel_with_pending(tmp_path, [_pending_item("old", old_ts)], ttl=3600.0)
    asyncio.run(ch.route({
        "status": "ok",
        "cycle": 1,
        "decision_id": "d1",
        "actions": [],
    }))
    assert ch.list_pending("pending") == []
    assert len(ch.list_pending("expired")) == 1


def test_spot_overweight_downgraded_when_not_actionable():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "spot_hold_guard": {"enabled": True, "max_spot_currencies": 3},
    }})
    alerts = orch._diagnose({"spot_holdings": {"count": 74}})
    overweight = [a for a in alerts if a["type"] == "spot_overweight"]
    assert len(overweight) == 1
    assert overweight[0]["level"] == "info"
    assert overweight[0]["actionable"] is False

    alerts2 = orch._diagnose({
        "spot_holdings": {"count": 74},
        "orchestration_view": {"enabled_strategies": ["spot_grid"]},
    })
    overweight2 = [a for a in alerts2 if a["type"] == "spot_overweight"]
    assert len(overweight2) == 1
    assert overweight2[0]["level"] == "warning"
    assert overweight2[0]["actionable"] is True
