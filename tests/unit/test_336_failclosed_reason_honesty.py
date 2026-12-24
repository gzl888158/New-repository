"""台账#336 措辞诚实化改前红证：fail-closed 兜底与真测值在武装原因里同形。

实盘形状（11-25 04:38:59，data/kill_switch_state.json）：
reason = "realtime_risk risk_margin value=1.0000 threshold=0.7000 level=emergency"
读起来像「测得保证金率＝100%」，实际是 risk_monitor.py:642-658 的账户数据不可达
fail-closed 分支（score=1.0 而 value=0.0，details.unknown=True）。:835 又把
event.value=score.score 抄成 1.0，于是「未知」在整条运营者可见链路上彻底消失，
只能靠翻代码才知道这不是真饱和。本批不改阈值、不改武装行为，只改措辞与 provenance。
"""
import os
import sys
import time
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from core.risk_event_details import ledger_details  # noqa: E402
from core.risk_mitigation import RiskMitigationMixin  # noqa: E402
from core.risk_monitor import (RealTimeRiskMonitor, RiskAlertLevel,  # noqa: E402
                               RiskDimension, RiskEvent, RiskScore)


def _unknown_margin_score():
    """复现账户不可达时的保证金分：score 饱和、value 未知、details 带 unknown。"""
    mon = RealTimeRiskMonitor.__new__(RealTimeRiskMonitor)
    mon._get_margin_ratio = lambda: None
    mon._calculate_total_margin = lambda: 0.0
    mon._thresholds = {RiskDimension.MARGIN: {"critical": 0.7}}
    return mon, mon._check_margin_risk()


def _alert_event(mon, score):
    mon._last_alert_time = {}
    mon._alert_cooldown = 0
    mon._active_alerts = {}
    mon._alert_history = []
    mon._max_alert_history = 10
    mon._mitigation_actions = {"emergency": "emergency_stop"}
    mon._alert_callbacks = []
    mon._auto_mitigation_enabled = False
    mon._save_risk_event = lambda event: None
    import asyncio
    asyncio.run(mon._handle_risk_alert(RiskDimension.MARGIN, score))
    assert mon._alert_history, "判据不可用：告警事件未生成"
    return mon._alert_history[-1]


def test_unknown_marker_reaches_the_event_details():
    """先证「数据本来在」：details 里有 unknown，后面的措辞丢失才算缺陷（#163/#244 已铺）。"""
    mon, score = _unknown_margin_score()
    assert score.details.get("unknown") is True
    event = _alert_event(mon, score)
    assert ledger_details(score.details).get("unknown") is True
    assert event.details.get("unknown") is True


def test_alert_message_distinguishes_unmeasured_from_saturated():
    """告警文案必须让读者一眼看出 1.0000 是兜底，不是测量结果。"""
    mon, score = _unknown_margin_score()
    event = _alert_event(mon, score)
    assert event.value == pytest.approx(1.0), "兜底分值变了（本批只改措辞，不改判据）"
    assert "未知" in event.message or "unknown" in event.message.lower(), (
        f"文案仍印 {event.message!r}，与真饱和不可区分（#336 未修）")


class _StubMitigator(RiskMitigationMixin):
    def __init__(self, gate):
        self._emergency_stop_target = "kill_switch"
        self._risk_gate = gate
        self._emergency_stop_hits = {}
        self._emergency_stop_last_hit_at = {}
        self._emergency_stop_min_hits = 1
        self._emergency_stop_window = 600
        self._position_manager = None

    def _reset_emergency_hits(self, dim_key):
        self._emergency_stop_hits[dim_key] = 0


def _unknown_event():
    return RiskEvent(
        event_id="risk_margin_1", event_type="risk_margin",
        level=RiskAlertLevel.EMERGENCY, dimension=RiskDimension.MARGIN,
        message="margin risk: 100.00% (threshold: 70.00%)",
        value=1.0, threshold=0.7, timestamp=time.time(),
        details={"margin_ratio": None, "unknown": True, "total_margin": 0.0},
    )


def test_unknown_margin_uses_transient_guard_not_latching_kill_switch():
    """r251：UNKNOWN 仍诚实告警，但改走可自动恢复的临时禁新开仓，不再武装需令牌的 L0。"""
    gate = MagicMock()
    gate.is_kill_switch_enabled.return_value = False
    stub = _StubMitigator(gate)
    import asyncio
    result = asyncio.run(stub._mitigate_emergency_stop(_unknown_event(), "margin"))
    assert result == "transient_block:margin_unknown"
    gate.enable_kill_switch.assert_not_called()
    gate.note_margin_observation.assert_called_once()
    call = gate.note_margin_observation.call_args.kwargs
    assert call["measured"] is False
    assert "unknown" in call["reason"].lower() or "保证金" in call["reason"]
