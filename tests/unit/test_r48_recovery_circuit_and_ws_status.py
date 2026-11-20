# -*- coding: utf-8 -*-
"""第 48 轮 #204 + #213：恢复熔断必须能复位且带上异常，对账抑制链必须真能问到 WS 健康度。

#204 实盘取证（`data/logs/system_2026-11-20.log`，PID 47956 自 19:36:41 起）：
`RecoveryManager.attempt_recovery` 旧体是
    except Exception:                        # 异常对象整个丢掉
        self._recovery_failures[channel] += 1
        if >= 3: self._circuit_open.add(channel)
且**没有任何复位入口**——`reset_circuit()` 在生产与测试里零调用者，
熔断一旦打开＝该进程生命周期内永久跳过该通道（半开窗口、冷却、成功复位全都没有）。
仓内另外四路熔断（`okx_client` 延迟熔断、`conditional_order_manager`、
`notification_channels`、`notification_dispatcher`）都有 cooldown，只有这一路是"打开＝永久"。
⇒ 唯一复位手段是重启，而重启本身要靠这条自愈链活着。

#213 同一判据族（`execution/order_synchronizer.py` 对账循环）：
"持仓有差异但 position_ws 刚成功同步 ⇒ 只是 REST 轮询时序差 ⇒ 不告警"的抑制链
调的是 `self._sync_engine.get_channel_health("position_ws")`：
  · 引擎上没有 `get_channel_health`（它在 `SyncHealthMonitor` 上）；
  · 那个同名方法只吃 `SyncChannel` **枚举**、返回 **枚举**，
    而调用方接下来要 `.is_healthy` / `.last_success_time`——枚举两者都没有。
⇒ 恒 `AttributeError`，被外层 `except Exception` 吞成 DEBUG，抑制链从未执行过一次
（`Failed to check position_ws health` 实盘 85 条/日全是 DEBUG）。

修复口径：
  1. 失败逐条 WARNING（带 `type(e).__name__`，#63/#157/#169 口径）；开熔断那一条 ERROR 带最后一次异常。
  2. `circuit_open_sec`（默认 900s）半开：到期放一次探测，成功即合上并清零，失败立刻重新打开。
  3. 通道自己同步成功（`record_sync(success=True)`）＝恢复条件已满足，直接合上，不必等半开。
     `success=False` 绝不合上（否则把"失败了"当成"自愈成功"）。
  4. **没有回调的通道不记失败**：`position_ws` 注册时不带 recovery_callback
     （`core/position_manager.py:282`），记失败会让"未接线"伪装成"恢复了三次都失败"，
     进而熔掉一个不存在的熔断。
  5. 引擎侧新增 `get_channel_status(str)`：字符串→枚举换算收在引擎里（与 `record_sync` 同口径），
     原样交出 monitor 的状态字典；调用方按 `health == "healthy"` 与 `last_success` 判定。
     `last_success=0`（从未成功）不得抑制——那正是最该告警的状态。
  6. 抑制只针对**纯持仓**差异：挂单侧差异与持仓 WS 新鲜度无关，
     否则本修复会把"WS 健康 + 挂单丢了"这类真告警一起吞掉（HEAD 反而不会，因为链根本没跑）。
"""
from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, Dict, List, Optional

import pytest

from execution.order_synchronizer import (
    OrderStateSynchronizer,
    ReconciliationResult,
)
from kernel.enterprise_sync import (
    EnterpriseSyncEngine,
    RecoveryManager,
    SyncChannel,
    SyncGap,
    SyncHealth,
)

CH = "position_rest"


# ═══════════════════════════════════════════════════════════════════
# 夹具
# ═══════════════════════════════════════════════════════════════════

class _Callback:
    """可切换成败的恢复回调，兼作"这一轮到底有没有真被放行"的计数器。"""

    def __init__(self, exc: Optional[BaseException] = None):
        self.calls = 0
        self.exc = exc

    def __call__(self):
        self.calls += 1
        if self.exc:
            raise self.exc


def _manager(**overrides) -> RecoveryManager:
    """cooldown=0：测试要连着打三次失败，不能被 30s 恢复冷却挡住（那是另一条判据）。"""
    cfg = {"recovery_cooldown_sec": 0.0, "circuit_open_sec": 900.0}
    cfg.update(overrides)
    return RecoveryManager(cfg)


