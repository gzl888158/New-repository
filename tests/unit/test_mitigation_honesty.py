"""自动缓解链的「回执诚实性」契约（#126）。

实盘 `data/risk_events.jsonl` 统计（2026-11-19 只读取证）：

    ('emergency_stop', 'executed')   5251 条
    ('reduce_position', 'executed')  2191 条

这 7442 条断言「已执行紧急停止/已减仓」的记录，**没有一条真的动过**：

- `_mitigate_reduce_position` 只打印 `Reducing worst position: ...`，从不下单；
- 另外四类缓解（pause_strategy/pause_all/drain_position/emergency_stop）全部依赖
  `session_manager`，而生产装配 `orchestration/scheduler/_config_builder.py:743` 的
  `inject_dependencies(...)` **从未传 session_manager**，`if self._session_manager:` 恒假
  ⇒ 静默空转；
- 旧实现在分派前无条件把 `result` 预置成 `"executed"`，分支里没人改它 ⇒ 空转也记 executed。

危害方向与「越权」相反但同级：**假回执给运维虚假安全感**——看板 `get_active_alerts` /
`get_alert_history` / `_save_risk_event` 三处都导出这个字段，读的人据此认为 emergency 已被
处置，而实际防线只有 global_risk 熔断与巡检闸门。所以本轮只做**诚实化**（把没做的事记成没做
的事并告警），**不接线**任何下单/停栈动作——那会改变实盘行为（今日 144 次 emergency 触发，
真接就是每小时被上限掐着的反复停栈），属须签字的护栏变更。

改前必红由 `test_legacy_dispatch_recorded_the_no_op_as_executed` 复刻旧实现来钉。

────────────────────────────────────────────────────────────────────────
【第34轮 / #126-b 的口径更新】接线的前置条件（#153 名义敞口、#154 可证伪 correlation）
已经满足，emergency_stop 与 reduce_position 两类**已接真动作**，本文件里钉这两类的断言
随之更新（接线目标与不接 TradingSessionManager 的理由见
`tests/unit/test_mitigation_wiring_126b.py` 模块文档）：

- EMERGENCY_STOP → `risk_gate.enable_kill_switch()`：回执 `executed:kill_switch_frozen`
  / `noop:already_frozen` / `deferred:debounce_*` / `skipped:no_pause_target`，
  **不再**是 `skipped:no_session_manager`，也**永远不**调 session_manager；
- REDUCE_POSITION → `global_risk.reduce_position_for_mitigation()`：缺目标时回执
  `skipped:no_reduce_target`（旧的 `no_op:not_wired` 已随接线消失）。**但生产默认不上膛**
  （`reduce_position_enabled: false`，实盘频次取证见 test_mitigation_wiring_126b 模块文档），
  未上膛时回执 `skipped:reduce_disabled`——两种都不得记 executed。

本文件仍然有效的部分：PAUSE_STRATEGY / PAUSE_ALL / DRAIN_POSITION 这三类**依旧**空转
（#164 未结案前不得注入 session_manager），以及「没做成就不许记 executed」的诚实性契约。
"""

import json
import os

import pytest
from unittest.mock import AsyncMock

from core.risk_monitor import (
    MitigationAction,
    RealTimeRiskMonitor,
    RiskAlertLevel,
    RiskEvent,
    _SESSION_BOUND_MITIGATIONS,
)

# #126-b 之后仍依赖 session_manager、在生产结构性空转的三类
ALL_SESSION_BOUND = (
    MitigationAction.PAUSE_STRATEGY,
    MitigationAction.PAUSE_ALL,
    MitigationAction.DRAIN_POSITION,
)

# 已接线的两类不得再被记成「会话绑定空转」
WIRED_MITIGATIONS = (
    MitigationAction.EMERGENCY_STOP,
    MitigationAction.REDUCE_POSITION,
)


def test_session_bound_set_no_longer_claims_the_wired_mitigations():
    """#126-b：emergency_stop 已改接 L0 KillSwitch，不再挂在会话层上。"""
    assert MitigationAction.EMERGENCY_STOP not in _SESSION_BOUND_MITIGATIONS
    assert set(ALL_SESSION_BOUND) == set(_SESSION_BOUND_MITIGATIONS)


@pytest.fixture
def monitor(tmp_path):
    """默认配置 + 持久化指向临时目录：绝不写实盘 data/risk_events.jsonl。

    冷却/小时上限清零：否则同一 monitor 上的第二次调用会在 `Mitigation cooldown active`
    处提前 return，`mitigation_result` 停在空串，断言就变成因错误理由通过。
    """
    mon = RealTimeRiskMonitor({"system": {"data_dir": str(tmp_path / "data")}})
    mon._mitigation_cooldown = 0.0
    mon._max_mitigations_per_hour = 10 ** 6
    return mon


