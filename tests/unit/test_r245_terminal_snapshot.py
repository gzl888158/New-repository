"""r245 W1: terminal lifecycle snapshot survives memory removal and restart."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from data.fill_ledger import AuthoritativeFillLedger
from data.ghost_bill_ledger import apply_ghost_bills_with_ledger
from data.ledger_snapshots import (
    CLOSED_UNSETTLED_STATE,
    TERMINAL_STATE,
    LedgerSnapshotStore,
    build_snapshot_from_position,
    replace_snapshot,
)
from data.sqlite_storage import SQLiteStorage
from data.trade_journal import TradeJournal
from kernel.pnl_bill_matching import build_bill_candidates_with_raw

SYM = "SUI-USDT-SWAP"


def _cfg(path):
    return {"sqlite": {"db_path": str(path)},
            "trading": {"total_capital": 100.0, "min_hold_minutes": 10,
                        "trend_allocation": 1.0, "max_concurrent_positions": 10}}


def _open_record(record_id, *, symbol=SYM, side="long", qty=10.0, price=1.0,
                 fees=0.01, margin=5.0, strategy="trend", leverage=2):
    return {
        "id": record_id, "symbol": symbol, "strategy_name": strategy, "side": side,
        "order_type": "limit", "signal_type": "trend_entry", "quantity": qty,
        "price": price, "filled_price": price, "leverage": leverage, "margin": margin,
        "pnl": 0.0, "pnl_percent": 0.0, "fees": fees, "slippage_cost": 0.0,
        "funding_cost": 0.0, "spread_cost": 0.0, "status": "open",
        "exit_reason": "manual", "create_time": datetime.now() - timedelta(minutes=1),
        "trace_id": "trace-r245",
    }


def _setup(tmp_path, record):
    db_path = str(tmp_path / "r245.db")
    cfg = _cfg(db_path)
    storage = SQLiteStorage(cfg)
    assert storage.save_trade_record(record)
    journal = TradeJournal(cfg, storage, None)
    return cfg, storage, journal, db_path


def _row(storage, table, key, value):
    conn = storage.get_connection()
    try:
        row = conn.execute(text(f"SELECT * FROM {table} WHERE {key}=:value"),
                           {"value": value}).mappings().first()
        return dict(row) if row else None
    finally:
        conn.close()


def _bill(symbol=SYM, *, side="sell", pos_side="long", bill_id="r245-bill-1",
          ord_id="r245-close-o", trade_id="r245-close-t", pnl="0.50",
          fee="-0.02", sz="10", px="1.05"):
    return {
        "billId": bill_id, "instId": symbol, "side": side, "posSide": pos_side,
        "subType": "5", "pnl": pnl, "fee": fee, "sz": sz, "px": px,
        "ordId": ord_id, "tradeId": trade_id,
        "ts": str(int((datetime.now() - timedelta(minutes=2)).timestamp() * 1000)),
    }


@pytest.mark.asyncio
async def test_w1_full_close_persists_terminal_snapshot_before_projection(tmp_path):
    rid = "4214046094093168641"
    rec = _open_record(rid, symbol="ARB-USDT-SWAP", qty=52.0, price=0.10681,
                       fees=0.00277706, margin=2.77862)
    cfg, storage, journal, _ = _setup(tmp_path, rec)
    seen_at_save = []
    original_save_trade = journal._save_trade

    async def _spy_save_trade(trade):
        if trade.trade_id == rid and trade.exit_reason == "stop_loss":
            seen_at_save.append(LedgerSnapshotStore(storage).load(rid) is not None)
        await original_save_trade(trade)

    journal._save_trade = _spy_save_trade
    await journal._reduce_position(
        rec["symbol"], 0.10695, 21.0, 2, 0.001122975, "tp_tp1", "r245",
        pnl_override=0.001817025, gross_override=0.00294, authoritative_fill=True)
    await journal._reduce_position(
        rec["symbol"], 0.10749, 20.0, 2, 0.0010749, "take_profit", "r245",
        pnl_override=0.0125251, gross_override=0.0136, authoritative_fill=True)
    assert journal.get_terminal_snapshot(rid) is None, "partial close must not claim terminal"

    # Final dynamic stop arrives through the non-authoritative estimate path.
    await journal._reduce_position(
        rec["symbol"], 0.1069, 11.0, 2, 0.00058795, "stop_loss", "r245",
        pnl_override=-0.00054795, gross_override=0.00077)
    assert rec["symbol"] not in journal._open_positions
    assert seen_at_save == [True], "snapshot must be durable before trades projection"

    snap = journal.get_terminal_snapshot(rid)
    assert snap is not None and snap.is_terminal()
    assert snap.closed_quantity == pytest.approx(52.0)
    assert snap.quantity == 0.0
    assert snap.realized_pnl_usdt == pytest.approx(0.013794175)
    assert snap.total_fees == pytest.approx(0.002785825)
    assert snap.entry_fee == pytest.approx(0.00277706)
    assert snap.exit_price == pytest.approx(0.1069)
    assert snap.exit_reason == "stop_loss"
    assert snap.strategy_name == "trend" and snap.direction == "long"

    restarted = LedgerSnapshotStore(storage).load(rid)
    assert restarted == snap, "snapshot must survive a fresh store/new process object"


@pytest.mark.asyncio
async def test_w1_authoritative_terminal_snapshot_zero_covers_replayed_ghost(tmp_path):
    rid = "r245-authoritative-full"
    rec = _open_record(rid)
    cfg, storage, journal, db_path = _setup(tmp_path, rec)
    await journal.record_fill({
        "trade_id": "r245-exit-order", "symbol": SYM, "strategy_name": "trend",
        "direction": "sell", "price": 1.05, "quantity": 10.0, "leverage": 2,
        "fees": 0.02, "signal_type": "take_profit", "exit_reason": "take_profit",
        "authoritative_fill": True,
    })
    assert journal._open_positions.get(SYM) is None
    first = journal.get_terminal_snapshot(rid)
    assert first.is_terminal() and first.closed_quantity == pytest.approx(10.0)
    assert first.realized_pnl_usdt == pytest.approx(0.48)
    assert first.total_fees == pytest.approx(0.02)

    ledger = AuthoritativeFillLedger(db_path)
    key = "okx_fill:r245-close-o:r245-close-t"
    assert ledger.claim(key, symbol=SYM, source="order_tracking", gross=0.5,
                        fee=0.02, size=10.0, px=1.05, ord_id="r245-close-o",
                        trade_id="r245-close-t")
    ledger.mark_journal_applied(key, rid, applied_qty=10.0, applied_gross=0.5,
                                applied_fee=0.02, applied_pnl=0.48)
    assert ledger.mark_records_synced(key)

    restarted = TradeJournal(cfg, storage, None)
    assert SYM not in restarted._open_positions
    resolved, state = restarted.resolve_position_snapshot(SYM, rid)
    assert state == "terminal" and resolved.snapshot_hash == first.snapshot_hash
    closed_rec = _row(storage, "trade_records", "id", rid)
    trade_before = _row(storage, "trades", "trade_id", rid)
    cands = build_bill_candidates_with_raw([_bill()])

    result = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=restarted, storage=storage, rec=closed_rec,
        candidates=cands, indices=[0], rate=1.0)
    assert result["status"] == "covered"
    assert result["delta_pnl"] == result["delta_fee"] == result["delta_qty"] == 0.0
    assert _row(storage, "trade_records", "id", rid) == closed_rec
    assert _row(storage, "trades", "trade_id", rid) == trade_before
    stats = ledger.stats()
    assert stats["records_synced"] == 1 and stats["quarantine"] == 0
    assert ledger.list_quarantine() == []

    # A new lifecycle on the same symbol must not hijack the old record's snapshot.
    new_rid = "r245-new-lifecycle"
    assert storage.save_trade_record(_open_record(
        new_rid, qty=3.0, price=1.02, fees=0.001, margin=1.53))
    restarted2 = TradeJournal(cfg, storage, None)
    live, live_state = restarted2.resolve_position_snapshot(SYM, new_rid)
    assert live_state == "open" and live.record_id == new_rid
    old, old_state = restarted2.resolve_position_snapshot(SYM, rid)
    assert old_state == "terminal" and old.record_id == rid
    assert old.closed_quantity == pytest.approx(10.0)
    replay_old = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=restarted2, storage=storage, rec=closed_rec,
        candidates=cands, indices=[0], rate=1.0)
    assert replay_old["status"] == "covered"
    live_now = restarted2._open_positions[SYM]
    assert live_now.quantity == pytest.approx(3.0)
    assert live_now.closed_quantity == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_w1_float_dust_full_close_saves_normalized_terminal_quantity(tmp_path):
    rid = "r245-dust"
    rec = _open_record(rid, symbol="XRP-USDT-SWAP", qty=7.000000000000001, price=1.0)
    _, _, journal, _ = _setup(tmp_path, rec)
    await journal._reduce_position(
        rec["symbol"], 1.0, 3.0, 2, 0.0, "take_profit", "r245", authoritative_fill=True)
    await journal._reduce_position(
        rec["symbol"], 1.0, 4.0, 2, 0.0, "take_profit", "r245", authoritative_fill=True)
    assert rec["symbol"] not in journal._open_positions
    snap = journal.get_terminal_snapshot(rid)
    assert snap is not None and snap.is_terminal()
    assert snap.quantity == 0.0
    assert snap.closed_quantity == pytest.approx(7.0)


def test_w1_snapshot_store_never_overwrites_conflicting_terminal(tmp_path):
    storage = SQLiteStorage(_cfg(tmp_path / "r245-store.db"))
    store = LedgerSnapshotStore(storage)
    conn = storage.get_connection()
    try:
        store.ensure_schema(conn)
        conn.commit()
    finally:
        conn.close()
    position = SimpleNamespace(
        symbol=SYM, strategy_name="trend", direction="long", quantity=10.0,
        avg_cost=1.0, entry_fee=0.01, total_fees=0.02, realized_pnl_usdt=0.48,
        direction_gross_pnl_usdt=0.5, leverage=2,
        timestamp=datetime.now() - timedelta(minutes=2), signal_type="trend_entry",
        trace_id="trace-store")
    snap = build_snapshot_from_position(
        position, record_id="immutable-1", exit_price=1.05, exit_reason="take_profit")
    assert snap.state == TERMINAL_STATE
    assert store.save(snap) == "inserted"
    assert store.save(snap) == "existing"
    conflicting = replace_snapshot(snap, realized_pnl_usdt=999.0)
    assert store.save(conflicting) == "conflict"
    loaded = store.load(snap.record_id)
    assert loaded.snapshot_hash == snap.snapshot_hash
    assert loaded.realized_pnl_usdt == pytest.approx(0.48)


@pytest.mark.asyncio
async def test_w1_snapshot_persist_failure_keeps_exact_memory_fallback_fail_closed(tmp_path):
    rid = "r245-persist-fail"
    rec = _open_record(rid)
    cfg, storage, journal, _ = _setup(tmp_path, rec)
    journal._ledger_snapshots.save = MagicMock(side_effect=RuntimeError("disk unavailable"))
    await journal.record_fill({
        "trade_id": "r245-exit", "symbol": SYM, "strategy_name": "trend",
        "direction": "sell", "price": 1.05, "quantity": 10.0, "leverage": 2,
        "fees": 0.02, "signal_type": "take_profit", "exit_reason": "take_profit",
        "authoritative_fill": True,
    })
    assert SYM not in journal._open_positions
    fallback = journal.get_terminal_snapshot(rid)
    assert fallback is not None and fallback.is_terminal()
    assert fallback.closed_quantity == pytest.approx(10.0)
    resolved, state = journal.resolve_position_snapshot(SYM, rid)
    assert state == "terminal" and resolved.snapshot_hash == fallback.snapshot_hash

    # With no durable row, a restarted process must report missing (not guess from rec).
    after_restart = TradeJournal(cfg, storage, None)
    assert after_restart.get_terminal_snapshot(rid) is None
    assert after_restart.resolve_position_snapshot(SYM, rid) == (None, "missing")


@pytest.mark.asyncio
async def test_w1_forced_cleanup_snapshots_are_explicitly_unsettled(tmp_path):
    rid = "r245-unsettled"
    rec = _open_record(rid, symbol="ARB-USDT-SWAP", qty=10.0)
    _, storage, journal, _ = _setup(tmp_path, rec)
    journal.mark_position_closed(rec["symbol"], "trend", reason="orphaned_cleanup")
    assert rec["symbol"] not in journal._open_positions
    snap = journal.get_terminal_snapshot(rid)
    assert snap is not None and snap.state == CLOSED_UNSETTLED_STATE
    assert not snap.is_terminal()
    assert snap.quantity == pytest.approx(10.0)
    assert snap.exit_reason == "orphaned_cleanup"
    cands = build_bill_candidates_with_raw([_bill(
        rec["symbol"], side="sell", pos_side="long", sz="10", px="1.0",
        pnl="0", fee="-0.02")])
    ledger = AuthoritativeFillLedger(str(tmp_path / "r245.db"))
    result = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=rec,
        candidates=cands, indices=[0], rate=1.0)
    assert result["status"] == "quarantine"
    assert result["reason"] == "journal_snapshot_not_terminal"
    assert ledger.list_quarantine()


@pytest.mark.asyncio
async def test_w1_trade_record_fallback_never_claims_authoritative_terminal(tmp_path):
    rid = "r245-fallback"
    rec = _open_record(rid)
    _, storage, journal, _ = _setup(tmp_path, rec)
    journal._open_positions.pop(SYM, None)  # simulate no in-memory snapshot
    await journal.record_fill({
        "trade_id": "r245-fallback-exit", "symbol": SYM, "strategy_name": "trend",
        "direction": "sell", "price": 1.05, "quantity": 10.0, "leverage": 2,
        "fees": 0.02, "signal_type": "take_profit", "exit_reason": "take_profit",
        "authoritative_fill": False,
    })
    snap = journal.get_terminal_snapshot(rid)
    assert snap is not None and snap.state == CLOSED_UNSETTLED_STATE
    assert not snap.is_terminal()
    assert _row(storage, "trade_records", "id", rid)["status"] == "closed"
