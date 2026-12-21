"""r200：在途引擎平仓单不得被 ghost_close 抢跑平账。

复现实盘 12-21 11:50: XRP 空单动态止损市价单 11:50:27 已在交易所成交，
持仓先归零；OrderExecutor 成交跟踪 11:50:30 才处理，期间 11:50:28 对账
把本地 open 记录写成 ghost_close+pnl=0。修复后对账须延后到平仓单回执处理。
"""
import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from execution.order_executor import OrderExecutor
from kernel.ghost_close_guard import (
    closing_order_target,
    collect_closing_targets,
    has_inflight_close,
)


@pytest.mark.parametrize(
    "info,exchange_pending,expected",
    [
        ({"symbol": "XRP-USDT-SWAP", "direction": "buy", "pos_side": "short",
          "reduce_only": True}, False, ("XRP-USDT-SWAP", "short")),
        ({"symbol": "ARB-USDT-SWAP", "direction": "sell", "pos_side": "long",
          "reduce_only": True}, False, ("ARB-USDT-SWAP", "long")),
        # GlobalRisk 旧口径只给 direction=平仓动作，没给 pos_side：卖=平多，买=平空。
        ({"symbol": "XRP-USDT-SWAP", "direction": "sell", "reduce_only": True},
         False, ("XRP-USDT-SWAP", "long")),
        ({"symbol": "XRP-USDT-SWAP", "direction": "buy", "reduce_only": True},
         False, ("XRP-USDT-SWAP", "short")),
        # direction=long/short 在某些调用方表示被平持仓方向。
        ({"symbol": "SUI-USDT-SWAP", "direction": "long", "reduce_only": True},
         False, ("SUI-USDT-SWAP", "long")),
        # 无法判定方向：返回 None，调用方按 wildcard 保守延后整 symbol。
        ({"symbol": "BTC-USDT-SWAP", "direction": "close", "reduce_only": True},
         False, ("BTC-USDT-SWAP", None)),
        # 交易所挂单：OKX 字段是 instId/side/posSide/reduceOnly（布尔常为字符串）。
        ({"instId": "XRP-USDT-SWAP", "side": "buy", "posSide": "net",
          "reduceOnly": "true"}, True, ("XRP-USDT-SWAP", "short")),
        ({"instId": "XRP-USDT-SWAP", "side": "sell", "posSide": "long",
          "reduceOnly": True}, True, ("XRP-USDT-SWAP", "long")),
    ],
)
def test_closing_order_target_maps_engine_and_exchange_shapes(info, exchange_pending, expected):
    assert closing_order_target(info, exchange_pending=exchange_pending) == expected


def test_opening_and_reduceonly_false_orders_are_not_close_guards():
    assert closing_order_target({"symbol": "XRP-USDT-SWAP", "direction": "short",
                                 "reduce_only": False, "signal_type": "trend_entry"}) is None
    assert closing_order_target({"instId": "XRP-USDT-SWAP", "side": "sell",
                                 "posSide": "net", "reduceOnly": "false"},
                                exchange_pending=True) is None
    # 交易所 pending 只承认 reduceOnly，不能凭 direction/信号名误把挂开仓当平仓。
    assert closing_order_target({"instId": "XRP-USDT-SWAP", "side": "sell",
                                 "posSide": "net"}, exchange_pending=True) is None


def test_signal_type_close_fallback_still_recognized_for_local_order_data():
    target = closing_order_target({"symbol": "XRP-USDT-SWAP", "direction": "sell",
                                   "reduce_only": False, "signal_type": "dynamic_stop_loss"})
    assert target == ("XRP-USDT-SWAP", "long")


def test_collect_and_match_by_symbol_and_position_side():
    active = {
        "entry": {"symbol": "XRP-USDT-SWAP", "direction": "short", "reduce_only": False},
        "close": {"symbol": "XRP-USDT-SWAP", "direction": "buy", "pos_side": "short",
                  "reduce_only": True},
    }
    pending = [{"instId": "ARB-USDT-SWAP", "side": "sell", "posSide": "long",
                "reduceOnly": True}]
    targets = collect_closing_targets(active, pending)
    assert targets == {("XRP-USDT-SWAP", "short"), ("ARB-USDT-SWAP", "long")}
    xrp_short = {"symbol": "XRP-USDT-SWAP", "side": "short"}
    xrp_long = {"symbol": "XRP-USDT-SWAP", "side": "long"}
    arb_long_legacy = {"symbol": "ARB-USDT-SWAP", "side": "buy"}  # 开仓 buy=做多
    assert has_inflight_close(xrp_short, targets) is True
    assert has_inflight_close(xrp_long, targets) is False   # 不误延后反向腿
    assert has_inflight_close(arb_long_legacy, targets) is True
    assert has_inflight_close({"symbol": "DOGE-USDT-SWAP", "side": "long"}, targets) is False