def _event(action: MitigationAction) -> RiskEvent:
    return RiskEvent(event_id="evt-1", event_type="risk_direction",
                     level=RiskAlertLevel.EMERGENCY, mitigation=action,
                     message="direction risk: 100.00%")


# ── 生产形态：依赖缺失时必须留痕，不许记 executed ──────────────────────────

def test_production_wiring_does_not_inject_session_manager():
    """装配事实钉死：生产 inject_dependencies 没传 session_manager，四类缓解结构性空转。

    这条是本轮结论的前提。若将来真的注入了，本测试转红，提醒同步重审 #126 的接线决策。
    """
    src = open(os.path.join("orchestration", "scheduler", "_config_builder.py"),
               encoding="utf-8").read()
    block = src.split("self.risk_monitor.inject_dependencies(")[1].split(")")[0]
    assert "session_manager" not in block


@pytest.mark.parametrize("action", ALL_SESSION_BOUND)
async def test_session_bound_mitigation_is_not_recorded_as_executed(monitor, action):
    assert monitor._session_manager is None
    event = _event(action)
    await monitor._execute_mitigation(event)
    assert event.mitigation_result != "executed"
    assert event.mitigation_result == "skipped:no_session_manager"
    assert monitor.get_mitigation_history()[0]["result"] == "skipped:no_session_manager"


async def test_reduce_position_mitigation_admits_it_did_not_trade(monitor):
    """没有减仓目标时不许记 executed。

    #126-b 之前这里是 `no_op:not_wired`（根本没接线）；接线之后缺 global_risk
    仍必须留痕，只是换了个更准确的说法。生产默认 reduce_position_enabled=false，
    所以这里显式上膛来走「缺目标」分支（未上膛的诚实性由下一个测试钉）。
    """
    monitor._reduce_position_enabled = True
    monitor._position_manager = AsyncMock()
    event = _event(MitigationAction.REDUCE_POSITION)
    await monitor._execute_mitigation(event)
    assert event.mitigation_result == "skipped:no_reduce_target"
    assert event.mitigation_result != "executed"


async def test_disarmed_reduce_position_is_also_honest(monitor):
    """未上膛（生产默认）同样不许记 executed：回执要说「配置关着」而不是「已处置」。"""
    monitor._position_manager = AsyncMock()
    assert monitor._reduce_position_enabled is False, "缺配置必须默认不上膛"
    event = _event(MitigationAction.REDUCE_POSITION)
    await monitor._execute_mitigation(event)
    assert event.mitigation_result == "skipped:reduce_disabled"


@pytest.mark.parametrize("action", ALL_SESSION_BOUND)
async def test_no_op_mitigations_emit_a_warning(monitor, action):
    """空转必须落 WARNING：只写账本不吭声，运维照样看不见。"""
    from loguru import logger

    captured = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        await monitor._execute_mitigation(_event(action))
    finally:
        logger.remove(sink_id)
    text = "".join(captured)
    assert "Mitigation NOT executed" in text


@pytest.mark.parametrize("action", ALL_SESSION_BOUND)
async def test_persisted_risk_event_does_not_claim_executed(monitor, action):
    """落盘账本（看板/审计的输入）里也不许出现假 executed。"""
    event = _event(action)
    await monitor._execute_mitigation(event)
    monitor._save_risk_event(event)
    with open(monitor._risk_log_file, encoding="utf-8") as fh:
        saved = [json.loads(line) for line in fh if line.strip()]
    assert saved[-1]["mitigation"] == action.value
    assert saved[-1]["mitigation_result"] == "skipped:no_session_manager"


@pytest.mark.parametrize("action", ALL_SESSION_BOUND)
async def test_active_alerts_view_reports_the_skip(monitor, action):
    """看板口径（get_active_alerts / get_alert_history）与账本同源。"""
    event = _event(action)
    monitor._active_alerts["direction"] = event
    await monitor._execute_mitigation(event)
    assert monitor.get_active_alerts()[0]["mitigation_result"] == "skipped:no_session_manager"


# ── 反向：真接了 session_manager 就必须真的执行（不许把修复做成永久空转）────

_EXPECTED_CALL = {
    MitigationAction.PAUSE_STRATEGY: "pause_session",
    MitigationAction.PAUSE_ALL: "pause_session",
    MitigationAction.DRAIN_POSITION: "close_session",
}


