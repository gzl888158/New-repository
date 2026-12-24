# -*- coding: utf-8 -*-
"""r249: r487 floor-up must test the notional AFTER lot rounding.

Live first post-flat ema_trend ETH signal (2026-12-24 20:11:10):
raw qty=0.00384263 @1562.98 passed initial min-notional 5U, but lot rounding
down produced 0.03 contracts = 0.003 ETH, notional 4.69U <5U. The old check
used the unrounded quantity and did not floor up, so _post_reduction_recheck
rejected its own rounded result. This keeps r487's no-micro-trade guarantee
while judging it on the quantity that would actually be submitted.
"""
import math
from unittest.mock import AsyncMock, MagicMock

import pytest

from execution.order_executor import OrderExecutor


def _executor(*, round_up_result=None):
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._get_min_notional = MagicMock(return_value=5.0)
    ex._round_quantity_to_lot_checked = MagicMock()
    ex._contracts_to_coins_checked = MagicMock(side_effect=lambda symbol, contracts: contracts / 10.0)

    def fake_round(symbol, quantity, round_up):
        if round_up and round_up_result is not None:
            return round_up_result
        # ETH-like fixture: 10 contracts per coin, 0.01-contract lot step.
        steps = (quantity * 10.0) / 0.01
        rounded = (math.ceil(steps - 1e-9) if round_up else math.floor(steps + 1e-9)) * 0.01
        return round(rounded, 10)

    ex._round_quantity_to_lot_checked.side_effect = fake_round
    ex._order_queue = MagicMock()
    ex._order_queue.update_order_status = AsyncMock()
    ex._lifecycle_manager = MagicMock()
    ex._lifecycle_manager.update_status = AsyncMock()
    ex._persist_order_rejected_async = AsyncMock()
    return ex


@pytest.mark.asyncio
async def test_live_eth_incident_rounds_up_to_meet_min_notional_on_actual_quantity():
    ex = _executor()
    order = {"quantity": 0.00384263, "symbol": "ETH-USDT-SWAP", "strategy_name": "ema_trend"}
    out = await ex._post_reduction_recheck(order, "ETH-USDT-SWAP", 1562.98, 0.00384263, "ema_trend", "ORD1")
    assert out == pytest.approx(0.004)
    assert order["quantity"] == pytest.approx(0.004)
    assert out * 1562.98 >= 5.0
    ex._persist_order_rejected_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_raw_quantity_below_floor_also_gets_min_notional_lot():
    ex = _executor()
    order = {"quantity": 0.003}
    out = await ex._post_reduction_recheck(order, "ETH-USDT-SWAP", 1563.0, 0.003, "ema_trend", "ORD2")
    assert out == pytest.approx(0.004)
    assert out * 1563.0 >= 5.0


@pytest.mark.asyncio
async def test_rounded_quantity_already_above_floor_is_not_unnecessarily_inflated():
    ex = _executor()
    order = {"quantity": 0.0089}
    out = await ex._post_reduction_recheck(order, "ETH-USDT-SWAP", 1563.0, 0.0089, "ema_trend", "ORD3")
    assert out == pytest.approx(0.008)
    assert ex._round_quantity_to_lot_checked.call_count == 1


@pytest.mark.asyncio
async def test_still_below_floor_after_round_up_stays_rejected():
    ex = _executor(round_up_result=0.03)  # impossible/too-coarse lot still gives only 0.003 ETH
    order = {"quantity": 0.00384263}
    out = await ex._post_reduction_recheck(order, "ETH-USDT-SWAP", 1562.98, 0.00384263, "ema_trend", "ORD4")
    assert out is None
    ex._persist_order_rejected_async.assert_awaited_once_with(order)
    ex._order_queue.update_order_status.assert_awaited_once_with("ORD4", "failed")
