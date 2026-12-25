"""r231: live XRP conditional-order oversubscription replay and fixes.

Evidence 2026-12-23: position 0.04 contracts (4 coins) after TP1,
but 4 live reduceOnly algos: SL 7 coins + TPs 2/3/3 coins = 15 coins.
Heartbeat ran before post-fill staged TP placement finished and added an extra
adaptive TP; manager stored unrounded requested qty (3.5 vs actual 0.03ct=3);
sync never refreshed existing ids; partial fills never right-sized TP/SL.
"""
import asyncio
import math
import time
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from core.conditional_order_manager import (
    ConditionalOrderManager, _plan_tp_quantity_trim,
)

SYM = "XRP-USDT-SWAP"
USDT = "USDT"


def _cfg():
    return {"conditional_order": {
        "sync_interval_sec": 15, "heartbeat_interval_sec": 15,
        "rate_limit_window_sec": 60, "rate_limit_max_per_window": 100,
        "heartbeat_post_fill_grace_sec": 90,
    }, "sl_sync": {"enabled": True, "min_step_pct": 0.0015, "min_interval_seconds": 60}}


def _client(net=7.0):
    okx = Mock()
    # XRP ctVal=100 coins/contract, lot=0.01 contract (1 coin)
    okx.contracts_to_coins = Mock(side_effect=lambda s, q: float(q) * 100.0)
    okx.coin_to_contracts = Mock(side_effect=lambda s, q: float(q) / 100.0)
    okx.round_quantity_to_lot = Mock(side_effect=lambda s, q, round_up=False:
                                     math.floor(float(q) / 0.01 + 1e-12) * 0.01)
    okx.get_instrument_info = Mock(return_value={"ctVal": "100", "lotSz": "0.01"})
    okx.validate_conditional_price = Mock(return_value=0.9)
    okx.get_ticker = Mock(return_value={"last": "0.773"})
    okx.get_algo_orders_async = AsyncMock(return_value=[])
    okx.cancel_algo_order = Mock(return_value=True)
    okx.place_order = Mock(side_effect=[{"algoId": "TP-NEW"}, {"algoId": "SL-NEW"}])
    okx.get_positions_checked = Mock(return_value=[{
        "instId": SYM, "posSide": "long", "pos": "0.04", "lever": "2",
        "avgPx": "0.775", "markPx": "0.773", "cTime": str(int((time.time() - 3600) * 1000)),
    }])
    return okx


def _com(okx=None, load=True):
    if okx is None:
        okx = _client()
    # Always bypass real data/conditional_orders.json in unit tests.
    with patch.object(ConditionalOrderManager, "_load_active_orders", lambda self: None):
        com = ConditionalOrderManager(_cfg(), okx, Mock())
    com._save_active_orders = Mock()
    com._validate_placement_async = AsyncMock()
    com._get_net_position_for_symbol = AsyncMock(return_value=float(okx.get_instrument_info.return_value["ctVal"]) and 4.0)
    return com, okx


def _seed(com, oid, typ, price, qty, side="long"):
    com._active_orders[oid] = {"symbol": SYM, "side": side, "type": typ,
                               "price": price, "quantity": qty, "leverage": 2,
                               "is_algo": True}


def _live_orders(com):
    _seed(com, "TP-NEAR", "take_profit", 0.7797, 2.0)
    _seed(com, "TP-MID", "take_profit", 0.7855, 3.0)
    _seed(com, "TP-FAR", "take_profit", 0.8066, 3.0)
    _seed(com, "SL-OLD", "stop_loss", 0.7501, 7.000000000000001)


def test_r231_plan_tp_trim_live_reduced_position_keeps_near_then_shrinks_mid():
    orders = [
        ("TP-FAR", {"price": 0.8066, "quantity": 3.0}),
        ("TP-MID", {"price": 0.7855, "quantity": 3.0}),
        ("TP-NEAR", {"price": 0.7797, "quantity": 2.0}),
    ]
    plan = _plan_tp_quantity_trim(orders, 4.0, 0.775)
    assert plan == pytest.approx({"TP-MID": 2.0, "TP-FAR": 0.0})
    assert "TP-NEAR" not in plan
    # Once truly flat all hanging TPs are cancelled.
    assert _plan_tp_quantity_trim(orders, 0.0, 0.775) == {
        "TP-FAR": 0.0, "TP-MID": 0.0, "TP-NEAR": 0.0}


