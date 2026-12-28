from collections import deque

from orchestration.quant_agi_orchestrator._action_efficacy import ActionEfficacyMixin
from orchestration.quant_agi_orchestrator._r292_action_start_closure import (
    annotate_pending_execution,
    closure_alerts,
    is_not_started_item,
    summarize_action_start,
    summarize_cycle_closure,
)


def test_annotate_pending_matches_decision_and_type_order():
    pending = [
        {"decision_id": "dec-1", "action_type": "reallocate"},
        {"decision_id": "dec-1", "action_type": "reallocate"},
        {"decision_id": "dec-2", "action_type": "reallocate"},
    ]
    results = [
        {"type": "reallocate", "status": "deployed"},
        {"type": "reallocate", "status": "rejected"},
    ]
    assert annotate_pending_execution(pending, "dec-1", results) == 2
    assert [p.get("execution_status") for p in pending] == ["deployed", "rejected", None]
    # 已回写不重复覆盖
    assert annotate_pending_execution(pending, "dec-1", results) == 0
    assert is_not_started_item(pending[1]) is True
    assert is_not_started_item(pending[0]) is False


def test_summarize_cycle_closure_excludes_notifications():
    actions = [{"type": "reallocate"}, {"type": "alert_action"}]
    result = {
        "action_results": [
            {"type": "reallocate", "status": "deployed"},
            {"type": "alert_action", "status": "notified"},
            {"type": "reallocate", "status": "skipped", "reason": "risk_reduce_priority"},
        ]
    }
    out = summarize_cycle_closure(actions, result)
    assert out["generated"] == 2
    assert out["executable"] == 2
    assert out["deployed"] == 1 and out["skipped"] == 1 and out["notified"] == 1
    assert out["start_rate"] == 0.5
    assert out["reject_reasons"] == {"risk_reduce_priority": 1}


def test_summarize_action_start_alert_threshold():
    items = [
        {"action_type": "reallocate", "execution_status": "rejected"},
        {"action_type": "reallocate", "execution_status": "skipped"},
        {"action_type": "reallocate", "execution_status": "rejected"},
    ]
    out = summarize_action_start(items)
    assert out["samples"] == 3 and out["start_rate"] == 0.0 and out["alert"] is True
    assert out["alert_level"] == "critical"
    assert out["by_action_type"]["reallocate"]["start_rate"] == 0.0

    ok = summarize_action_start([
        {"action_type": "reallocate", "execution_status": "deployed"},
        {"action_type": "reallocate", "execution_status": "deployed"},
        {"action_type": "reallocate", "execution_status": "rejected"},
    ])
    assert ok["start_rate"] == 0.6667 and ok["alert"] is False


class _DummyEfficacy(ActionEfficacyMixin):
    def __init__(self):
        self.config = {"agi_orchestrator": {"action_efficacy": {"enabled": True}}}
        self.min_health_sample = 5
        self._efficacy_pending = deque(maxlen=50)
        self._efficacy_history = deque(maxlen=50)


def test_rejected_action_is_not_counted_as_effect_sample():
    host = _DummyEfficacy()
    perception = {"contribution": {"overall_health_grade": "N/A", "total_trades": 0,
                                   "overall_health_score": 0.0},
                  "proxy_feedback": {"available": True, "score": 0.5,
                                     "components": {"weight_tracking": 0.8}}}
    actions = [{"type": "reallocate", "strategy": "grid"}]
    assert host._efficacy_register(actions, perception, cycle=1, decision_id="dec-1") == 1
    annotate_pending_execution(host._efficacy_pending, "dec-1",
                               [{"type": "reallocate", "status": "rejected"}])
    summary = host._efficacy_evaluate(perception, cycle=4)
    assert summary["samples"] == 0
    assert summary["not_started_this_cycle"] == 1
    assert host._efficacy_history[-1]["verdict"] == "not_started"
    assert summary["execution_closure"]["samples"] == 1
    assert summary["execution_closure"]["start_rate"] == 0.0


def test_closure_alert_projection():
    assert closure_alerts({}) == []
    alerts = closure_alerts({"execution_closure": {
        "alert": True, "alert_level": "warning", "samples": 3,
        "start_rate": 0.33, "deployed": 1, "rejected": 2, "skipped": 0,
        "message": "动作执行起效率偏低 33%",
    }})
    assert alerts and alerts[0]["type"] == "action_start_inefficiency"
    assert alerts[0]["level"] == "warning"