def _open_circuit(rm: RecoveryManager, exc: Optional[BaseException] = None) -> _Callback:
    """把熔断打到打开态（默认阈值＝3 次连续失败）。"""
    cb = _Callback(exc or RuntimeError("boom"))
    rm.register_recovery_callback(CH, cb)
    for _ in range(3):
        assert rm.attempt_recovery(CH) is False
    assert CH in rm._circuit_open, "三次连续失败后熔断应已打开（前置条件）"
    assert cb.calls == 3
    return cb


def _rewind(rm: RecoveryManager, seconds: float, channel: str = CH) -> None:
    rm._circuit_opened_at[channel] = time.time() - seconds


def _engine(tmp_path, **recovery_cfg) -> EnterpriseSyncEngine:
    cfg = {"recovery_cooldown_sec": 0.0, "circuit_open_sec": 900.0}
    cfg.update(recovery_cfg)
    return EnterpriseSyncEngine({"enterprise_sync": {
        "persist_path": str(tmp_path / "sync_state.json"),
        "auto_recovery_enabled": False,
        "recovery": cfg,
    }})


# ═══════════════════════════════════════════════════════════════════
# 1) #204 归因：失败必须留下异常类型与消息
# ═══════════════════════════════════════════════════════════════════

def test_each_failure_is_logged_with_exception_type_and_message():
    """旧体 `except Exception:` 连异常对象都不接 ⇒ 三次失败一个原因都不留。"""
    records: List[tuple] = []
    sink = _add_sink(records)
    try:
        rm = _manager()
        rm.register_recovery_callback(CH, _Callback(ConnectionResetError("代理抖动")))
        assert rm.attempt_recovery(CH) is False
    finally:
        _remove_sink(sink)
    text = _text(records)
    assert "Recovery failed for position_rest (1/3)" in text, f"实得 {text!r}"
    assert "ConnectionResetError: 代理抖动" in text, "#169 口径：类型名＋消息都要在"
    assert any(lvl == "WARNING" for lvl, _ in records), "逐次失败至少要是 WARNING（DEBUG 看不见＝没有）"


def test_empty_message_exception_still_attributable():
    """`str(TimeoutError())==""`：只打 `{e}` 在这里等于什么都没打。"""
    records: List[tuple] = []
    sink = _add_sink(records)
    try:
        rm = _manager()
        rm.register_recovery_callback(CH, _Callback(asyncio.TimeoutError()))
        rm.attempt_recovery(CH)
    finally:
        _remove_sink(sink)
    assert "TimeoutError" in _text(records)


def test_circuit_open_error_carries_the_last_exception():
    """跃迁必留痕（#181 口径），且痕里要能看出是什么把熔断打开的。"""
    records: List[tuple] = []
    sink = _add_sink(records)
    try:
        rm = _manager()
        _open_circuit(rm, asyncio.TimeoutError())
    finally:
        _remove_sink(sink)
    opens = [m for lvl, m in records if lvl == "ERROR" and "Recovery circuit open" in m]
    assert opens, f"熔断打开没有 ERROR 痕，实得 {records!r}"
    assert "TimeoutError" in opens[0], f"打开原因无归因：{opens[0]!r}"
    assert "half-open" in opens[0], "半开时刻不可见＝运维只能瞎等多久才有一次重试"


# ═══════════════════════════════════════════════════════════════════
# 2) #204 半开：熔断不再是"打开＝永久"
# ═══════════════════════════════════════════════════════════════════

def test_circuit_blocks_until_the_cooldown_elapses():
    rm = _manager()
    cb = _open_circuit(rm)

    assert rm.attempt_recovery(CH) is False
    assert cb.calls == 3, "冷却未到就放行了第四次探测"


def test_half_open_after_cooldown_lets_one_probe_through():
    """核心红证：#204 之前冷却多久都不会放行，只能靠重启复位。"""
    records: List[tuple] = []
    sink = _add_sink(records)
    try:
        rm = _manager(circuit_open_sec=60.0)
        cb = _open_circuit(rm)
        cb.exc = None                        # 交易所侧恢复了

        _rewind(rm, 61.0)
        assert rm.attempt_recovery(CH) is True, "半开放行后，成功的探测必须被认下来"
        assert cb.calls == 4
        text = _text(records)
        assert "Recovery circuit half-open" in text
        assert "Recovery circuit closed" in text, "合上熔断也要留痕"
    finally:
        _remove_sink(sink)
    assert CH not in rm._circuit_open
    assert rm._recovery_failures[CH] == 0, "半开成功后失败计数必须归零"


