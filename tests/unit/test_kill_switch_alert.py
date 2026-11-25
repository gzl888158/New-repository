"""KillSwitch 变更告警必须真的送达（#101）。

实盘 2026-11-17 09:45:56 运维经控制通道启用 KillSwitch，交易日志里只有：
`KillSwitch alert delivery failed: AlertManager.send_risk_alert() got an unexpected
keyword argument 'severity'`。旧写法既传了不存在的形参，又把协程当同步函数调，
「所有开仓已暂停」这一资金安全事件对运营者完全静默——出事后没人知道栈停了还是闸关了。
回调本身 fail-safe：告警链路坏掉绝不许影响开关动作。
"""

import asyncio

from orchestration.scheduler._agi_orchestrator import AGIOrchestratorMixin


class _RecordingAlertManager:
    """只记录收到的告警，签名与真实 AlertManager.send_alert 对齐。"""

    def __init__(self):
        self.calls = []

    async def send_alert(self, alert_type, message, severity="INFO", symbol="", metadata=None):
        self.calls.append({"alert_type": alert_type, "message": message,
                           "severity": severity, "metadata": metadata})


class _BrokenAlertManager:
    """同步就炸（旧代码的 TypeError 形态），开关流程不许被带倒。"""

    def __init__(self):
        self.attempts = 0

    def send_alert(self, *args, **kwargs):
        self.attempts += 1
        raise RuntimeError("channel down")


def _host(alert_manager=None):
    host = AGIOrchestratorMixin.__new__(AGIOrchestratorMixin)
    host.alert_manager = alert_manager
    return host


async def test_enable_is_delivered_as_critical():
    host = _host(_RecordingAlertManager())
    host._on_kill_switch_change("enable", "外部自愈未授权拉起实盘", "ops_agent")
    await asyncio.sleep(0)
    calls = host.alert_manager.calls
    assert len(calls) == 1, "KillSwitch 启用告警从未送达运营者"
    assert calls[0]["alert_type"] == "kill_switch_enabled"
    assert calls[0]["severity"] == "CRITICAL"
    assert "外部自愈未授权拉起实盘" in calls[0]["message"]
    assert calls[0]["metadata"] == {"reason": "外部自愈未授权拉起实盘", "by": "ops_agent"}


async def test_disable_is_delivered_as_critical():
    """#356：解除是**削弱安全**的动作，从前只发 INFO ⇒ 13:09:15 那次人为解除在告警面上没发生。

    本条是 r80 的改前红证落点：装载版本（r67–r78）里这条断言为 `severity == "INFO"` 且绿，
    说明「INFO」是既有契约而不是偶然；本轮把它翻成 CRITICAL，并要求文案直说开仓恢复。
    """
    host = _host(_RecordingAlertManager())
    host._on_kill_switch_change("disable", "人工确认恢复交易", "owner")
    await asyncio.sleep(0)
    assert len(host.alert_manager.calls) == 1
    assert host.alert_manager.calls[0]["alert_type"] == "kill_switch_disabled"
    assert host.alert_manager.calls[0]["severity"] == "CRITICAL", \
        "解除 KillSwitch 仍是 INFO ⇒ 高危削弱安全的动作在投递面上隐身（#356 未修）"
    assert "开仓恢复" in host.alert_manager.calls[0]["message"]


async def test_unknown_action_is_not_silently_alerted():
    host = _host(_RecordingAlertManager())
    host._on_kill_switch_change("restart", "", "")
    await asyncio.sleep(0)
    assert host.alert_manager.calls[0]["alert_type"] == "kill_switch_disabled", \
        "非 enable 动作不得伪报成「已启用」"


def test_missing_alert_manager_does_not_raise():
    host = _host(None)
    host._on_kill_switch_change("enable", "r", "b")


def test_broken_alert_channel_is_swallowed():
    host = _host(_BrokenAlertManager())
    host._on_kill_switch_change("enable", "r", "b")
    assert host.alert_manager.attempts == 1, "开关流程不得被告警链路带倒"


def test_alert_is_dropped_not_hung_when_no_loop_running():
    """同步上下文（无事件循环）里只许记 ALERT_DROPPED，绝不许抛进开关流程。"""
    host = _host(_RecordingAlertManager())
    host._on_kill_switch_change("enable", "r", "b")
    assert host.alert_manager.calls == []
