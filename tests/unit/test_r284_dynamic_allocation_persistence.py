"""r284 动态权重与 AGI 目标跨重启持久化恢复。"""
import json
from datetime import datetime, timedelta

import pytest

from risk.adaptive_controller import AdaptiveController


def _ctrl(tmp_path, enabled=True, ttl=3600.0):
    ctrl = AdaptiveController.__new__(AdaptiveController)
    path = tmp_path / "alloc.json"
    ctrl.config = {"capital_management": {"allocation_state": {
        "enabled": enabled, "state_path": str(path), "ttl_seconds": ttl,
    }}}
    ctrl._base_allocations = {"grid": 0.5, "ema_trend": 0.5}
    ctrl._dynamic_allocations = {"grid": 0.5, "ema_trend": 0.5}
    ctrl._is_strategy_enabled = lambda s: True
    ctrl._agi_allocation_targets = {}
    ctrl._dynamic_allocation_persist_enabled = enabled
    ctrl._dynamic_allocation_state_path = str(path)
    ctrl._dynamic_allocation_state_ttl_seconds = ttl
    return ctrl


def test_dynamic_allocations_and_agi_target_round_trip(tmp_path):
    ctrl = _ctrl(tmp_path)
    ctrl._dynamic_allocations = {"grid": 0.1056, "ema_trend": 0.8944}
    ctrl.set_agi_allocation_target("grid", 0.1, ttl_seconds=1800)
    path = tmp_path / "alloc.json"
    assert path.exists()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["weights"]["grid"] == pytest.approx(0.1056)
    assert payload["agi_targets"]["grid"]["target"] == pytest.approx(0.1)

    restored = _ctrl(tmp_path)
    assert restored._load_dynamic_allocations_state() is True
    assert restored._dynamic_allocations["grid"] == pytest.approx(0.1056)
    assert restored._dynamic_allocations["ema_trend"] == pytest.approx(0.8944)
    targets = restored.get_agi_allocation_targets()
    assert targets["grid"]["target"] == pytest.approx(0.1)


def test_persistence_disabled_does_not_write_or_load(tmp_path):
    ctrl = _ctrl(tmp_path, enabled=False)
    ctrl._dynamic_allocations = {"grid": 0.1, "ema_trend": 0.9}
    ctrl.set_agi_allocation_target("grid", 0.1, ttl_seconds=1800)
    assert not (tmp_path / "alloc.json").exists()
    assert ctrl._load_dynamic_allocations_state() is False


def test_expired_state_ignored_and_falls_back_to_base(tmp_path):
    ctrl = _ctrl(tmp_path)
    ctrl._dynamic_allocations = {"grid": 0.1056, "ema_trend": 0.8944}
    ctrl._persist_dynamic_allocations()
    path = tmp_path / "alloc.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["updated_at"] = (
        datetime.now() - timedelta(seconds=7200)).isoformat()
    path.write_text(json.dumps(payload), encoding="utf-8")

    fresh = _ctrl(tmp_path)
    assert fresh._load_dynamic_allocations_state() is False
    assert fresh._dynamic_allocations == {"grid": 0.5, "ema_trend": 0.5}


def test_strategy_set_mismatch_ignored(tmp_path):
    ctrl = _ctrl(tmp_path)
    ctrl._persist_dynamic_allocations()
    path = tmp_path / "alloc.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["weights"] = {"grid": 0.1}
    path.write_text(json.dumps(payload), encoding="utf-8")

    fresh = _ctrl(tmp_path)
    assert fresh._load_dynamic_allocations_state() is False
    assert fresh._dynamic_allocations == {"grid": 0.5, "ema_trend": 0.5}


def test_auto_mode_strategy_restored_even_if_runtime_disabled(tmp_path):
    ctrl = _ctrl(tmp_path)
    ctrl._dynamic_allocations = {"grid": 0.1056, "ema_trend": 0.8944}
    ctrl._persist_dynamic_allocations()
    fresh = _ctrl(tmp_path)
    # 模拟 grid enabled="auto" 且 intelligent_agent 尚未注入 → _is_strategy_enabled 为 False
    fresh._is_strategy_enabled = lambda s: s == "ema_trend"
    assert fresh._load_dynamic_allocations_state() is True
    assert fresh._dynamic_allocations["grid"] == pytest.approx(0.1056)
    assert fresh._dynamic_allocations["ema_trend"] == pytest.approx(0.8944)


def test_expired_agi_target_not_restored(tmp_path):
    ctrl = _ctrl(tmp_path)
    ctrl._dynamic_allocations = {"grid": 0.1056, "ema_trend": 0.8944}
    ctrl._persist_dynamic_allocations()
    path = tmp_path / "alloc.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["agi_targets"] = {"grid": {
        "target": 0.1, "set_ts": 1.0, "expires_ts": 2.0, "source": "agi_reallocate",
    }}
    path.write_text(json.dumps(payload), encoding="utf-8")

    fresh = _ctrl(tmp_path)
    assert fresh._load_dynamic_allocations_state() is True
    assert fresh._dynamic_allocations["grid"] == pytest.approx(0.1056)
    assert fresh.get_agi_allocation_targets() == {}
