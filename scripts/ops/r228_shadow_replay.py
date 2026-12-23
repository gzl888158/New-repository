"""Offline shadow replay: run the same ARB/SUI real-fault inputs under the selected checkout.

Usage: cd <checkout>; python _r228_shadow_replay.py <out.json>
Old checkout (pre-r228) uses legacy alias; new checkout wires FillLedgerRuntime.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock

ROOT = os.getcwd()
sys.path.insert(0, ROOT)

from data.sqlite_storage import SQLiteStorage
from data.trade_journal import TradeJournal
from execution.order_executor import OrderExecutor
from execution.order_queue import OrderQueue
from core.conditional_order_manager import ConditionalOrderManager
from core.local_client import LocalOKXClient


def _cfg(db_path, min_hold=10):
    return {
        "sqlite": {"db_path": str(db_path)},
        "trading": {"total_capital": 100.0, "min_hold_minutes": min_hold,
                    "trend_allocation": 1.0, "max_concurrent_positions": 12,
                    "taker_fee_rate": 0.0005},
        "execution": {"rate_limit": {"rest_requests_per_second": 10},
                      "retry_attempts": 2, "slippage_tolerance": 0.01,
                      "idempotency_enabled": False,
                      "dead_letter_persistence": {"enabled": False}},
        "adaptive_tp_sl": {"enabled": False},
    }


def _record(rec_id, symbol, side, qty, price, fees, margin):
    return {"id": rec_id, "symbol": symbol, "strategy_name": "trend", "side": side,
            "order_type": "limit", "signal_type": "trend_entry", "quantity": qty,
            "price": price, "filled_price": price, "leverage": 2, "margin": margin,
            "pnl": 0.0, "pnl_percent": 0.0, "fees": fees, "slippage_cost": 0.0,
            "funding_cost": 0.0, "spread_cost": 0.0, "status": "open",
            "exit_reason": "manual", "create_time": datetime.now() - timedelta(minutes=1),
            "trace_id": "trace-r228-shadow"}


def _setup(db_path, record):
    if os.path.exists(db_path):
        os.remove(db_path)
    cfg = _cfg(db_path)
    storage = SQLiteStorage(cfg)
    assert storage.save_trade_record(record)
    journal = TradeJournal(cfg, storage, None)
    runtime = None
    try:
        from data.fill_ledger import AuthoritativeFillLedger
        from data.fill_ledger_runtime import FillLedgerRuntime
        ledger = AuthoritativeFillLedger(db_path)
        runtime = FillLedgerRuntime(ledger, journal)
        journal.set_fill_runtime(runtime)
    except Exception:
        ledger = None
    return cfg, storage, journal, runtime, ledger


def _row(storage, symbol, rec_id):
    rows, _err = storage.get_trade_records_checked(symbol=symbol, limit=200)
    return next((dict(r) for r in rows if str(r.get("id")) == str(rec_id)), None)


def _trade(storage, tid):
    from sqlalchemy import text
    conn = storage.get_connection()
    try:
        r = conn.execute(text("SELECT trade_id,quantity,pnl_usdt,fees,exit_price,exit_reason "
                              "FROM trades WHERE trade_id=:tid"), {"tid": tid}).mappings().first()
        return dict(r) if r else None
    finally:
        conn.close()


async def _track_one(cfg, storage, journal, runtime, client, info, order_id, ord_dict):
    client.get_order = Mock(return_value=dict(info))
    ex = OrderExecutor(cfg, client, MagicMock(), storage, None, journal)
    ex.set_order_queue(OrderQueue(cfg))
    if runtime is not None:
        ex._fill_runtime = runtime
    ex._active_orders[order_id] = dict(ord_dict)
    await ex._track_active_orders()
    return ex


def _client(symbol):
    c = LocalOKXClient({"symbols": [symbol], "seed": 1}, seed=1)
    c.contracts_to_coins = lambda s, q: float(q)
    return c


async def scenario_arb(out_dir):
    symbol = "ARB-USDT-SWAP"
    rec = _record("4209680791607422977", symbol, "short", 51.0, 0.09954, 0.00253827, 2.53725)
    cfg, storage, journal, runtime, ledger = _setup(str(Path(out_dir) / "shadow_arb.db"), rec)
    client = _client(symbol)
    # 01:35 TP buy21coins, actual fee .001044225
    await _track_one(cfg, storage, journal, runtime, client,
                     {"state": "filled", "avgPx": "0.09945", "accFillSz": "21",
                      "fee": "-0.001044225", "pnl": "0.00189", "tradeId": "tp-trade",
                      "uTime": "1797960959220"},
                     "4209690694191394819",
                     {"symbol": symbol, "direction": "sell", "side": "buy", "pos_side": "short",
                      "price": 0.09945, "quantity": 21.0, "leverage": 2,
                      "strategy_name": "trend", "signal_type": "take_profit",
                      "order_type": "market", "order_id": "4209690694191394819",
                      "trace_id": "trace-r228-shadow", "reduce_only": True,
                      "exit_reason": "tp_tp1", "clOrdId": "cid-arb-tp",
                      "create_time": datetime.now()})
    after_tp = {"snapshot_qty": getattr(journal._open_positions.get(symbol), "quantity", None),
                "record": _row(storage, symbol, rec["id"]), "trade": _trade(storage, rec["id"])}
    # 04:28 algo SL 3 contracts=30 coins @.10272
    mgr = ConditionalOrderManager.__new__(ConditionalOrderManager)

    class _Cl:
        def contracts_to_coins(self, s, c):
            return float(c) * 10.0

    mgr._okx_client = _Cl()
    mgr._trade_journal = journal
    mgr._fill_quality_tracker = None
    mgr._exit_arbiter = None
    mgr._infer_strategy_for_symbol = lambda s: "trend"
    if runtime is not None:
        mgr._fill_runtime = runtime
    task = mgr._persist_algo_fill(
        symbol,
        {"algoId": "4209681287810363393", "side": "buy", "posSide": "short",
         "actualSide": "sl", "slTriggerPx": "0.10272"},
        {"ordId": "4210037261544960001", "side": "buy", "posSide": "short",
         "accFillSz": "3", "avgPx": "0.10272", "fee": "-0.0015408", "pnl": "-0.0954",
         "tradeId": "410327515", "lever": "2", "ordType": "market",
         "fillTime": "1797980887733"})
    if task is not None:
        await task
    fresh = _row(storage, symbol, rec["id"])

    class _Bills:
        def __init__(self):
            self.bills = [
                {"billId": "arb-s1", "instId": symbol, "side": "buy", "posSide": "short",
                 "subType": "5", "pnl": "-0.08586", "fee": "-0.00138672", "sz": "2.7",
                 "px": "0.10272", "ts": "1797980887733", "ordId": "4210037261544960001"},
                *[{"billId": f"arb-s{2+i}", "instId": symbol, "side": "buy", "posSide": "short",
                   "subType": "5", "pnl": "-0.00318", "fee": "-0.00005136", "sz": "0.1",
                   "px": "0.10272", "ts": "1797980887733", "ordId": "4210037261544960001"}
                  for i in range(3)],
                {"billId": "arb-tp", "instId": symbol, "side": "buy", "posSide": "short",
                 "subType": "5", "pnl": "0.00189", "fee": "-0.001044225", "sz": "2.1",
                 "px": "0.09945", "ts": "1797960959220", "ordId": "4209690694191394819"},
            ]

        def get_all_bills_paginated(self, **kw):
            return [dict(b) for b in self.bills]

        def coin_to_contracts(self, s, coins):
            return float(coins) * 0.1

    ex2 = OrderExecutor.__new__(OrderExecutor)
    ex2.okx_client = _Bills()
    ex2.sqlite_storage = storage
    ex2._trade_journal = journal
    ex2._fill_runtime = runtime
    ex2._consumed_ghost_bill_keys = set()
    if fresh is not None:
        await ex2._close_ghosts_with_bill_backfill({f"{symbol}:short": [fresh]})
    final_rec = _row(storage, symbol, rec["id"])
    result = {"before_ghost_record": fresh, "after_tp": after_tp,
              "final_record": final_rec, "final_trade": _trade(storage, rec["id"]),
              "snapshot_after": getattr(journal._open_positions.get(symbol), "quantity", None),
              "truth_pnl_usdt": -0.096095025, "truth_exit_fee": 0.002585025,
              "truth_record_fees": 0.005123295}
    if ledger is not None:
        result["ledger_stats"] = ledger.stats()
    return result


async def scenario_sui(out_dir):
    symbol = "SUI-USDT-SWAP"
    rec = _record("4210459049814896641", symbol, "long", 10.0, 0.5777, 0.0028885, 2.892)
    cfg, storage, journal, runtime, ledger = _setup(str(Path(out_dir) / "shadow_sui.db"), rec)
    client = _client(symbol)
    # 08:01 sell 4 coins @.5777
    await _track_one(cfg, storage, journal, runtime, client,
                     {"state": "filled", "avgPx": "0.5777", "accFillSz": "4",
                      "fee": "-0.0011554", "pnl": "0.0", "tradeId": "sui-t1", "uTime": "1"},
                     "4210466503965519873",
                     {"symbol": symbol, "direction": "sell", "side": "sell", "pos_side": "long",
                      "price": 0.5777, "quantity": 4.0, "leverage": 2,
                      "strategy_name": "trend", "signal_type": "take_profit",
                      "order_type": "market", "order_id": "4210466503965519873",
                      "trace_id": "trace-r228-shadow", "reduce_only": True,
                      "exit_reason": "tp_tp1", "clOrdId": "cid-sui-tp",
                      "create_time": datetime.now()})
    # 09:07 sell 6 coins @.5662
    await _track_one(cfg, storage, journal, runtime, client,
                     {"state": "filled", "avgPx": "0.5662", "accFillSz": "6",
                      "fee": "-0.0016986", "pnl": "-0.069", "tradeId": "sui-t2", "uTime": "2"},
                     "4210599437062090753",
                     {"symbol": symbol, "direction": "sell", "side": "sell", "pos_side": "long",
                      "price": 0.5662, "quantity": 6.0, "leverage": 2,
                      "strategy_name": "trend", "signal_type": "stop_loss",
                      "order_type": "market", "order_id": "4210599437062090753",
                      "trace_id": "trace-r228-shadow", "reduce_only": True,
                      "exit_reason": "stop_loss", "clOrdId": "cid-sui-sl",
                      "create_time": datetime.now()})
    fresh = _row(storage, symbol, rec["id"])

    class _Bills:
        def __init__(self):
            self.bills = [{"billId": "sui-s1", "instId": symbol, "side": "sell",
                           "posSide": "long", "subType": "5", "pnl": "-0.069",
                           "fee": "-0.0016986", "sz": "6", "px": "0.5662",
                           "ts": str(int((datetime.now() - timedelta(minutes=1)).timestamp() * 1000)),
                           "ordId": "4210599437062090753"}]

        def get_all_bills_paginated(self, **kw):
            return [dict(b) for b in self.bills]

        def coin_to_contracts(self, s, coins):
            return float(coins)

    ex2 = OrderExecutor.__new__(OrderExecutor)
    ex2.okx_client = _Bills()
    ex2.sqlite_storage = storage
    ex2._trade_journal = journal
    ex2._fill_runtime = runtime
    ex2._consumed_ghost_bill_keys = set()
    if fresh is not None:
        await ex2._close_ghosts_with_bill_backfill({f"{symbol}:long": [fresh]})
    final_rec = _row(storage, symbol, rec["id"])
    result = {"before_ghost_record": fresh, "final_record": final_rec,
              "final_trade": _trade(storage, rec["id"]),
              "snapshot_after": getattr(journal._open_positions.get(symbol), "quantity", None),
              "truth_pnl_usdt": -0.071854, "truth_exit_fee": 0.002854,
              "truth_record_fees": 0.0057425}
    if ledger is not None:
        result["ledger_stats"] = ledger.stats()
    return result


async def main():
    out_path = sys.argv[1]
    out_dir = str(Path(out_path).resolve().parent / ("_r228_shadow_tmp_" + str(os.getpid())))
    os.makedirs(out_dir, exist_ok=True)
    out = {"root": ROOT, "arb": await scenario_arb(out_dir), "sui": await scenario_sui(out_dir)}
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps(out, ensure_ascii=False, default=str)[:1800])


if __name__ == "__main__":
    asyncio.run(main())
