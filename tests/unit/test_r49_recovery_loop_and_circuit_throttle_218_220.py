# -*- coding: utf-8 -*-
"""第 49 轮 #218 + #220：恢复回调必须投回宿主循环；健康同步不得清零恢复失败计数。

#218 实盘取证（`data/logs/system_2026-11-20.log`，PID 24472 自 20:26:10 起，窗口 20:26:10→20:58:00）：
`RecoveryManager.attempt_recovery` 调的回调写在
    recovery_callback=lambda: asyncio.ensure_future(self._sync_positions())   # core/position_manager.py:280
    recovery_callback=lambda: asyncio.ensure_future(self._full_sync_orders()) # execution/order_synchronizer.py:175
而调用方是 `threading.Thread(name="EnterpriseSync")`（`kernel/enterprise_sync.py` 的 `_check_loop`）——
那个线程**没有事件循环** ⇒ 每次必然
    RuntimeError: There is no current event loop in thread 'EnterpriseSync'.
实盘 28 次恢复失败 / 28 条同因 ⇒ 自愈动作 100% 从未执行过一次（`EnterpriseSync recovery:` 0 条）。

#220 是第 48 轮 #204 修复的副作用：`record_sync(channel, success=True)`
（`kernel/enterprise_sync.py` 引擎侧）→ `reset_circuit(channel)` → `_close_circuit` 把
`_recovery_failures[channel]` 清零。而 `position_rest` 的正常同步**每次都成功**
（`core/position_manager.py` 六处 `record_sync(..., success=True)`），于是计数器被钉在阈值以下：
最终证据 27×(1/3)、1×(2/3)、**0 次熔断开**、重试间隔中位数 32.0s（= `recovery_cooldown_sec`）
——对一条必然失败的恢复，唯一的节流被摘掉了（修前旧代码是 9 次开/天）。

修复口径：
  1. 恢复协程经 `schedule_recovery(factory, loop, channel)` 用 `run_coroutine_threadsafe` 投回
     宿主循环；循环由 `owner.start()`（还在循环里时）抓住，放在 enabled/running 判定之前。
  2. 循环缺失＝此刻不可能自愈 ⇒ **抛** RuntimeError（带通道名），让熔断计数记到失败；
     绝不静默"已发起"（#53/#182 同族：把没做成写成做成了）。
  3. `reset_circuit` 只在熔断**真开着**时闭合它；恢复失败计数只由两处清：
     `attempt_recovery` 自己成功（:670）与熔断闭合（`_close_circuit`）。
  4. 已知缺口另立 **#221**（本轮登记、不修）：`run_coroutine_threadsafe` 是 fire-and-forget，
     `attempt_recovery` 把"投上循环"当成"恢复了"，协程随后抛错无人认领 ⇒ 这两路熔断实际打不开。
     `test_dispatch_success_hides_a_coroutine_that_raises_later` 钉住现状，修它时须改前必红。

延伸取证（同一 PID 24472，窗口拉到 21:26:58＝60.8 min）：`Recovery failed for` **50** 条
（49×(1/3)、1×(2/3)）、`Recovery circuit open` 0 条、`EnterpriseSync recovery:` **全天 0 条**
⇒ 自愈成功这件事在生产里从未发生过一次。
"""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Optional

import pytest

from core.position_manager import PositionManager
from execution.order_synchronizer import OrderStateSynchronizer
from kernel.enterprise_sync import (
    EnterpriseSyncEngine,
    RecoveryManager,
    reset_sync_engine,
    schedule_recovery,
)

POSITION_CH = "position_rest"
ORDER_CH = "order_rest"
ROOT = Path(__file__).resolve().parents[2]


# ═══════════════════════════════════════════════════════════════════
# 夹具：一个"有循环的线程" + 一个"没有循环的线程"（复刻生产 EnterpriseSync 线程）
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture
def owner_loop():
    """宿主事件循环（跑在独立线程上）＝生产里 `asyncio.run(main())` 那个循环。"""
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, name="OwnerLoop")
    t.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=5)
        loop.close()