@pytest.mark.asyncio
async def test_r231_place_take_profit_stores_executable_rounded_quantity():
    com, okx = _com()
    com._get_net_position_for_symbol = AsyncMock(return_value=7.0)
    oid = await com.place_take_profit(SYM, "long", 3.5, 0.8066, 2)
    await asyncio.sleep(0)
    assert oid == "TP-NEW"
    sent = okx.place_order.call_args.kwargs
    assert sent["quantity"] == pytest.approx(3.5), "request path keeps legacy qty; OKX rounds the lot itself"
    assert com._active_orders[oid]["quantity"] == pytest.approx(3.0), "cache must store actual, not requested 3.5"
    assert com._normalize_algo_quantity(SYM, 3.5) == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_r231_reconcile_live_xrp_oversubscription_failclosed():
    com, okx = _com()
    _live_orders(com)
    calls = []
    new_tp = "TP-MID-NEW"
    new_sl = "SL-4-NEW"

    async def _place_tp(**kw):
        calls.append(("place_tp", kw["quantity"], kw["trigger_price"], kw.get("replace_existing")))
        com._active_orders[new_tp] = {"symbol": SYM, "side": "long", "type": "take_profit",
                                      "price": kw["trigger_price"], "quantity": kw["quantity"],
                                      "leverage": kw["leverage"], "is_algo": True}
        return new_tp

    async def _place_sl(**kw):
        calls.append(("place_sl", kw["quantity"], kw["trigger_price"], kw.get("replace_existing")))
        com._active_orders[new_sl] = {"symbol": SYM, "side": "long", "type": "stop_loss",
                                      "price": kw["trigger_price"], "quantity": kw["quantity"],
                                      "leverage": kw["leverage"], "is_algo": True}
        return new_sl

    def _cancel(symbol, oid):
        calls.append(("cancel", oid))
        return bool(com._active_orders.pop(oid, None))

    com.place_take_profit = AsyncMock(side_effect=_place_tp)
    com.place_stop_loss = AsyncMock(side_effect=_place_sl)
    com.cancel_conditional_order = Mock(side_effect=_cancel)
    stats = await com.reconcile_protection_for_position(SYM, "long", 4.0, 0.775)
    assert stats == {"tp_replaced": 1, "tp_cancelled": 1,
                     "sl_replaced": 1, "sl_cancelled": 1, "errors": 0}
    assert ("place_tp", pytest.approx(2.0), 0.7855, True) in calls
    assert calls.index(("cancel", "TP-MID")) > next(i for i, c in enumerate(calls) if c[0] == "place_tp")
    assert ("cancel", "TP-FAR") in calls
    assert ("cancel", "TP-NEAR") not in calls
    assert ("place_sl", pytest.approx(4.0), pytest.approx(0.7501), True) in calls
    assert calls.index(("cancel", "SL-OLD")) > next(i for i, c in enumerate(calls) if c[0] == "place_sl")
    tps = [v for v in com._active_orders.values() if v["type"] == "take_profit"]
    sl = [v for v in com._active_orders.values() if v["type"] == "stop_loss"]
    assert sum(v["quantity"] for v in tps) == pytest.approx(4.0)
    assert sum(v["quantity"] for v in sl) == pytest.approx(4.0)


@pytest.mark.asyncio
async def test_r231_reconcile_sl_replacement_failure_keeps_old_sl():
    com, okx = _com()
    _seed(com, "SL-OLD", "stop_loss", 0.7501, 7.0)
    com.place_stop_loss = AsyncMock(return_value=None)
    com.cancel_conditional_order = Mock(return_value=True)
    stats = await com.reconcile_protection_for_position(SYM, "long", 4.0, 0.775)
    assert stats["sl_replaced"] == 0 and stats["errors"] == 1
    assert "SL-OLD" in com._active_orders, "protection must never be cancelled before replacement succeeds"
    com.cancel_conditional_order.assert_not_called()