def test_unknown_close_side_is_conservative_wildcard_and_set_shape_is_safe():
    assert collect_closing_targets(set()) == set()  # 旧单测用 set 形态的 _active_orders
    wildcard = collect_closing_targets({"c": {"symbol": "BTC-USDT-SWAP",
                                               "direction": "close", "reduce_only": True}})
    assert wildcard == {("BTC-USDT-SWAP", None)}
    assert has_inflight_close({"symbol": "BTC-USDT-SWAP", "side": "long"}, wildcard) is True
    assert has_inflight_close({"symbol": "BTC-USDT-SWAP", "side": "short"}, wildcard) is True


class _FakeStorage:
    def __init__(self, open_records):
        self.open_records = open_records
        self.updates = []

    def get_trade_records_by_status(self, status):
        return self.open_records

    def update_trade_record(self, rec_id, update):
        self.updates.append((rec_id, update))

    def get_latest_position_history(self, symbol, side):
        return None

    def get_latest_open_record(self, symbol):
        return None


class _FakeRedis:
    def set_position(self, p):
        pass

    def set_account_info(self, a):
        pass


def _build_executor(open_records, active_orders=None, live_orders=None):
    executor = OrderExecutor.__new__(OrderExecutor)

    async def _noop_async():
        return None

    executor.okx_client = SimpleNamespace(
        get_positions=lambda: [],
        get_orders=lambda: list(live_orders or []),
        get_all_bills_paginated=lambda **kw: [],
        _parse_position=lambda pd: None,
        get_account_info=lambda: None,
        get_account_info_async=_noop_async,
    )
    storage = _FakeStorage(open_records)
    executor.redis_cache = _FakeRedis()
    executor.sqlite_storage = storage
    executor._active_orders = dict(active_orders or {})
    executor._position_strategy_map = {}
    executor._stop_managers = {}
    executor._position_entry_time = {}
    return executor, storage


def _xrp_short_open():
    return {
        "id": "entry-xrp-1", "symbol": "XRP-USDT-SWAP", "side": "short",
        "quantity": "7.0", "filled_price": "0.7648", "create_time": datetime.now(),
    }


def test_reconcile_defers_ghost_close_while_local_close_order_is_inflight_then_closes():
    executor, storage = _build_executor(
        [_xrp_short_open()],
        active_orders={
            "close-xrp-1": {
                "symbol": "XRP-USDT-SWAP", "direction": "buy", "pos_side": "short",
                "reduce_only": True, "signal_type": "dynamic_tp2_sl_uplift_stop",
                "strategy_name": "trend", "status": "pending",
            },
        },
    )
    asyncio.run(executor._reconcile_positions())
    assert storage.updates == [], "平仓单在途（交易所已无仓、回执未处理）不得抢跑 ghost_close"

    # 成交回报已处理/终态清理后，若持仓确实仍未平掉，下一轮正常 ghost_close 不受阻。
    executor._active_orders.clear()
    asyncio.run(executor._reconcile_positions())
    assert len(storage.updates) == 1
    rec_id, update = storage.updates[0]
    assert rec_id == "entry-xrp-1"
    assert update["exit_reason"] == "ghost_close"


def test_reconcile_defers_for_exchange_pending_reduceonly_missing_from_memory():
    executor, storage = _build_executor(
        [_xrp_short_open()],
        active_orders={},
        live_orders=[{
            "ordId": "close-live-1", "instId": "XRP-USDT-SWAP", "side": "buy",
            "posSide": "short", "reduceOnly": "true", "state": "live",
        }],
    )
    asyncio.run(executor._reconcile_positions())
    assert storage.updates == []


def test_reconcile_still_closes_opposite_leg_not_covered_by_close_order():
    record = {"id": "entry-long-1", "symbol": "XRP-USDT-SWAP", "side": "long",
              "quantity": "7.0", "filled_price": "0.7648", "create_time": datetime.now()}
    executor, storage = _build_executor(
        [record],
        active_orders={
            "close-short-1": {"symbol": "XRP-USDT-SWAP", "direction": "buy",
                              "pos_side": "short", "reduce_only": True},
        },
    )
    asyncio.run(executor._reconcile_positions())
    assert len(storage.updates) == 1
    assert storage.updates[0][1]["exit_reason"] == "ghost_close"


def test_reconcile_still_closes_when_only_unrelated_opening_order_is_active():
    executor, storage = _build_executor(
        [_xrp_short_open()],
        active_orders={"new-open-1": {"symbol": "XRP-USDT-SWAP", "direction": "short",
                                      "reduce_only": False, "signal_type": "trend_entry"}},
    )
    asyncio.run(executor._reconcile_positions())
    assert len(storage.updates) == 1
    assert storage.updates[0][1]["exit_reason"] == "ghost_close"