@pytest.mark.parametrize("action", ALL_SESSION_BOUND)
async def test_with_injected_session_manager_it_really_executes(tmp_path, action):
    """反向钉：真注入了就必须真的调用并把回执记成 executed——修复不能做成永久空转。"""
    session_manager = AsyncMock()
    monitor = RealTimeRiskMonitor({"system": {"data_dir": str(tmp_path / "d")}})
    monitor.inject_dependencies(session_manager=session_manager)

    event = _event(action)
    await monitor._execute_mitigation(event)

    assert event.mitigation_result == "executed"
    assert getattr(session_manager, _EXPECTED_CALL[action]).await_count == 1


@pytest.mark.parametrize("action", ALL_SESSION_BOUND)
async def test_real_execution_leaves_a_dispatch_log(tmp_path, action):
    """真派发必须有派发痕迹：删掉装饰性日志不能把执行路径的可见性一起删没。"""
    from loguru import logger

    captured = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), level="INFO")
    monitor = RealTimeRiskMonitor({"system": {"data_dir": str(tmp_path / "d")}})
    monitor.inject_dependencies(session_manager=AsyncMock())
    try:
        await monitor._execute_mitigation(_event(action))
    finally:
        logger.remove(sink_id)
    text = "".join(captured)
    assert "Mitigation dispatch:" in text
    assert "Mitigation NOT" not in text


async def test_no_op_path_emits_no_dispatch_log(monitor):
    """反向钉：没下单就不许留派发日志，否则又回到装饰性日志冒充处置。"""
    from loguru import logger

    captured = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), level="INFO")
    try:
        await monitor._execute_mitigation(_event(MitigationAction.REDUCE_POSITION))
    finally:
        logger.remove(sink_id)
    assert "Mitigation dispatch:" not in "".join(captured)


async def test_notify_stays_notify_only(monitor):
    event = _event(MitigationAction.NOTIFY)
    await monitor._execute_mitigation(event)
    assert event.mitigation_result == "notified_only"


@pytest.mark.parametrize("action", ALL_SESSION_BOUND)
async def test_mitigation_failure_still_reports_failed(tmp_path, action):
    """异常路径不被本轮改动吞掉：仍记 failed: ...（#126-b 后 emergency 不再走会话层）。"""
    session_manager = AsyncMock()
    getattr(session_manager, _EXPECTED_CALL[action]).side_effect = RuntimeError("boom")
    monitor = RealTimeRiskMonitor({"system": {"data_dir": str(tmp_path / "d")}})
    monitor._mitigation_cooldown = 0.0
    monitor.inject_dependencies(session_manager=session_manager)
    event = _event(action)
    await monitor._execute_mitigation(event)
    assert event.mitigation_result.startswith("failed:")


# ── 改前必红 ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("action", WIRED_MITIGATIONS)
async def test_wired_mitigations_no_longer_blame_the_missing_session_manager(tmp_path, action):
    """已接线的两类不再拿「缺 session_manager」当未处置的理由（各自有更准确的目标缺失码）。"""
    monitor = RealTimeRiskMonitor({"system": {"data_dir": str(tmp_path / "d")}})
    monitor._mitigation_cooldown = 0.0
    event = _event(action)
    await monitor._execute_mitigation(event)
    assert event.mitigation_result != "skipped:no_session_manager"
    assert event.mitigation_result != "executed"


async def test_legacy_dispatch_recorded_the_no_op_as_executed(monitor):
    """复刻旧实现：预置 result="executed" + 分支内 `if self._session_manager:` 静默假。

    旧代码确实把「什么都没做」记成「已执行」，这正是 5251+2191 条假回执的来源。
    """
    async def legacy_execute(event):
        result = "executed"
        try:
            if event.mitigation == MitigationAction.REDUCE_POSITION:
                if monitor._position_manager:      # 旧 _mitigate_reduce_position 的实体
                    pass                            # 只 logger.info，从不下单
            elif event.mitigation == MitigationAction.EMERGENCY_STOP:
                if monitor._session_manager:        # 生产恒 None
                    await monitor._session_manager.trigger_emergency(reason="x")
            else:
                result = "notified_only"
        except Exception as exc:
            result = f"failed: {exc}"
        event.mitigation_result = result
        return result

    for action in (MitigationAction.EMERGENCY_STOP, MitigationAction.REDUCE_POSITION):
        event = _event(action)
        assert await legacy_execute(event) == "executed", "旧实现谎报已执行"

    # 同一场景交给新实现：两条都不再是 executed
    for action in (MitigationAction.EMERGENCY_STOP, MitigationAction.REDUCE_POSITION):
        event = _event(action)
        await monitor._execute_mitigation(event)
        assert event.mitigation_result != "executed"