@pytest.mark.asyncio
async def test_r231_sync_refreshes_existing_exchange_truth_and_side():
    com, okx = _com()
    _seed(com, "TP-FAR", "take_profit", 0.8066, 3.5)
    okx.get_algo_orders_async.return_value = [{
        "algoId": "TP-FAR", "instId": SYM, "posSide": "net", "side": "sell",
        "tpTriggerPx": "0.8066", "slTriggerPx": "", "sz": "0.03",
        "state": "live", "cTime": str(int((time.time() - 100) * 1000)),
        "algoClOrdId": "takeprofitXRPlongTEST",
    }]
    with patch("core.conditional_order_manager.is_protected_symbol", return_value=False), \
         patch("core.conditional_order_manager.ForeignAlgoScope") as scope:
        scope.return_value.own_only.side_effect = lambda orders, quiet=True: list(orders)
        scope.return_value.skipped_ids = []
        assert await com._sync_with_exchange() is True
    row = com._active_orders["TP-FAR"]
    assert row["quantity"] == pytest.approx(3.0), "exchange 0.03ct -> 3 coins, not stale 3.5"
    assert row["side"] == "long", "net posSide must be mapped from reduceOnly sell side"
    assert row["leverage"] == 2, "missing lever in algo response must not reset 2x to 1x"


@pytest.mark.asyncio
async def test_r231_heartbeat_skips_fresh_position_and_does_not_duplicate_tp():
    com, okx = _com()
    com._heartbeat_enabled = True
    com._sync_with_exchange = AsyncMock(return_value=True)
    com._scan_position_age = Mock()
    com._heartbeat_restore_blocked = Mock(return_value=False)
    com.place_take_profit = AsyncMock(return_value="DUP")
    com.place_stop_loss = AsyncMock(return_value="DUP-SL")
    okx.get_positions_checked.return_value = [{
        "instId": SYM, "posSide": "long", "pos": "0.07", "lever": "2",
        "avgPx": "0.775", "markPx": "0.775", "cTime": str(int((time.time() - 5) * 1000)),
    }]
    with patch("core.conditional_order_manager.is_protected_symbol", return_value=False):
        restored = await com.heartbeat_check()
    assert restored == 0
    com.place_take_profit.assert_not_awaited()
    com.place_stop_loss.assert_not_awaited()


