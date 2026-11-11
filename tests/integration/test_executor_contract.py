"""2-1 端到端执行器契约测试：市价开仓单经 execute_order 提交到 LocalOKXClient。

目的：为 2-2 拆 _execute_order_impl 建立回归安全网——锁定当前“提交语义”，
确保重构后订单仍能正确落到交易所（fake），不重复、不丢失。

全流程覆盖（下单→回报→跟踪→取消/超时）：
- 下单/幂等/风控拒绝/减仓：前 4 个用例
- 回报+跟踪：filled 单经 _track_active_orders 收敛到终态并移出活跃表
- 跟踪：live 挂单不被误清理
- 取消：交易所侧撤单被跟踪循环感知并移除
- 超时：等位挂单超时触发执行器主动撤单
"""
from datetime import datetime, timedelta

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
async def test_risk_gate_rejection_blocks_order_from_exchange():
    """Stage 2 (RiskAdjudication) 拒绝时，订单不得落到交易所，也不得记为活跃订单。"""
    ex, client = _executor()
    failed_result = MagicMock()
    failed_result.passed = False
    failed_result.blocked_layer = MagicMock()
    failed_result.blocked_layer.value = "L1_PRE_TRADE"
    failed_result.summary = "contract-test-reject"
    ex._risk_adjudicator = MagicMock()
    ex._risk_adjudicator.adjudicate.return_value = failed_result

    await _submit_and_execute(ex, _open_order_data())

    assert len(client._orders) == 0, "risk-rejected order must not reach the exchange"
    assert len(ex._active_orders) == 0, "risk-rejected order must not be recorded as active"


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


def _wrap_get_order_okx_semantics(client):
    """让 fake 的 get_order 贴近 OKX 真实回报语义：
    - pending → live（OKX 用 live 表示挂单中，跟踪循环只认 live/partially_filled/filled/cancelled）
    - filled 单补 avgPx（跟踪路径按 avgPx 取成交价，fake 原始回报缺该字段）
    """
    orig_get_order = client.get_order

    def _wrapped(symbol, order_id):
        st = orig_get_order(symbol, order_id)
        if st is None:
            return None
        if st["state"] == "pending":
            st["state"] = "live"
        elif st["state"] == "filled":
            st["avgPx"] = str(client._orders[order_id].price)
        return st

    client.get_order = _wrapped


def _pending_limit_order(order_id):
    """限价略低于市价的买单：过 0.5% 信号价漂移检查，且在 fake 上保持 pending（不成交）。"""
    return dict(_open_order_data(), order_type="limit", price=29900.0, order_id=order_id)


@pytest.mark.asyncio
async def test_filled_order_is_tracked_to_terminal_state():
    """回报=filled：跟踪循环确认成交后必须移出活跃表（终态收敛），持仓仍在。"""
    ex, client = _executor()
    _wrap_get_order_okx_semantics(client)

    await _submit_and_execute(ex, _open_order_data())
    assert len(ex._active_orders) == 1

    await ex._track_active_orders()

    assert len(ex._active_orders) == 0, "filled order must leave active tracking"
    pos = client._positions.get("BTC-USDT-SWAP")
    assert pos is not None and pos.quantity == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_live_pending_order_remains_active():
    """跟踪：live 挂单不是终态，不得被跟踪循环误清理。"""
    ex, client = _executor()
    _wrap_get_order_okx_semantics(client)

    await _submit_and_execute(ex, _pending_limit_order("ord_lim_live"))
    assert len(ex._active_orders) == 1

    await ex._track_active_orders()

    assert len(ex._active_orders) == 1, "live pending order must stay in tracking"


@pytest.mark.asyncio
async def test_exchange_cancelled_order_is_removed():
    """取消：交易所侧撤单（回报=cancelled）后，跟踪循环感知终态并移除。"""
    ex, client = _executor()
    _wrap_get_order_okx_semantics(client)

    await _submit_and_execute(ex, _pending_limit_order("ord_lim_cx"))
    exchange_order_id = next(iter(ex._active_orders))

    client.cancel_order("BTC-USDT-SWAP", exchange_order_id)

    await ex._track_active_orders()

    assert exchange_order_id not in ex._active_orders, "cancelled order must be removed from tracking"


@pytest.mark.asyncio
async def test_pending_tier_timeout_triggers_cancel():
    """超时：等位挂单超过 pending_timeout_seconds 未成交 → 执行器主动向交易所撤单。"""
    ex, client = _executor()
    _wrap_get_order_okx_semantics(client)

    await _submit_and_execute(ex, _pending_limit_order("ord_lim_to"))
    exchange_order_id = next(iter(ex._active_orders))

    # 模拟等位挂单长时间未成交（默认阈值 1800s）
    info = ex._active_orders[exchange_order_id]
    info["pending_tier"] = True
    info["create_time"] = datetime.now() - timedelta(seconds=2000)

    await ex._track_active_orders()

    assert client._orders[exchange_order_id].status == "cancelled", "timeout must cancel the order on exchange"
    assert exchange_order_id not in ex._active_orders