def test_half_open_probe_failure_reopens_immediately():
    """半开≠解除：探测再失败要立刻重新打开并刷新冷却起点，否则变成限流放闸。"""
    rm = _manager(circuit_open_sec=60.0)
    _open_circuit(rm)

    _rewind(rm, 61.0)
    assert rm.attempt_recovery(CH) is False
    assert CH in rm._circuit_open, "半开探测失败后必须重新打开"
    assert rm._circuit_opened_at[CH] > time.time() - 5.0, "重新打开要刷新冷却起点"


def test_tiered_recovery_gate_also_honours_half_open():
    """`get_recovery_action` 在生产与测试里零调用者（docstring 宣称的"分级恢复"从未接线），
    但判据必须与 `attempt_recovery` 同口径——否则日后接线会拿回"打开＝永久"的旧语义。"""
    rm = _manager(circuit_open_sec=60.0)
    _open_circuit(rm)
    gap = SyncGap(channel=SyncChannel.POSITION_REST, gap_start=time.time() - 500,
                  gap_duration_seconds=500.0)

    assert rm.get_recovery_action(CH, gap) == "skip_circuit_open"
    _rewind(rm, 61.0)
    assert rm.get_recovery_action(CH, gap) != "skip_circuit_open", "半开到期后分级判据仍永久跳过"


# ═══════════════════════════════════════════════════════════════════
# 3) #204 复位入口：通道自己同步成功即视为恢复条件满足
# ═══════════════════════════════════════════════════════════════════

def test_record_sync_success_closes_the_circuit(tmp_path):
    """`reset_circuit` 此前零调用者 ⇒ 本条就是"复位真的接上了"的正证。"""
    eng = _engine(tmp_path)
    rm = eng.recovery_manager
    rm._circuit_open.add(CH)
    rm._circuit_opened_at[CH] = time.time()
    rm._recovery_failures[CH] = 3

    eng.record_sync(CH, success=True)

    assert CH not in rm._circuit_open, "同步成功仍熔着＝下一次真故障没人处理"
    assert rm._recovery_failures[CH] == 0


def test_record_sync_failure_does_not_close_the_circuit(tmp_path):
    """反向门禁：失败不得当成自愈成功（否则新加的保护会自己关掉自己）。"""
    eng = _engine(tmp_path)
    rm = eng.recovery_manager
    rm._circuit_open.add(CH)
    rm._circuit_opened_at[CH] = time.time()
    rm._recovery_failures[CH] = 3

    eng.record_sync(CH, success=False, error="TimeoutError: ")

    assert CH in rm._circuit_open
    assert rm._recovery_failures[CH] == 3


def test_channel_without_callback_never_accumulates_failures():
    """`position_ws` 没有 recovery_callback：不记失败，否则"未接线"会伪装成"连续失败"。"""
    rm = _manager()
    for _ in range(10):
        assert rm.attempt_recovery("position_ws") is False
    assert rm._circuit_open == set(), "没有自愈能力的通道不该被熔断（熔的是不存在的恢复）"
    assert rm._recovery_failures.get("position_ws") in (None, 0)


def test_explicit_reset_still_works_and_zeroes_failures():
    rm = _manager()
    _open_circuit(rm)
    rm.reset_circuit(CH)
    assert CH not in rm._circuit_open and rm._recovery_failures[CH] == 0
    assert rm._circuit_opened_at.get(CH) is None, "复位要连半开起点一起清，否则下次判据用脏时间"


# ═══════════════════════════════════════════════════════════════════
# 4) #213 引擎侧：字符串通道名 → 状态字典
# ═══════════════════════════════════════════════════════════════════

