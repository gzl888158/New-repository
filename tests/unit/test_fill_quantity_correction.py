"""#136：成交纠正写字典、落盘用纠正前形参——本地 quantity 高报 12.5%。

根因：`_run_post_trade` 里 `_resolve_fill_info` 已把 `order_data["quantity"]` 从张数纠正为币数
（0.08 张 × ctVal=0.1 → 0.008 ETH），但 `_run_post_order_operations` 收到的是 `ctx["quantity"]`
（纠正前 0.009），落盘链 `_order_tracking.py` 全用它 ⇒ trade_records 0.009 vs 交易所 0.008。

改前必红：构造最小 OrderExecutor（`__new__`），mock `_resolve_fill_info` 纠正 order_data 的
quantity，断言传给 `_run_post_order_operations` 的 quantity 是纠正后的 0.008 而非 ctx 的 0.009。
"""
import pytest

from execution.order_executor import OrderExecutor


async def _noop(*a, **k):
    return None


def _make_executor(captured: dict):
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._record_post_submit_bookkeeping = _noop

    async def _resolve_fill_info(order_data, result, order_type, symbol, exchange_order_id):
        # 模拟真实纠正：张数 0.08 → 币数 0.008
        order_data["quantity"] = 0.008
        return (1801.71, 0.08, "filled")

    ex._resolve_fill_info = _resolve_fill_info

    async def _backfill_fill_from_positions(*a, **k):
        return False

    ex._backfill_fill_from_positions = _backfill_fill_from_positions

    async def _run_post_order_operations(order_data, exchange_order_id, is_close_signal, symbol,
                                         strategy_name, direction, order_type, signal_type,
                                         quantity, price, leverage, fill_px, prefetched_ticker,
                                         defer_conditional):
        captured["quantity"] = quantity

    ex._run_post_order_operations = _run_post_order_operations
    return ex


@pytest.mark.asyncio
async def test_post_trade_passes_corrected_quantity_to_persistence():
    captured = {}
    ex = _make_executor(captured)
    ctx = {"symbol": "ETH-USDT-SWAP", "direction": "short", "price": 1801.71,
           "quantity": 0.009, "leverage": 5, "strategy_name": "grid",
           "signal_type": "open", "order_id": "x", "is_close_signal": False,
           "pos_side": "short", "order_type": "market", "prefetched_ticker": None}
    order_data = {"quantity": 0.009, "trace_id": "t1", "symbol": "ETH-USDT-SWAP"}

    await ex._run_post_trade(order_data, ctx, {}, "exch-id")

    assert captured["quantity"] == 0.008


@pytest.mark.asyncio
async def test_post_trade_falls_back_to_ctx_quantity_when_no_correction():
    """纠正未发生（fill_sz<=0）时，落盘 quantity 不得丢——回退 ctx 原值。"""
    captured = {}
    ex = _make_executor(captured)

    async def _no_correction(order_data, result, order_type, symbol, exchange_order_id):
        return (0.0, 0.0, "filled")  # 不写 order_data["quantity"]

    ex._resolve_fill_info = _no_correction
    ctx = {"symbol": "ETH-USDT-SWAP", "direction": "short", "price": 1801.71,
           "quantity": 0.009, "leverage": 5, "strategy_name": "grid",
           "signal_type": "open", "order_id": "x", "is_close_signal": False,
           "pos_side": "short", "order_type": "market", "prefetched_ticker": None}
    order_data = {"quantity": 0.009, "trace_id": "t1", "symbol": "ETH-USDT-SWAP"}

    await ex._run_post_trade(order_data, ctx, {}, "exch-id")

    assert captured["quantity"] == 0.009