def _call_from_loopless_thread(fn) -> Optional[BaseException]:
    """在没有事件循环的线程里调用 `fn`，把异常原样带回来（线程名与生产一致）。"""
    box: dict = {}

    def target():
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - 取证要把异常类型带回断言
            box["exc"] = exc

    t = threading.Thread(target=target, name="EnterpriseSync")
    t.start()
    t.join(timeout=10)
    assert not t.is_alive(), "调用线程卡住了"
    return box.get("exc")


def _engine(tmp_path) -> EnterpriseSyncEngine:
    """cooldown=0：测试要连着打三次失败，不能被 30s 恢复冷却挡住（那是另一条判据）。"""
    return EnterpriseSyncEngine({"enterprise_sync": {
        "persist_path": str(tmp_path / "sync_state.json"),
        "auto_recovery_enabled": False,
        "recovery": {"recovery_cooldown_sec": 0.0, "circuit_open_sec": 900.0},
    }})


class _FailingCallback:
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        raise RuntimeError("There is no current event loop in thread 'EnterpriseSync'.")


# ═══════════════════════════════════════════════════════════════════
# 1) #218 机制：旧写法在无循环线程里必然失败
# ═══════════════════════════════════════════════════════════════════

def test_the_old_ensure_future_shape_fails_in_a_loopless_thread():
    """改前必红的那一半：这一条锁住"生产原来到底怎么坏的"，不是锁住修复。"""
    async def _job():
        return None

    coro = _job()
    try:
        exc = _call_from_loopless_thread(lambda: asyncio.ensure_future(coro))
    finally:
        coro.close()   # 协程没被投上循环，显式关掉免得留 RuntimeWarning
    assert isinstance(exc, RuntimeError)
    assert "no current event loop" in str(exc) and "EnterpriseSync" in str(exc)


# ═══════════════════════════════════════════════════════════════════
# 2) #218 正解：投回宿主循环；循环缺失则 fail-loud
# ═══════════════════════════════════════════════════════════════════

def test_schedule_recovery_runs_the_coroutine_on_the_owner_loop(owner_loop):
    ran = []

    async def _job():
        ran.append(time.time())

    exc = _call_from_loopless_thread(
        lambda: schedule_recovery(_job, owner_loop, POSITION_CH))
    assert exc is None, f"恢复协程仍没被投上循环：{exc!r}"

    for _ in range(200):
        if ran:
            break
        time.sleep(0.01)
    assert len(ran) == 1, "恢复协程必须在宿主循环上真跑一次"
    # 协程确实跑在宿主循环线程上，而不是回调所在的无循环线程
    assert ran and ran[0] > 0


@pytest.mark.parametrize("bad_loop", [None, "stopped"])
def test_schedule_recovery_fails_loud_without_a_running_loop(bad_loop):
    """缺循环＝这条通道此刻不可能自愈。抛出让熔断记一次失败，不许静默"已发起"。"""
    async def _job():
        return None

    loop = None if bad_loop is None else asyncio.new_event_loop()
    try:
        exc = _call_from_loopless_thread(
            lambda: schedule_recovery(_job, loop, POSITION_CH))
    finally:
        if loop is not None:
            loop.close()

    assert isinstance(exc, RuntimeError)
    assert POSITION_CH in str(exc), "报错必须点出是哪条通道不可能自愈"


# ═══════════════════════════════════════════════════════════════════
# 3) #218 接线：两个注册点真的走正门，且循环在 start() 里被抓到
# ═══════════════════════════════════════════════════════════════════