def test_engine_get_channel_status_takes_a_string_channel(tmp_path):
    eng = _engine(tmp_path)
    eng.health_monitor.record_sync(SyncChannel.POSITION_WS, success=True, data_age_seconds=0.0)

    status = eng.get_channel_status("position_ws")
    assert status["health"] == SyncHealth.HEALTHY.value
    assert status["last_success"] == pytest.approx(time.time(), abs=5.0)
    assert status["channel"] == "position_ws"


def test_engine_get_channel_status_unknown_channel_is_empty(tmp_path):
    """未知/未同步过的通道退化成 `{}`：拿不到健康度必须回到"照常告警"，不能抛。"""
    eng = _engine(tmp_path)
    assert eng.get_channel_status("not_a_channel") == {}
    assert eng.get_channel_status("position_ws") == {}


def test_monitor_get_channel_health_contract_is_unchanged(tmp_path):
    """不改 monitor 既有契约（别的调用方按枚举比对），新增的只是引擎侧字符串入口。"""
    eng = _engine(tmp_path)
    eng.health_monitor.record_sync(SyncChannel.POSITION_WS, success=False, error="x")
    assert eng.health_monitor.get_channel_health(SyncChannel.POSITION_WS) is SyncHealth.DEGRADED


# ═══════════════════════════════════════════════════════════════════
# 5) #213 端到端：抑制链在对账循环里真的跑得通
# ═══════════════════════════════════════════════════════════════════

class _AlertManager:
    def __init__(self):
        self.sent: List[Dict[str, Any]] = []

    async def send_alert(self, kind, message, severity="INFO", metadata=None):
        self.sent.append({"kind": kind, "message": message, "severity": severity})


def _loop_synchronizer(tmp_path) -> OrderStateSynchronizer:
    sync = OrderStateSynchronizer(
        {"execution": {"order_synchronizer": {"auto_repair": False}}}, okx_client=None)
    sync.okx_client = object()               # 循环里 `if not self.okx_client: continue`
    sync._reconcile_interval = 0.01
    sync._sync_grace_period = 5.0
    sync._position_manager = object()        # 抑制链的前置门之一
    sync._sync_engine = _engine(tmp_path)
    sync.alert_manager = _AlertManager()
    sync._running = True

    async def _mismatch() -> ReconciliationResult:
        return ReconciliationResult(
            timestamp=time.time(), is_consistent=False,
            order_mismatches=[], position_mismatches=[{"type": "quantity_mismatch"}])

    sync._perform_reconciliation = _mismatch
    return sync


async def _run_one_pass(sync: OrderStateSynchronizer) -> None:
    task = asyncio.create_task(sync._reconciliation_loop())
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if sync._stats["total_reconciliations"] >= 1:
                break
    finally:
        sync._running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_healthy_ws_fresh_success_suppresses_the_mismatch_alert(tmp_path):
    """核心红证：#213 之前本条永远走到 except ⇒ 告警照发，85 条/日全是假阳性。"""
    sync = _loop_synchronizer(tmp_path)
    sync._sync_engine.health_monitor.record_sync(
        SyncChannel.POSITION_WS, success=True, data_age_seconds=0.0)

    records: List[tuple] = []
    sink = _add_sink(records)
    try:
        await _run_one_pass(sync)
    finally:
        _remove_sink(sink)

    assert sync.alert_manager.sent == [], f"WS 刚成功同步仍发告警：{sync.alert_manager.sent!r}"
    assert "mismatch suppressed" in _text(records), "抑制必须留痕，否则与漏报不可区分"


async def test_unhealthy_ws_still_alerts(tmp_path):
    """反向门禁：抑制链不能变成"对账永不告警"。"""
    sync = _loop_synchronizer(tmp_path)
    sync._sync_engine.health_monitor.record_sync(
        SyncChannel.POSITION_WS, success=True, data_age_seconds=90.0)     # STALE
    assert sync._sync_engine.get_channel_status("position_ws")["health"] == SyncHealth.STALE.value

    await _run_one_pass(sync)
    assert [a["kind"] for a in sync.alert_manager.sent] == ["reconciliation_mismatch"]


async def test_stale_success_beyond_grace_period_still_alerts(tmp_path):
    """健康但"最近成功"已超宽限期＝不是轮询时序差，必须照告。"""
    sync = _loop_synchronizer(tmp_path)
    sync._sync_engine.health_monitor.record_sync(
        SyncChannel.POSITION_WS, success=True, data_age_seconds=0.0)
    status = sync._sync_engine.health_monitor._channels[SyncChannel.POSITION_WS]
    status.last_success_time = time.time() - 60.0

    await _run_one_pass(sync)
    assert len(sync.alert_manager.sent) == 1


