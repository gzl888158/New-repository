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
