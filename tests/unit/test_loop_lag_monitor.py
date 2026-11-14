"""事件循环卡顿监控单测。

背景证据（2026-11-14 13:18:46 生产日志）：
    patrol I/O timed out: operation=order_store.get_open_orders timeout=5.0s
    running_for>=6.110s store_stage=[... lock_wait_seconds=0.000s sqlite_query_seconds=0.000s]
SQL 本身 0ms，但 5s 的 asyncio.wait_for 定时器晚了 1.1s 才触发——事件循环被同步代码
阻塞，所有交易协程一起停摆。本监控只负责观测并抓取阻塞点栈，不改变任何交易行为。
"""
import asyncio
import threading
import time

import pytest

from kernel import loop_lag_monitor as m


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch):
    """每个用例独立的监控状态，避免模块级单例串味。"""
    monkeypatch.setattr(m, "_state", m._LagState())
    monkeypatch.setattr(m, "_stop_event", threading.Event())
    yield


def _configure(**kwargs):
    for key, value in kwargs.items():
        setattr(m._state, key, value)


def test_fresh_tick_is_not_a_stall():
    m._state.mark_tick()
    _configure(threshold_seconds=2.0, last_dump=-1e9)
    assert m._state.check() is None
    assert m._state.stall_count == 0


def test_stalled_loop_reports_lag_and_accumulates_blocked_time():
    _configure(threshold_seconds=2.0, last_dump=-1e9)
    now = time.monotonic()
    m._state.last_tick = now - 5.0
    lag = m._state.check(now=now)
    assert lag is not None and lag >= 5.0
    assert m._state.stall_count == 1
    assert m._state.blocked_seconds >= 5.0
    assert m._state.max_lag_seconds >= 5.0


def test_lag_below_threshold_is_ignored():
    _configure(threshold_seconds=2.0, last_dump=-1e9)
    now = time.monotonic()
    m._state.last_tick = now - 0.5
    assert m._state.check(now=now) is None
    assert m._state.stall_count == 0


def test_never_tick_state_does_not_false_alarm():
    _configure(threshold_seconds=2.0, last_dump=-1e9)
    m._state.last_tick = 0.0
    assert m._state.check() is None
    assert m._state.stall_count == 0


def test_counters_accumulate_across_stalls():
    _configure(threshold_seconds=2.0, last_dump=-1e9)
    now = time.monotonic()
    m._state.last_tick = now - 3.0
    assert m._state.check(now=now) == pytest.approx(3.0)
    m._state.last_tick = now - 10.0
    assert m._state.check(now=now) == pytest.approx(10.0)
    stats = m.get_loop_lag_stats()
    assert stats["stall_count"] == 2
    assert stats["blocked_seconds"] == pytest.approx(13.0)
    assert stats["max_lag_seconds"] == pytest.approx(10.0)
    assert stats["last_lag_seconds"] == pytest.approx(10.0)


def test_stack_dump_is_rate_limited(monkeypatch):
    dumps = []
    monkeypatch.setattr(m, "dump_stacks", lambda: dumps.append(1) or "stack")
    _configure(threshold_seconds=2.0, dump_min_interval=30.0, last_dump=-1e9,
               tick_interval=0.05, check_interval=1.0)
    m._report_stall(5.0)
    m._report_stall(6.0)
    assert len(dumps) == 1, "同一卡顿窗口内栈快照必须限频，否则日志风暴"


def test_severe_stall_always_dumps_stack(monkeypatch):
    dumps = []
    monkeypatch.setattr(m, "dump_stacks", lambda: dumps.append(1) or "stack")
    _configure(threshold_seconds=2.0, dump_min_interval=30.0, last_dump=time.monotonic(),
               tick_interval=0.05, check_interval=1.0)
    m._report_stall(m.SEVERE_LAG_SECONDS + 1)
    assert len(dumps) == 1, "≥10s 的严重卡顿无视限频，必须留下栈证据"


def test_dump_stacks_names_threads_and_frames():
    text = m.dump_stacks()
    assert "test_dump_stacks_names_threads_and_frames" in text
    assert "thread" in text.lower()


def test_start_without_running_loop_is_noop():
    assert m.start_loop_lag_monitor() is False
    assert m._state.running is False
    assert m.stop_loop_lag_monitor() is False


def test_real_blocking_call_is_detected_with_attributed_frame():
    """端到端：真实 loop 被 time.sleep 阻塞时，监控要能测出 lag 并抓到阻塞函数名。"""
    captured = []
    original_dump = m.dump_stacks

    def _capture():
        captured.append(original_dump())
        return "stack"

    def _thread_main():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            m.dump_stacks = _capture
            started = m.start_loop_lag_monitor(
                threshold_seconds=0.2, tick_interval=0.01,
                check_interval=0.05, dump_min_interval=0.0, loop=loop,
            )
            assert started is True
            loop.run_until_complete(_block_the_loop())
            m.stop_loop_lag_monitor()
        finally:
            m.dump_stacks = original_dump
            asyncio.set_event_loop(None)
            loop.close()

    async def _block_the_loop():
        await asyncio.sleep(0.05)  # 让 ticker 先跑起来，确认非卡顿
        time.sleep(0.6)            # 模拟同步阻塞（生产里的真实成因）

    t = threading.Thread(target=_thread_main, name="lag-test-loop")
    t.start()
    t.join(timeout=15)
    assert not t.is_alive()
    assert m.get_loop_lag_stats()["stall_count"] >= 1
    assert captured, "卡顿时必须留下栈快照"
    assert any("_block_the_loop" in text for text in captured), \
        "栈快照要能指认阻塞点，否则监控没有定位价值"