def test_no_recovery_callback_uses_ensure_future_anymore():
    """谓词门禁：回调回到 `ensure_future` 的写法＝自愈又变 100% 失败，必须当场变红。"""
    for rel in ("core/position_manager.py", "execution/order_synchronizer.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "recovery_callback=lambda: asyncio.ensure_future" not in src, rel
        assert "schedule_recovery(" in src, rel


@pytest.fixture
def fresh_engine():
    reset_sync_engine()
    yield
    reset_sync_engine()


def _registered_callback(engine: EnterpriseSyncEngine, channel: str):
    cb = engine.recovery_manager._recovery_callbacks.get(channel)
    assert cb is not None, f"{channel} 的恢复回调根本没注册上"
    return cb


def test_position_rest_callback_schedules_from_the_enterprise_sync_thread(
        fresh_engine, owner_loop, tmp_path, monkeypatch):
    monkeypatch.delenv("OKQUANT_LOG_DIR", raising=False)
    pm = PositionManager({
        "position_manager": {"enabled": False},
        "enterprise_sync": {"persist_path": str(tmp_path / "sync.json")},
    })
    assert pm._sync_engine is not None, "同步引擎接线失败会被 except 吞成 skipped"
    assert pm._event_loop is None, "还没 start() ⇒ 循环应当是空的（下一格才抓住）"

    called = []

    async def _fake_sync():
        called.append(1)

    pm._sync_positions = _fake_sync
    pm._event_loop = owner_loop
    cb = _registered_callback(pm._sync_engine, POSITION_CH)

    exc = _call_from_loopless_thread(cb)
    assert exc is None, f"position_rest 回调在无循环线程里又炸了：{exc!r}"
    for _ in range(200):
        if called:
            break
        time.sleep(0.01)
    assert called == [1], "回调必须把 _sync_positions 投到宿主循环上执行"


def test_order_rest_callback_schedules_from_the_enterprise_sync_thread(
        fresh_engine, owner_loop, tmp_path):
    sync = OrderStateSynchronizer({
        "execution": {"order_synchronizer": {"enabled": False}},
        "enterprise_sync": {"persist_path": str(tmp_path / "sync.json")},
    })
    assert sync._sync_engine is not None, "同步引擎接线失败会被 except 吞成 skipped"

    called = []

    async def _fake_full_sync():
        called.append(1)

    sync._full_sync_orders = _fake_full_sync
    sync._event_loop = owner_loop
    cb = _registered_callback(sync._sync_engine, ORDER_CH)

    exc = _call_from_loopless_thread(cb)
    assert exc is None, f"order_rest 回调在无循环线程里又炸了：{exc!r}"
    for _ in range(200):
        if called:
            break
        time.sleep(0.01)
    assert called == [1]


@pytest.mark.asyncio
async def test_position_manager_start_captures_the_loop_even_when_disabled(
        fresh_engine, tmp_path):
    """循环必须趁"还在循环里"抓住；放在 enabled 判定之前，否则禁用态又成一种静默失败。"""
    pm = PositionManager({
        "position_manager": {"enabled": False},
        "enterprise_sync": {"persist_path": str(tmp_path / "sync.json")},
    })
    await pm.start()
    assert pm._event_loop is asyncio.get_running_loop()


@pytest.mark.asyncio
async def test_order_synchronizer_start_captures_the_loop_before_the_running_gate(
        fresh_engine, tmp_path):
    sync = OrderStateSynchronizer({
        "execution": {"order_synchronizer": {"enabled": False}},
        "enterprise_sync": {"persist_path": str(tmp_path / "sync.json")},
    })
    sync._running = True  # 直接过掉任务启动，只验"循环被抓到了"
    await sync.start()
    assert sync._event_loop is asyncio.get_running_loop()


# ═══════════════════════════════════════════════════════════════════
# 4) #220：健康同步不得清零恢复失败计数
# ═══════════════════════════════════════════════════════════════════

def test_healthy_sync_does_not_zero_the_recovery_failure_counter(tmp_path):
    """改前必红：正常同步每次 success=True 都把计数按回 0 ⇒ 27×(1/3)、永不开熔断。"""
    eng = _engine(tmp_path)
    rm = eng.recovery_manager
    rm._recovery_failures[POSITION_CH] = 2
    assert POSITION_CH not in rm._circuit_open, "熔断没开着，只是攒了两次失败"

    eng.record_sync(POSITION_CH, success=True)

    assert rm._recovery_failures[POSITION_CH] == 2, \
        "通道自己同步成功不等于恢复成功，计数不该被清零"


def test_circuit_opens_even_when_healthy_syncs_interleave(tmp_path):
    """节流复原：必然失败的恢复 + 一直成功的正常同步 ⇒ 三次后必须开熔断。"""
    eng = _engine(tmp_path)
    rm = eng.recovery_manager
    rm.register_recovery_callback(POSITION_CH, _FailingCallback())

    for _ in range(3):
        eng.record_sync(POSITION_CH, success=True)   # 生产里每 3s 就会来一次
        assert rm.attempt_recovery(POSITION_CH) is False

    assert POSITION_CH in rm._circuit_open, \
        "计数器被健康同步钉住 ⇒ 熔断永不打开 ⇒ 每 30s 重试一次直到永远"
    assert rm._recovery_failures[POSITION_CH] >= 3


def test_open_circuit_still_closes_on_a_healthy_sync(tmp_path):
    """#204 的原契约不能被本次收紧弄丢：熔断真开着时，健康同步仍然闭合并清零。"""
    eng = _engine(tmp_path)
    rm = eng.recovery_manager
    rm._circuit_open.add(POSITION_CH)
    rm._circuit_opened_at[POSITION_CH] = time.time()
    rm._recovery_failures[POSITION_CH] = 3

    eng.record_sync(POSITION_CH, success=True)

    assert POSITION_CH not in rm._circuit_open
    assert rm._recovery_failures[POSITION_CH] == 0
    assert rm._circuit_opened_at.get(POSITION_CH) is None


def test_successful_recovery_attempt_still_clears_the_counter():
    """正向路径没被 #220 弄丢：恢复动作自己成功就该清零（否则计数只涨不消）。"""
    rm = RecoveryManager({"recovery_cooldown_sec": 0.0, "circuit_open_sec": 900.0})
    rm._recovery_failures[POSITION_CH] = 2
    rm.register_recovery_callback(POSITION_CH, lambda: None)

    assert rm.attempt_recovery(POSITION_CH) is True
    assert rm._recovery_failures[POSITION_CH] == 0


# ═══════════════════════════════════════════════════════════════════
# 5) #221 已知缺口（本轮登记、不修）：派发成功 ≠ 恢复成功
# ═══════════════════════════════════════════════════════════════════

def test_dispatch_success_hides_a_coroutine_that_raises_later(owner_loop):
    """**这是 #221 的规格，不是本轮的验收。**

    `schedule_recovery` 用 `run_coroutine_threadsafe`＝fire-and-forget：回调立刻返回，
    `attempt_recovery` 因此把"投上了循环"当成"恢复了"（:689 清零、:690 合闸）。
    协程随后在宿主循环里抛错，`RecoveryManager` 永远看不见 ⇒ #204 的三次熔断阈值对
    `position_rest`/`order_rest` 实际不可能打开（除非派发当场抛）。
    危害有限但真实：熔断打不开＝必然失败的恢复仍按 30s 冷却节拍重试；
    缓解在于协程自己会 `record_sync(success=False, ...)`，健康度侧仍可观测。
    下一轮的正解＝把 future 的 done-callback 接回 `RecoveryManager`，
    本条钉住现状，届时须**改前必红**。
    """
    async def _always_raises():
        raise ConnectionResetError("恢复动作每次都失败")

    def _factory():
        return _always_raises()

    rm = RecoveryManager({"recovery_cooldown_sec": 0.0, "circuit_open_sec": 900.0})
    rm.register_recovery_callback(
        POSITION_CH, lambda: schedule_recovery(_factory, owner_loop, POSITION_CH))

    for _ in range(5):
        assert rm.attempt_recovery(POSITION_CH) is True
    time.sleep(0.3)                       # 足够让宿主循环把这 5 个协程全部跑完并抛错

    assert rm._recovery_failures[POSITION_CH] == 0, "派发成功却记了失败＝#221 已被修，请改判据"
    assert POSITION_CH not in rm._circuit_open, "同上：#221 修好后这条应红"
