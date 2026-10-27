"""order_executor 深化完善 —— 后台任务生命周期与撤单限流验证。

覆盖：
- #12 _spawn_background：存引用（防 GC）+ done 回调记录异常后 discard
- #11 stop()：一并取消 _tp_sl_background_tasks 与 _background_tasks，防泄漏
- #14 _cancel_remaining_order：撤单按「请求」计数（发起前即记录），并发不被绕过
- #17 _find_pending_order_by_clordid：instType 按 symbol 推导（现货/合约）
"""

import asyncio
from unittest.mock import Mock

import pytest

from execution.order_executor import OrderExecutor


def _bg_executor() -> OrderExecutor:
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._background_tasks = set()
    ex._tp_sl_background_tasks = set()
    ex._tasks = []
    return ex


@pytest.mark.asyncio
async def test_spawn_background_stores_reference_and_discards_on_done():
    ex = _bg_executor()
    started = asyncio.Event()

    async def work():
        started.set()
        await asyncio.sleep(0)

    task = ex._spawn_background(work(), name="unit")
    assert task is not None
    # 任务被存入集合，防止引用被 GC 回收
    assert task in ex._background_tasks
    await started.wait()
    await task
    # done 回调完成后从集合移除
    assert task not in ex._background_tasks


@pytest.mark.asyncio
async def test_spawn_background_discards_after_exception():
    ex = _bg_executor()

    async def boom():
        raise RuntimeError("kaboom")

    task = ex._spawn_background(boom(), name="boom_task")
    # 等待任务结束（异常被 done 回调吞掉并记录，不会向上抛出）
    await asyncio.gather(task, return_exceptions=True)
    # done 回调经 call_soon 调度，需再让出一次事件循环才会执行 discard
    await asyncio.sleep(0)
    # 回调已运行（记录异常后 discard）：任务不再驻留集合，异常未逃逸
    assert task not in ex._background_tasks
    assert task.exception() is not None


@pytest.mark.asyncio
async def test_stop_cancels_background_task_sets():
    ex = _bg_executor()

    async def forever():
        await asyncio.sleep(3600)

    t1 = asyncio.get_event_loop().create_task(forever())
    t2 = asyncio.get_event_loop().create_task(forever())
    ex._background_tasks.add(t1)
    ex._tp_sl_background_tasks.add(t2)

    await ex.stop()

    assert t1.cancelled()
    assert t2.cancelled()
    assert not ex._background_tasks
    assert not ex._tp_sl_background_tasks


@pytest.mark.asyncio
async def test_cancel_records_request_before_sending():
    """撤单频率按请求计数：即便 cancel_order 失败/异常，也已计入窗口。"""
    ex = _bg_executor()
    ex._cancel_timestamps = __import__("collections").deque()
    ex._cancel_blocked_until = 0.0
    ex._cancel_window_seconds = 60.0
    ex._cancel_max_per_window = 100
    ex._cancel_block_cooldown = 60.0
    ex._exchange_api_timeout = 5.0
    ex.okx_client = Mock()
    ex.okx_client.cancel_order = Mock(return_value={"_failed": True})
    ex._publish_event = Mock()
    ex._unlock_order_locked_funds = Mock()

    ok = await ex._cancel_remaining_order("BTC-USDT-SWAP", "ord1")
    assert ok is False  # 交易所未确认
    # 关键：失败请求仍被计数，防止并发突发绕过限流
    assert len(ex._cancel_timestamps) == 1


@pytest.mark.asyncio
async def test_find_pending_order_uses_spot_insttype():
    ex = _bg_executor()
    ex._exchange_api_timeout = 5.0
    ex.okx_client = Mock()
    ex.okx_client.get_orders = Mock(return_value=[{"clOrdId": "c1", "ordId": "o1"}])

    found = await ex._find_pending_order_by_clordid("BTC-USDT", "c1")
    assert found == "o1"
    ex.okx_client.get_orders.assert_called_once_with("SPOT")


@pytest.mark.asyncio
async def test_find_pending_order_uses_swap_insttype():
    ex = _bg_executor()
    ex._exchange_api_timeout = 5.0
    ex.okx_client = Mock()
    ex.okx_client.get_orders = Mock(return_value=[{"clOrdId": "c1", "ordId": "o9"}])

    found = await ex._find_pending_order_by_clordid("BTC-USDT-SWAP", "c1")
    assert found == "o9"
    ex.okx_client.get_orders.assert_called_once_with("SWAP")
