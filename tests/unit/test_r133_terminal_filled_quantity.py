"""r133 红证（#426 收口）：执行器终态落盘必须携带真实成交量（币数），未知不得塌成 0。

背景：orders.db 1,965 行 filled 中 1,521 行 filled_quantity=0（77.4%；12-01+ 91.2%）。
根因：_order_tracking 已按 accFillSz→contracts_to_coins 算出成交量但从不回写
order_info["filled_quantity"]；_persist_order_terminal 用 `or 0` 把「未知」落成 0，
违反 #206（None=本次不携带，不得覆盖原值）。

断言口径：
- filled 终态 → transition_status 收到币数成交量（accFillSz 张→币换算）；
- accFillSz 缺失时回退下单量（币数），不得为 0；
- 交易所撤单（含部分成交）→ 携带已成交币数；
- 完全未知成交量 → filled_quantity=None（不覆盖，保持 #206 语义）。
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
            "idempotency_enabled": False,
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


def _open_order_data(trace_id):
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
        "trace_id": trace_id,
    }


def _pending_limit_order(trace_id):
    return dict(_open_order_data(trace_id), order_type="limit", price=29900.0)


async def _submit_and_execute(ex, order_data):
    ok = await ex.execute_order(order_data)
    assert ok is True
    dequeued = await ex._order_queue.get_next_order()
    assert dequeued is not None
    await ex._execute_order(dequeued)


class _RecordingStore:
    def __init__(self):
        self.calls = []

    def transition_status(self, trace_id, new_status, exchange_order_id=None,
                          filled_quantity=None, **extra):
        self.calls.append({
            "trace_id": trace_id,
            "status": getattr(new_status, "value", str(new_status)),
            "filled_quantity": filled_quantity,
        })
        return True

    def set_exchange_order_id(self, *a, **k):
        return True


def _wrap_get_order_okx_semantics(client, acc_fill_sz=None):
    """贴近 OKX 真实回报：pending→live，filled 补 avgPx，可选补 accFillSz（合约张数）。"""
    orig = client.get_order

    def _wrapped(symbol, order_id):
        st = orig(symbol, order_id)
        if st is None:
            return None
        if st["state"] == "pending":
            st["state"] = "live"
        elif st["state"] == "filled":
            st["avgPx"] = str(client._orders[order_id].price)
        if acc_fill_sz is not None:
            st["accFillSz"] = str(acc_fill_sz)
        return st

    client.get_order = _wrapped


def _last_call_for(store, trace_id):
    calls = [c for c in store.calls if c["trace_id"] == trace_id]
    assert calls, f"no transition recorded for {trace_id}"
    return calls[-1]


@pytest.mark.asyncio
async def test_filled_terminal_persist_carries_converted_coins():
    """filled 终态：accFillSz=1 张（ctVal 0.01）→ 落盘 0.01 币，而非 0。"""
    ex, client = _executor()
    _wrap_get_order_okx_semantics(client, acc_fill_sz=1)

    await _submit_and_execute(ex, _open_order_data("trc_filled_conv"))
    assert len(ex._active_orders) == 1

    store = _RecordingStore()
    ex._order_store = store
    await ex._track_active_orders()

    assert len(ex._active_orders) == 0
    call = _last_call_for(store, "trc_filled_conv")
    assert call["status"] == "filled"
    assert call["filled_quantity"] == pytest.approx(0.01), (
        f"filled 终态落盘成交量应为 0.01 币，实际 {call['filled_quantity']!r}（#426）"
    )


@pytest.mark.asyncio
async def test_filled_without_accfillsz_falls_back_to_order_quantity():
    """accFillSz 缺失：回退下单量（币数），不得塌成 0。"""
    ex, client = _executor()
    _wrap_get_order_okx_semantics(client)

    await _submit_and_execute(ex, _open_order_data("trc_filled_fb"))
    store = _RecordingStore()
    ex._order_store = store
    await ex._track_active_orders()

    call = _last_call_for(store, "trc_filled_fb")
    assert call["filled_quantity"] == pytest.approx(0.01), (
        f"成交未知时应回退下单量 0.01，实际 {call['filled_quantity']!r}（#426）"
    )


@pytest.mark.asyncio
async def test_cancelled_partial_fill_carries_filled_coins():
    """交易所撤单但已有部分成交：落盘应携带已成交币数，而非 0。"""
    ex, client = _executor()
    _wrap_get_order_okx_semantics(client, acc_fill_sz=1)

    await _submit_and_execute(ex, _pending_limit_order("trc_cx_partial"))
    exchange_order_id = next(iter(ex._active_orders))
    client.cancel_order("BTC-USDT-SWAP", exchange_order_id)

    store = _RecordingStore()
    ex._order_store = store
    await ex._track_active_orders()

    call = _last_call_for(store, "trc_cx_partial")
    assert call["status"] == "cancelled"
    assert call["filled_quantity"] == pytest.approx(0.01), (
        f"部分成交撤单应携带 0.01 币，实际 {call['filled_quantity']!r}（#426）"
    )


def test_terminal_persist_unknown_fill_passes_none():
    """完全未知成交量：必须传 None（不覆盖），不得写 0（#206）。"""
    ex = object.__new__(OrderExecutor)
    store = _RecordingStore()
    ex._order_store = store
    ex._persist_order_terminal("oid_x", {"trace_id": "trc_unknown", "status": "cancelled"})
    assert store.calls and store.calls[-1]["filled_quantity"] is None, (
        f"未知成交量应保持 None 语义，实际 {store.calls[-1]['filled_quantity']!r}（#426/#206）"
    )
