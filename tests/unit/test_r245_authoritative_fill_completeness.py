"""r245 W2: authoritative fill identity, missing-leg guard and completeness sweep."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from data.fill_completeness import normalize_okx_fill
from data.fill_ledger import AuthoritativeFillLedger
from data.fill_ledger_runtime import FillLedgerRuntime
from data.ghost_bill_ledger import apply_ghost_bills_with_ledger
from data.sqlite_storage import SQLiteStorage
from data.trade_journal import TradeJournal
from execution.order_executor import OrderExecutor
from kernel.pnl_bill_matching import build_bill_candidates_with_raw

SYM = "ARB-USDT-SWAP"


def _cfg(path):
    return {"sqlite": {"db_path": str(path)},
            "trading": {"total_capital": 100.0, "min_hold_minutes": 10,
                        "trend_allocation": 1.0, "max_concurrent_positions": 10}}


def _open_record(record_id="4214046094093168641", symbol=SYM, qty=52.0, price=0.10681,
                 fees=0.00277706, margin=2.77862, side="long"):
    return {
        "id": record_id, "symbol": symbol, "strategy_name": "trend", "side": side,
        "order_type": "limit", "signal_type": "trend_entry", "quantity": qty,
        "price": price, "filled_price": price, "leverage": 2, "margin": margin,
        "pnl": 0.0, "pnl_percent": 0.0, "fees": fees, "slippage_cost": 0.0,
        "funding_cost": 0.0, "spread_cost": 0.0, "status": "open",
        "exit_reason": "manual", "create_time": datetime.now() - timedelta(minutes=5),
        "trace_id": "trace-r245-w2",
    }


def _setup(tmp_path, record, symbol=SYM):
    path = str(tmp_path / "r245-w2.db")
    cfg = _cfg(path)
    storage = SQLiteStorage(cfg)
    assert storage.save_trade_record(record)
    journal = TradeJournal(cfg, storage, None)
    ledger = AuthoritativeFillLedger(path)
    runtime = FillLedgerRuntime(ledger, journal)
    journal.set_fill_runtime(runtime)
    return storage, journal, ledger, runtime


def _row(storage, table, key, value):
    conn = storage.get_connection()
    try:
        row = conn.execute(text(f"SELECT * FROM {table} WHERE {key}=:value"),
                           {"value": value}).mappings().first()
        return dict(row) if row else None
    finally:
        conn.close()


def _executor(runtime):
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._fill_runtime = runtime
    return ex


async def _track_close(runtime, order_id, trade_id, coin_qty, price, fee, gross, reason,
                       contracts):
    fill_data = {
        "trade_id": trade_id, "symbol": SYM, "strategy_name": "trend",
        "direction": "sell", "price": price, "quantity": coin_qty, "leverage": 2,
        "fees": fee, "authoritative_fill": True, "signal_type": reason,
        "exit_reason": reason, "is_close": True, "trace_id": "trace-r245-w2",
    }
    status = await _executor(runtime)._order_fill_via_ledger(
        runtime, order_id,
        {"pnl": str(gross), "accFillSz": str(contracts), "tradeId": trade_id,
         "uTime": str(int(datetime.now().timestamp() * 1000))}, fill_data)
    return status


@pytest.mark.asyncio
async def test_w2_incident_replay_blocks_estimate_close_then_claims_final_leg(tmp_path):
    rid = "4214046094093168641"
    rec = _open_record(rid)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    assert await _track_close(runtime, "4214050069555163137", "410797269",
                              21.0, 0.10695, 0.001122975, 0.00294, "tp_tp1", 2.1) == "records_synced"
    assert await _track_close(runtime, "4214057955651989505", "410798463",
                              20.0, 0.10749, 0.0010749, 0.0136, "take_profit", 2.0) == "records_synced"
    snap = journal._open_positions[SYM]
    assert snap.quantity == pytest.approx(11.0)
    assert snap.closed_quantity == pytest.approx(41.0)
    trades_before = _row(storage, "trades", "trade_id", rid)
    rec_before = _row(storage, "trade_records", "id", rid)

    # The old failure path: a pure model-estimated dynamic-stop close arrives
    # before the ledger-bearing order_tracking branch. It must be refused.
    refused = await journal._reduce_position(
        SYM, 0.1069, 11.0, 2, 0.00058795, "stop_loss", "trace-r245-w2")
    assert refused is False
    assert journal._open_positions[SYM].quantity == pytest.approx(11.0)
    assert _row(storage, "trades", "trade_id", rid) == trades_before
    assert _row(storage, "trade_records", "id", rid) == rec_before
    assert ledger.stats().get("records_synced") == 2
    assert journal.get_terminal_snapshot(rid) is None

    # The real final 11-coin fill arrives later through the same outbox.
    status = await _track_close(
        runtime, "4214101882899771393", "410799999",
        11.0, 0.10688, 0.00058784, 0.00077, "stop_loss", 1.1)
    assert status == "records_synced"
    assert SYM not in journal._open_positions
    final_rec = _row(storage, "trade_records", "id", rid)
    final_trade = _row(storage, "trades", "trade_id", rid)
    assert final_rec["status"] == "closed" and final_rec["quantity"] == pytest.approx(52.0)
    assert final_rec["exit_reason"] == "stop_loss"
    assert final_rec["pnl"] == pytest.approx(final_trade["pnl_usdt"])
    assert final_rec["pnl"] == pytest.approx(0.014524285)
    assert final_rec["fees"] == pytest.approx(0.005562775)
    assert final_trade["fees"] == pytest.approx(0.002785715)
    final_snap = journal.get_terminal_snapshot(rid)
    assert final_snap is not None and final_snap.is_terminal()
    assert final_snap.closed_quantity == pytest.approx(52.0)
    assert final_snap.realized_pnl_usdt == pytest.approx(0.014524285)
    rows = ledger.get_rows_by_ord(SYM, "4214101882899771393")
    assert len(rows) == 1 and rows[0]["status"] == "records_synced"
    assert len(ledger.get_rows_by_ord(SYM, "4214050069555163137")) == 1
    assert len(ledger.get_rows_by_ord(SYM, "4214057955651989505")) == 1


def test_w2_same_ord_different_fills_allowed_and_aggregate_requires_exact_cover(tmp_path):
    ledger = AuthoritativeFillLedger(str(tmp_path / "r245-identity.db"))
    common = dict(symbol=SYM, source="fills", px=0.1)
    first, _ = ledger.enqueue_claim(
        "okx_fill:multi-order:t1", gross=0.4, fee=0.01, size=4.0, coin_qty=4.0,
        ord_id="multi-order", trade_id="t1", **common)
    assert first
    # Same ordId, different tradeId: a second real fill must not be swallowed.
    second, _ = ledger.enqueue_claim(
        "okx_fill:multi-order:t2", gross=0.6, fee=0.02, size=6.0, coin_qty=6.0,
        ord_id="multi-order", trade_id="t2", **common)
    assert second
    # Duplicate detail by trade identity (even with another key/bill source) is rejected.
    duplicate, dup_row = ledger.enqueue_claim(
        "okx_bill:another-provider-key", symbol=SYM, source="ghost_bill", gross=0.6,
        fee=0.02, size=6.0, coin_qty=6.0, px=0.1, ord_id="multi-order", trade_id="t2")
    assert not duplicate and dup_row["_duplicate_of"]
    # An aggregate that exactly equals the detail sum is a duplicate, not additive.
    covered, covered_row = ledger.enqueue_claim(
        "okx_fill:multi-order:aggregate", symbol=SYM, source="order_tracking",
        gross=1.0, fee=0.03, size=10.0, coin_qty=10.0, px=0.1,
        ord_id="multi-order", trade_id="aggregate")
    assert not covered and covered_row.get("_covered_by_details") == 2
    assert "_coverage_conflict" not in covered_row
    # Partial detail coverage must not let an aggregate be booked on top.
    conflict, conflict_row = ledger.enqueue_claim(
        "okx_fill:partial-order:aggregate", symbol=SYM, source="order_tracking",
        gross=0.9, fee=0.03, size=9.0, coin_qty=9.0, px=0.1,
        ord_id="multi-order", trade_id="aggregate-again")
    assert not conflict and conflict_row.get("_coverage_conflict")
    assert ledger.get("okx_fill:partial-order:aggregate") is None
    assert len(ledger.get_rows_by_ord(SYM, "multi-order")) == 2


@pytest.mark.asyncio
async def test_w2_ghost_group_accepts_multiple_fills_same_order(tmp_path):
    rid = "r245-multi-ghost"
    rec = _open_record(rid, symbol="SUI-USDT-SWAP", qty=10.0, price=1.0,
                       fees=0.01, margin=5.0)
    storage, journal, ledger, _ = _setup(tmp_path, rec, symbol="SUI-USDT-SWAP")
    ts = str(int((datetime.now() - timedelta(minutes=1)).timestamp() * 1000))
    bills = [
        {"billId": "m-b1", "instId": "SUI-USDT-SWAP", "side": "sell", "posSide": "long",
         "subType": "5", "pnl": "0.20", "fee": "-0.01", "sz": "4", "px": "1.05",
         "ordId": "multi-ghost-order", "tradeId": "m-t1", "ts": ts},
        {"billId": "m-b2", "instId": "SUI-USDT-SWAP", "side": "sell", "posSide": "long",
         "subType": "5", "pnl": "0.30", "fee": "-0.02", "sz": "6", "px": "1.05",
         "ordId": "multi-ghost-order", "tradeId": "m-t2", "ts": str(int(ts) + 1)},
    ]
    cands = build_bill_candidates_with_raw(bills)
    res = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=rec,
        candidates=cands, indices=[0, 1], rate=1.0)
    assert res["status"] == "applied"
    assert res["delta_qty"] == pytest.approx(10.0)
    assert res["delta_pnl"] == pytest.approx(0.47)
    assert len(ledger.get_rows_by_ord("SUI-USDT-SWAP", "multi-ghost-order")) == 2
    closed = _row(storage, "trade_records", "id", rid)
    assert closed["status"] == "closed" and closed["quantity"] == pytest.approx(10.0)
    assert closed["pnl"] == pytest.approx(0.47)
    assert closed["fees"] == pytest.approx(0.04)
    replay = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=closed,
        candidates=cands, indices=[0, 1], rate=1.0)
    assert replay["status"] == "covered" and replay["delta_pnl"] == 0.0


@pytest.mark.asyncio
async def test_w2_completeness_sweep_recovers_two_missing_legs_exactly_once(tmp_path):
    rid = "r245-missing-legs"
    rec = _open_record(rid, symbol="SUI-USDT-SWAP", qty=10.0, price=1.0,
                       fees=0.01, margin=5.0)
    storage, journal, ledger, runtime = _setup(tmp_path, rec, symbol="SUI-USDT-SWAP")
    runtime._fill_audit_since_ms = 0
    ts = int((datetime.now() - timedelta(seconds=30)).timestamp() * 1000)
    fills = [
        {"instId": "SUI-USDT-SWAP", "side": "sell", "posSide": "long", "fillSz": "4",
         "fillPx": "1.05", "fillPnl": "0.20", "fee": "-0.01", "feeCcy": "USDT",
         "ordId": "missing-order", "tradeId": "miss-t1", "billId": "miss-b1", "ts": str(ts)},
        {"instId": "SUI-USDT-SWAP", "side": "sell", "posSide": "long", "fillSz": "6",
         "fillPx": "1.05", "fillPnl": "0.30", "fee": "-0.02", "feeCcy": "USDT",
         "ordId": "missing-order", "tradeId": "miss-t2", "billId": "miss-b2", "ts": str(ts + 1)},
    ]
    first = await runtime.audit_recent_fills(fills=[fills[0]], since_ms=0)
    assert first["applied"] == 1
    assert journal._open_positions["SUI-USDT-SWAP"].quantity == pytest.approx(6.0)
    assert _row(storage, "trade_records", "id", rid)["status"] == "open"

    second = await runtime.audit_recent_fills(fills=fills, since_ms=0)
    assert second["covered"] == 1 and second["applied"] == 1
    assert "SUI-USDT-SWAP" not in journal._open_positions
    closed = _row(storage, "trade_records", "id", rid)
    trade = _row(storage, "trades", "trade_id", rid)
    assert closed["status"] == "closed" and closed["quantity"] == pytest.approx(10.0)
    assert closed["pnl"] == pytest.approx(0.47)
    assert closed["fees"] == pytest.approx(0.04)
    assert trade["fees"] == pytest.approx(0.03)
    rows = ledger.get_rows_by_ord("SUI-USDT-SWAP", "missing-order")
    assert len(rows) == 2 and all(r["status"] == "records_synced" for r in rows)
    assert {r["source"] for r in rows} == {"fills"}
    snap = journal.get_terminal_snapshot(rid)
    assert snap is not None and snap.is_terminal() and snap.closed_quantity == pytest.approx(10.0)

    third = await runtime.audit_recent_fills(fills=fills, since_ms=0)
    assert third["covered"] == 2 and third["applied"] == 0 and third["gaps"] == 0
    assert len(ledger.get_rows_by_ord("SUI-USDT-SWAP", "missing-order")) == 2
    assert _row(storage, "trade_records", "id", rid) == closed


@pytest.mark.asyncio
async def test_w2_completeness_gap_without_snapshot_only_quarantines(tmp_path):
    rid = "r245-already-closed"
    rec = _open_record(rid, symbol="SUI-USDT-SWAP", qty=10.0, price=1.0,
                       fees=0.01, margin=5.0)
    storage, journal, ledger, runtime = _setup(tmp_path, rec, symbol="SUI-USDT-SWAP")
    # Simulate a record already closed by an old path with no durable snapshot.
    storage.update_trade_record(rid, {"status": "closed", "exit_reason": "ghost_close",
                                      "close_time": datetime.now().isoformat()})
    journal._open_positions.clear()
    before_trades = _row(storage, "trades", "trade_id", rid)
    before_rec = _row(storage, "trade_records", "id", rid)
    raw = {"instId": "SUI-USDT-SWAP", "side": "sell", "posSide": "long",
           "fillSz": "10", "fillPx": "1.05", "fillPnl": "0.30", "fee": "-0.02",
           "ordId": "old-missed-order", "tradeId": "old-missed-t1",
           "ts": str(int(datetime.now().timestamp() * 1000))}
    result = await runtime.audit_recent_fills(fills=[raw], since_ms=0)
    assert result["gaps"] == 1 and result["applied"] == 0
    assert ledger.get_rows_by_ord("SUI-USDT-SWAP", "old-missed-order") == []
    assert _row(storage, "trades", "trade_id", rid) == before_trades
    assert _row(storage, "trade_records", "id", rid) == before_rec
    q = ledger.list_quarantine()
    assert len(q) == 1
    assert q[0]["reason"] == "uncovered_closing_fill_without_snapshot"
    assert q[0]["resolved"] == 0
    await runtime.audit_recent_fills(fills=[raw], since_ms=0)
    assert len(ledger.list_quarantine()) == 1, "same gap must not spam quarantine rows"


def test_w2_normalize_fill_converts_contracts_and_ignores_malformed():
    class _Client:
        def contracts_to_coins(self, symbol, contracts):
            assert symbol == SYM
            return float(contracts) * 10.0

    fact = normalize_okx_fill({
        "instId": SYM, "ordId": "o1", "tradeId": "t1", "billId": "b1",
        "fillSz": "1.1", "fillPx": "0.10688", "fillPnl": "0.00077",
        "fee": "-0.00058795", "feeCcy": "USDT", "side": "sell", "posSide": "long",
        "ts": "1798092429000",
    }, _Client())
    assert fact is not None
    assert fact.contracts == pytest.approx(1.1)
    assert fact.coin_qty == pytest.approx(11.0)
    assert fact.fee == pytest.approx(0.00058795)
    assert fact.claim_key == "okx_fill:o1:t1"
    assert normalize_okx_fill({"instId": SYM, "ordId": "o1", "fillSz": "0"}, _Client()) is None
