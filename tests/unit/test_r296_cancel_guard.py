"""r296 P2-5 撤单未成交入场单不落 open 记录（ghost_close 源头修复）测试。"""
from unittest.mock import AsyncMock, Mock

import pytest

from execution.order_executor import OrderExecutor
from execution.order_executor._r296_cancel_guard import handle_canceled_unfilled


def _ctx():
    return {
        "symbol": "XRP-USDT-SWAP", "direction": "long", "price": 0.7676,
        "quantity": 7.0, "leverage": 2, "strategy_name": "grid",
        "signal_type": "grid_trade", "order_id": "ORD1",
        "is_close_signal": False, "pos_side": "long",
        "order_type": "post_only", "prefetched_ticker": None,
    }


@pytest.mark.parametrize("state,fill_sz,fill_px,is_close,expected", [
    ("canceled", 0.0, 0.0, False, True),
    ("cancelled", 0.0, 0.0, False, True),
    ("canceled", 1.0, 0.0, False, False),
    ("canceled", 0.0, 0.76, False, False),
    ("canceled", 0.0, 0.0, True, False),
    ("live", 0.0, 0.0, False, False),
    ("", 0.0, 0.0, False, False),
])
def test_handle_canceled_unfilled_matrix(state, fill_sz, fill_px, is_close, expected):
    assert handle_canceled_unfilled(state, fill_sz, fill_px, is_close, "XRP-USDT-SWAP", "1") is expected


@pytest.mark.asyncio
async def test_canceled_unfilled_entry_skips_trade_record_and_defer():
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._record_post_submit_bookkeeping = AsyncMock()
    ex._resolve_fill_info = AsyncMock(return_value=(0.0, 0.0, "canceled"))
    ex._backfill_fill_from_positions = AsyncMock(return_value=True)
    ex._defer_conditional = Mock()
    ex._run_post_order_operations = AsyncMock()
    await ex._run_post_trade({"trace_id": "evt-x"}, _ctx(), {}, "4226067458144579585")
    ex._run_post_order_operations.assert_not_awaited()
    ex._defer_conditional.assert_not_called()


@pytest.mark.asyncio
async def test_live_unfilled_entry_still_runs_post_ops():
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._record_post_submit_bookkeeping = AsyncMock()
    ex._resolve_fill_info = AsyncMock(return_value=(0.0, 0.0, "live"))
    ex._backfill_fill_from_positions = AsyncMock(return_value=True)
    ex._defer_conditional = Mock()
    ex._run_post_order_operations = AsyncMock()
    await ex._run_post_trade({"trace_id": "evt-y"}, _ctx(), {}, "ord-live")
    ex._defer_conditional.assert_called_once()
    ex._run_post_order_operations.assert_awaited_once()
