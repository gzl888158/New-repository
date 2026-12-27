"""AGI 动作效果闭环（credit assignment）单元测试。"""
import json

import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


def _make_orch(tmp_path, **efficacy_cfg):
    cfg = {
        "enabled": True,
        "eval_window_cycles": 2,
        "tolerance": 0.05,
        "min_samples": 2,
        "low_efficacy_threshold": 0.3,
    }
    cfg.update(efficacy_cfg)
    return QuantAGIOrchestrator(
        config={
            "agi_orchestrator": {
                "state_path": str(tmp_path / "state.json"),
                "action_efficacy": cfg,
            }
        }
    )


def _perception(portfolio_health, strategy_health=None):
    strategies = {}
    if strategy_health is not None:
        strategies["grid"] = {"health_score": strategy_health}
    return {
        "equity": 100.0,
        "contribution": {
            "overall_health_score": portfolio_health,
            "strategies": strategies,
        },
    }


def test_target_metric_selection():
    # 静态方法可直接用类调用
    metric, strategy = QuantAGIOrchestrator._efficacy_target_metric(
        {"type": "reallocate", "strategy": "grid"}
    )
    assert (metric, strategy) == ("strategy_health", "grid")
    assert QuantAGIOrchestrator._efficacy_target_metric({"type": "alert_action"}) == (
        "portfolio_health",
        None,
    )


def test_metric_value_extraction(tmp_path):
    orch = _make_orch(tmp_path)
    perception = _perception(0.6, 0.45)
    assert orch._efficacy_metric_value(perception, "portfolio_health") == pytest.approx(0.6)
    assert orch._efficacy_metric_value(perception, "strategy_health", "grid") == pytest.approx(0.45)
    assert orch._efficacy_metric_value(perception, "strategy_health", "missing") is None
    assert orch._efficacy_metric_value(perception, "equity") == pytest.approx(100.0)


def test_classify_thresholds():
    classify = QuantAGIOrchestrator._efficacy_classify
    assert classify(0.5, 0.6, 0.05) == "improved"
    assert classify(0.5, 0.4, 0.05) == "deteriorated"
    assert classify(0.5, 0.51, 0.05) == "unchanged"
    assert classify(0.0, 0.1, 0.05) == "improved"


def test_register_and_defer_evaluation(tmp_path):
    orch = _make_orch(tmp_path)
    actions = [
        {"type": "reallocate", "strategy": "grid", "action": "increase"},
        {"type": "alert_action", "detail": "risk guard"},
    ]
    # r277: 纯通知 alert_action 不入效果样本，仅登记可执行动作
    registered = orch._efficacy_register(actions, _perception(0.5, 0.4), cycle=1, decision_id="d1")
    assert registered == 1

    # 窗口未到：不评估
    summary = orch._efficacy_evaluate(_perception(0.6, 0.5), cycle=2)
    assert summary["evaluated_this_cycle"] == 0
    assert summary["samples"] == 0
    assert summary["pending"] == 1

    # 到期：可测样本改善（grid 0.4→0.5）
    summary = orch._efficacy_evaluate(_perception(0.6, 0.5), cycle=3)
    assert summary["evaluated_this_cycle"] == 1
    assert summary["samples"] == 1
    assert summary["improved"] == 1
    assert summary["improvement_rate"] == 1.0
    assert summary["pending"] == 0


def test_low_efficacy_alert(tmp_path):
    orch = _make_orch(tmp_path)
    for cycle in (1, 3, 5):
        orch._efficacy_register(
            [{"type": "reallocate", "strategy": "grid"}], _perception(0.5, 0.5), cycle=cycle
        )
        orch._efficacy_evaluate(_perception(0.4, 0.4), cycle=cycle + 2)
    summary = orch._efficacy_summary()
    assert summary["samples"] == 3
    assert summary["deteriorated"] == 3
    assert summary["alert"] is True
    assert summary["alert_level"] == "critical"


def test_efficacy_queue_survives_restart(tmp_path):
    """pending/history 必须随学习状态落盘并在重启后恢复，否则重启会清空评估窗口。"""
    state_path = tmp_path / "state.json"
    o1 = _make_orch(tmp_path)
    o1._efficacy_register([{"type": "reallocate", "strategy": "grid"}], _perception(0.5, 0.4), 1, "d1")
    payload = o1._serialize_learning_state()
    assert len(payload["efficacy_pending"]) == 1
    state_path.write_text(json.dumps({"learning_state": payload}), encoding="utf-8")

    o2 = _make_orch(tmp_path)
    pending, _ = o2._efficacy_state()
    assert len(pending) == 1 and pending[0]["metric"] == "strategy_health"
    summary = o2._efficacy_evaluate(_perception(0.6, 0.5), cycle=3)
    assert summary["samples"] == 1 and summary["improved"] == 1

    # 评估历史同样跨重启续用
    state_path.write_text(
        json.dumps({"learning_state": o2._serialize_learning_state()}), encoding="utf-8"
    )
    o3 = _make_orch(tmp_path)
    assert o3._efficacy_summary()["samples"] == 1


def test_disabled_short_circuits(tmp_path):
    orch = _make_orch(tmp_path, enabled=False)
    assert orch._efficacy_register(
        [{"type": "reallocate", "strategy": "grid"}], _perception(0.5, 0.4), cycle=1
    ) == 0
    assert orch._efficacy_evaluate(_perception(0.5), cycle=9) == {}


def test_missing_metric_skips_registration(tmp_path):
    orch = _make_orch(tmp_path)
    assert orch._efficacy_register(
        [{"type": "reallocate", "strategy": "grid"}], {}, cycle=1
    ) == 0


def test_diagnosis_emits_action_inefficacy_alert(tmp_path, monkeypatch):
    orch = _make_orch(tmp_path)
    monkeypatch.setattr(orch, "_efficacy_evaluate", lambda perception, cycle: {
        "alert": True,
        "alert_level": "warning",
        "samples": 5,
        "improvement_rate": 0.0,
        "message": "动作起效率偏低 0%",
    })
    alerts = orch._diagnose(_perception(0.5))
    matched = [a for a in alerts if a.get("type") == "action_inefficacy"]
    assert matched and matched[0]["level"] == "warning"
    assert matched[0]["samples"] == 5
