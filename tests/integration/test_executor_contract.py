"""2-1 端到端执行器契约测试：市价开仓单经 execute_order 提交到 LocalOKXClient。

目的：为 2-2 拆 _execute_order_impl 建立回归安全网——锁定当前“提交语义”，
确保重构后订单仍能正确落到交易所（fake），不重复、不丢失。
"""
import pytest
from unittest.mock import MagicMock

from execution.order_executor import OrderExecutor
from execution.order_queue import OrderQueue
from core.local_client import LocalOKXClient


def _config():
    return {
        "execution": {
            "rate_limit": {"rest_requests_per_second": 10},
            "retry_attempts": 2,
            "slippage_tolerance": 0.01,
            "idempotency_enabled": True,
            "idempotency_prefix": "okxqt",
            "dead_letter_persistence": {"enabled": False},
        },
        "trading": {
            "total_capital": 100000.0,
            "taker_fee_rate": 0.0005,
            "max_concurrent_positions": 12,
        },
        "adaptive_tp_sl": {"enabled": False},
    }


def _executor():
    config = _config()
    client = LocalOKXClient({"symbols": ["BTC-USDT-SWAP"], "seed": 1}, seed=1)
    ex = OrderExecutor(config, client, MagicMock(), MagicMock())
    ex.set_order_queue(OrderQueue(config))
    return ex, client


def _open_order_data():
    return {
        "symbol": "BTC-USDT-SWAP",
        "direction": "long",
        "side": "buy",
        "price": 30000.0,
        "quantity": 0.01,
        "leverage": 10,
        "strategy_name": "grid",
        "signal_type": "grid_trade",
        "order_type": "market",
        "order_id": "ord_open_1",
    }


@pytest.mark.asyncio
async def test_market_open_order_reaches_fake_exchange():
    ex, client = _executor()

    ok = await ex.execute_order(_open_order_data())
    assert ok is True, "execute_order should enqueue the order"

    dequeued = await ex._order_queue.get_next_order()
    assert dequeued is not None, "queue should yield the enqueued order"

    await ex._execute_order(dequeued)

    assert len(client._orders) >= 1, "order should be recorded on the fake exchange"
    # 成功路径必须走完：place_order 之后仍要记录活跃订单/回填 exchange_order_id。
    # 若 _execute_order_impl 在 place_order 之后抛异常（如 NameError），此处会失败。
    assert len(ex._active_orders) >= 1, "success path must record the active order"


async def _submit_and_execute(ex, order_data):
    """入队 + 消费并执行一条订单（等价于 worker 单次处理）。"""
    ok = await ex.execute_order(order_data)
    assert ok is True
    dequeued = await ex._order_queue.get_next_order()
    assert dequeued is not None
    await ex._execute_order(dequeued)


@pytest.mark.asyncio
async def test_duplicate_clordid_is_not_placed_twice():
    ex, client = _executor()
    base = _open_order_data()
    base["clOrdId"] = "okxqtgridBTC123456789grid"

    await _submit_and_execute(ex, base)
    assert len(client._orders) == 1

    await _submit_and_execute(ex, dict(base, order_id="ord_open_2"))

    # 同 clOrdId 不应在交易所产生第二笔
    assert len(client._orders) == 1, "duplicate clOrdId must not create a second order"


@pytest.mark.asyncio
async def test_reduce_only_close_reduces_position():
    ex, client = _executor()

    await _submit_and_execute(ex, _open_order_data())
    assert "BTC-USDT-SWAP" in client._positions

    # 生产中有 2s 持仓缓存；测试里清掉缓存，模拟跨周期后的最新持仓查询
    ex._positions_cache = None
    ex._positions_cache_time = 0.0

    close_data = {
        "symbol": "BTC-USDT-SWAP",
        "direction": "short",
        "side": "sell",
        "price": 30000.0,
        "quantity": 0.01,
        "leverage": 10,
        "strategy_name": "grid",
        "signal_type": "close",
        "order_type": "market",
        "order_id": "ord_close_1",
        "reduce_only": True,
    }
    await _submit_and_execute(ex, close_data)

    pos = client._positions.get("BTC-USDT-SWAP")
    assert pos is None or pos.quantity < 0.01, "close order should reduce the open position"