async def test_never_succeeded_channel_is_not_treated_as_healthy(tmp_path):
    """`last_success=0` 且默认 health=HEALTHY（注册即健康）——这恰恰是最该告警的态。"""
    sync = _loop_synchronizer(tmp_path)
    sync._sync_engine.health_monitor.register_channel(SyncChannel.POSITION_WS)
    status = sync._sync_engine.get_channel_status("position_ws")
    assert status["health"] == SyncHealth.HEALTHY.value and status["last_success"] == 0.0

    await _run_one_pass(sync)
    assert len(sync.alert_manager.sent) == 1, "从未成功同步被当成「刚同步过」，告警被吞"


async def test_missing_channel_status_falls_back_to_alerting(tmp_path):
    sync = _loop_synchronizer(tmp_path)
    await _run_one_pass(sync)                # 该通道一条同步记录都没有 ⇒ `{}`
    assert len(sync.alert_manager.sent) == 1


async def test_order_mismatch_always_alerts_even_when_ws_is_healthy(tmp_path):
    """抑制只针对纯持仓时序差；挂单差异与持仓 WS 新鲜度无关（本修复不得新造漏报）。"""
    sync = _loop_synchronizer(tmp_path)
    sync._sync_engine.health_monitor.record_sync(
        SyncChannel.POSITION_WS, success=True, data_age_seconds=0.0)

    async def _mismatch() -> ReconciliationResult:
        return ReconciliationResult(
            timestamp=time.time(), is_consistent=False,
            order_mismatches=[{"type": "state_mismatch"}],
            position_mismatches=[{"type": "quantity_mismatch"}])

    sync._perform_reconciliation = _mismatch
    await _run_one_pass(sync)
    assert len(sync.alert_manager.sent) == 1, "挂单差异被持仓抑制一起吞掉"


async def test_engine_without_the_accessor_alerts_instead_of_silently_suppressing(tmp_path):
    """`_sync_engine` 若是没有 `get_channel_status` 的替身（旧引擎/测试桩），
    失败要走 WARNING 并照常告警——不能像 #213 之前那样把异常吞成 DEBUG。"""
    sync = _loop_synchronizer(tmp_path)
    sync._sync_engine = object()

    records: List[tuple] = []
    sink = _add_sink(records)
    try:
        await _run_one_pass(sync)
    finally:
        _remove_sink(sink)

    assert len(sync.alert_manager.sent) == 1
    text = _text(records)
    assert "Failed to check position_ws health: AttributeError" in text, f"实得 {text!r}"
    assert not any(lvl == "DEBUG" and "position_ws" in m for lvl, m in records), \
        "#169 口径：这条不能只留 DEBUG"


def test_caller_no_longer_asks_the_engine_for_a_health_enum():
    """防回归：抑制链只能走引擎的字符串入口，不能再回 `get_channel_health(str)`。

    只扫非注释行——本文件的取证注释里就要写旧调用，整段扫会自己咬自己。
    """
    src = "\n".join(
        ln for ln in inspect.getsource(OrderStateSynchronizer._reconciliation_loop).splitlines()
        if not ln.strip().startswith("#"))
    assert "get_channel_status(" in src
    assert "get_channel_health(" not in src, "引擎上没有该方法 ⇒ 恒 AttributeError 被吞成 DEBUG"
    assert "is_healthy" not in src, "monitor 给的是状态字典，枚举/字典都没有 is_healthy"
    assert "logger.debug" not in src, "抑制链的失败面不得退回 DEBUG（#169 口径）"


# ── loguru sink 辅助（与第 39/40 轮同法，只收集，不写任何文件）──

def _add_sink(bucket: List[tuple]) -> int:
    from loguru import logger
    return logger.add(
        lambda msg: bucket.append((msg.record["level"].name, str(msg))), level="DEBUG")


def _remove_sink(sink_id: int) -> None:
    from loguru import logger
    logger.remove(sink_id)


def _text(bucket: List[tuple]) -> str:
    return "".join(m for _, m in bucket)