@pytest.mark.asyncio
async def test_r251_concurrent_heartbeat_callers_are_serialized():
    """r251: 15s heartbeat loop + scheduler monitor overlapped during proxy recovery.

    Both snapshots saw the same old TP/SL and each placed a replacement, leaving
    duplicate reduceOnly orders. The whole public heartbeat must serialize.
    This test pauses inside reconciliation so overlap is deterministic.
    """
    com, okx = _com()
    _live_orders(com)
    com._heartbeat_enabled = True
    com._sync_with_exchange = AsyncMock(return_value=True)
    active = 0
    max_active = 0
    calls = []

    async def _slow_reconcile(*args, **kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        calls.append(args)
        await asyncio.sleep(0.05)
        active -= 1
        return {"tp_replaced": 0, "tp_cancelled": 0,
                "sl_replaced": 0, "sl_cancelled": 0, "errors": 0}

    com.reconcile_protection_for_position = AsyncMock(side_effect=_slow_reconcile)
    com._heartbeat_restore_blocked = Mock(return_value=False)
    com.place_take_profit = AsyncMock(wraps=com.place_take_profit)
    com.place_stop_loss = AsyncMock(wraps=com.place_stop_loss)
    with patch("core.conditional_order_manager.is_protected_symbol", return_value=False):
        result = await asyncio.gather(com.heartbeat_check(), com.heartbeat_check())
    assert result == [0, 0]
    assert len(calls) == 2
    assert max_active == 1, "overlapping heartbeat cycles saw the same old protection snapshot"
    com.place_take_profit.assert_not_awaited()
    com.place_stop_loss.assert_not_awaited()


@pytest.mark.asyncio
async def test_r252_heartbeat_rechecks_position_after_slow_algo_sync():
    """Live r251 found stale net=0.003 after two rapid exits had left 0.001.

    The only read happened before _sync_with_exchange; right-sizing must use
    position truth fetched after that slow sync.
    """
    com, okx = _com()
    _live_orders(com)
    com._heartbeat_enabled = True
    com._sync_with_exchange = AsyncMock(return_value=True)
    old = [{"instId": SYM, "posSide": "long", "pos": "0.03", "lever": "2",
            "avgPx": "0.775", "markPx": "0.773",
            "cTime": str(int((time.time() - 3600) * 1000))}]
    fresh = [dict(old[0], pos="0.01")]
    okx.get_positions_checked.side_effect = [old, fresh]
    com._heartbeat_restore_blocked = Mock(return_value=False)
    com.reconcile_protection_for_position = AsyncMock(return_value={
        "tp_replaced": 0, "tp_cancelled": 0, "sl_replaced": 0,
        "sl_cancelled": 0, "errors": 0})
    with patch("core.conditional_order_manager.is_protected_symbol", return_value=False):
        restored = await com.heartbeat_check()
    assert restored == 0
    assert okx.get_positions_checked.call_count == 2
    assert com.reconcile_protection_for_position.await_count == 1
    args = com.reconcile_protection_for_position.await_args.args
    assert args[2] == pytest.approx(1.0), "must reconcile against fresh 0.01ct=1coin, not stale 3coins"


@pytest.mark.asyncio
async def test_r252_heartbeat_skips_reconcile_if_post_sync_refresh_unknown():
    com, okx = _com()
    _live_orders(com)
    com._heartbeat_enabled = True
    com._sync_with_exchange = AsyncMock(return_value=True)
    old = [{"instId": SYM, "posSide": "long", "pos": "0.03", "lever": "2",
            "avgPx": "0.775", "markPx": "0.773",
            "cTime": str(int((time.time() - 3600) * 1000))}]
    okx.get_positions_checked.side_effect = [old, None]
    com._heartbeat_restore_blocked = Mock(return_value=False)
    com.reconcile_protection_for_position = AsyncMock()
    com.place_take_profit = AsyncMock()
    com.place_stop_loss = AsyncMock()
    with patch("core.conditional_order_manager.is_protected_symbol", return_value=False):
        restored = await com.heartbeat_check()
    assert restored == 0
    com.reconcile_protection_for_position.assert_not_awaited()
    com.place_take_profit.assert_not_awaited()
    com.place_stop_loss.assert_not_awaited()


@pytest.mark.asyncio
async def test_r255_duplicate_exchange_positions_for_symbol_side_are_left_untouched():
    """r254 post-start P0: manual cross BTC and bot isolated BTC shared symbol+side.

    r231 iterated both entries and alternately right-sized the single bot SL
    to 0.0002 / 0.0432, cancelling the stop that covered the manual cross leg.
    Heartbeat must fail closed and not mutate either protection while ambiguous.
    """
    com, okx = _com()
    _live_orders(com)
    com._heartbeat_enabled = True
    com._sync_with_exchange = AsyncMock(return_value=True)
    com._heartbeat_restore_blocked = Mock(return_value=False)
    base = {"instId": SYM, "posSide": "long", "lever": "2",
            "avgPx": "0.775", "markPx": "0.773",
            "cTime": str(int((time.time() - 3600) * 1000))}
    okx.get_positions_checked.return_value = [
        dict(base, pos="0.02", mgnMode="isolated"),
        dict(base, pos="4.32", mgnMode="cross"),
    ]
    com.reconcile_protection_for_position = AsyncMock()
    com.place_take_profit = AsyncMock()
    com.place_stop_loss = AsyncMock()
    with patch("core.conditional_order_manager.is_protected_symbol", return_value=False):
        restored = await com.heartbeat_check()
    assert restored == 0
    com.reconcile_protection_for_position.assert_not_awaited()
    com.place_take_profit.assert_not_awaited()
    com.place_stop_loss.assert_not_awaited()
