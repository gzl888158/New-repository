"""r245 W3: durable group plans, CAS/lease replay, crash recovery and quarantine metadata."""
import json
import time
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import text

from data import ghost_bill_ledger as ghost_mod
from data.fill_ledger import AuthoritativeFillLedger
from data.fill_ledger_runtime import FillLedgerRuntime
from data.ghost_bill_ledger import apply_ghost_bills_with_ledger
from data.sqlite_storage import SQLiteStorage
from data.trade_journal import TradeJournal
from kernel.pnl_bill_matching import build_bill_candidates_with_raw

SYM = "SUI-USDT-SWAP"


def _cfg(path):
    return {"sqlite": {"db_path": str(path)},
            "trading": {"total_capital": 100.0, "min_hold_minutes": 10,
                        "trend_allocation": 1.0, "max_concurrent_positions": 10}}


def _open_record(record_id="r245-w3", qty=10.0):
    return {
        "id": record_id, "symbol": SYM, "strategy_name": "trend", "side": "long",
        "order_type": "limit", "signal_type": "trend_entry", "quantity": qty,
        "price": 1.0, "filled_price": 1.0, "leverage": 2, "margin": qty / 2.0,
        "pnl": 0.0, "pnl_percent": 0.0, "fees": 0.01, "slippage_cost": 0.0,
        "funding_cost": 0.0, "spread_cost": 0.0, "status": "open",
        "exit_reason": "manual", "create_time": datetime.now() - timedelta(minutes=5),
        "trace_id": "trace-r245-w3",
    }


def _setup(tmp_path, record_id="r245-w3", qty=10.0):
    path = str(tmp_path / "r245-w3.db")
    cfg = _cfg(path)
    storage = SQLiteStorage(cfg)
    rec = _open_record(record_id, qty)
    assert storage.save_trade_record(rec)
    journal = TradeJournal(cfg, storage, None)
    ledger = AuthoritativeFillLedger(path)
    runtime = FillLedgerRuntime(ledger, journal)
    journal.set_fill_runtime(runtime)
    return cfg, storage, journal, ledger, runtime, rec


def _row(storage, table, key, value):
    conn = storage.get_connection()
    try:
        row = conn.execute(text(f"SELECT * FROM {table} WHERE {key}=:value"),
                           {"value": value}).mappings().first()
        return dict(row) if row else None
    finally:
        conn.close()


def _bills():
    ts = int((datetime.now() - timedelta(minutes=2)).timestamp() * 1000)
    return [
        {"billId": "w3-b1", "instId": SYM, "side": "sell", "posSide": "long",
         "subType": "5", "pnl": "0.20", "fee": "-0.01", "sz": "4", "px": "1.05",
         "ordId": "w3-o1", "tradeId": "w3-t1", "ts": str(ts)},
        {"billId": "w3-b2", "instId": SYM, "side": "sell", "posSide": "long",
         "subType": "5", "pnl": "0.30", "fee": "-0.02", "sz": "6", "px": "1.05",
         "ordId": "w3-o2", "tradeId": "w3-t2", "ts": str(ts + 1)},
    ]


def _candidates():
    return build_bill_candidates_with_raw(_bills())


def _trade_count(storage, trade_id):
    conn = storage.get_connection()
    try:
        return conn.execute(text("SELECT COUNT(*) FROM trades WHERE trade_id=:tid"),
                            {"tid": trade_id}).scalar_one()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_w3_group_plan_persisted_before_journal_and_replay_is_exactly_once(tmp_path):
    cfg, storage, journal, ledger, runtime, rec = _setup(tmp_path)
    cands = _candidates()
    result = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=rec,
        candidates=cands, indices=[0, 1], rate=1.0)
    assert result["status"] == "applied"
    group_id = result["group_id"]
    plan = ledger.get_group_plan(group_id)
    assert plan is not None and plan["status"] == "records_synced"
    assert plan["revision"] >= 2
    before = json.loads(plan["before_json"])
    expected = json.loads(plan["expect_json"])
    assert before["record"]["status"] == "open"
    assert expected["record"]["status"] == "closed"
    assert expected["record"]["pnl"] == pytest.approx(0.47)
    assert expected["record"]["fees"] == pytest.approx(0.04)
    assert expected["record"]["quantity"] == pytest.approx(10.0)
    assert expected["trade"]["pnl_usdt"] == pytest.approx(0.47)
    rows = ledger.get_rows_by_group(group_id)
    assert len(rows) == 2 and all(r["status"] == "records_synced" for r in rows)
    link = ledger.link_get(plan["primary_key"])
    assert link is not None and link["status"] == "records_synced"
    assert json.loads(link["expect_json"])["record"]["status"] == "closed"

    closed_rec = _row(storage, "trade_records", "id", plan["trade_id"])
    closed_trade = _row(storage, "trades", "trade_id", plan["trade_id"])
    for _ in range(10):
        replay = await apply_ghost_bills_with_ledger(
            ledger=ledger, journal=journal, storage=storage, rec=closed_rec,
            candidates=cands, indices=[0, 1], rate=1.0)
        assert replay["status"] == "covered" and replay["delta_pnl"] == 0.0
        assert runtime.recover_all and (await runtime.recover_all())["processed"] == 0
    assert _trade_count(storage, plan["trade_id"]) == 1
    assert len(ledger.get_rows_by_group(group_id)) == 2
    assert _row(storage, "trade_records", "id", plan["trade_id"]) == closed_rec
    assert _row(storage, "trades", "trade_id", plan["trade_id"]) == closed_trade

    # Fresh process object / runtime: no in-memory plan state is required.
    restarted = TradeJournal(cfg, storage, None)
    restarted_runtime = FillLedgerRuntime(ledger, restarted)
    restarted.set_fill_runtime(restarted_runtime)
    assert (await restarted_runtime.recover_all())["processed"] == 0
    again = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=restarted, storage=storage, rec=closed_rec,
        candidates=cands, indices=[0, 1], rate=1.0)
    assert again["status"] == "covered"
    assert _trade_count(storage, plan["trade_id"]) == 1


@pytest.mark.asyncio
async def test_w3_crash_before_journal_resumes_prepared_plan_once(tmp_path):
    cfg, storage, journal, ledger, runtime, rec = _setup(tmp_path, "w3-before-journal")
    cands = _candidates()
    async def _boom(*args, **kwargs):
        raise RuntimeError("simulated crash before journal commit")

    with patch.object(journal, "record_external_close", _boom):
        result = await apply_ghost_bills_with_ledger(
            ledger=ledger, journal=journal, storage=storage, rec=rec,
            candidates=cands, indices=[0, 1], rate=1.0)
    assert result["status"] == "pending"
    group_id = result["group_id"]
    plan = ledger.get_group_plan(group_id)
    assert plan["status"] == "prepared"
    assert plan["attempts"] >= 1
    assert all(r["status"] == "pending" for r in ledger.get_rows_by_group(group_id))
    assert _trade_count(storage, rec["id"]) == 0
    assert _row(storage, "trade_records", "id", rec["id"])["status"] == "open"

    recovered = await runtime.recover_all()
    assert recovered["outcomes"].get("records_synced") == 1
    plan2 = ledger.get_group_plan(group_id)
    assert plan2["status"] == "records_synced"
    assert all(r["status"] == "records_synced"
               for r in ledger.get_rows_by_group(group_id))
    r = _row(storage, "trade_records", "id", rec["id"])
    assert r["status"] == "closed" and r["quantity"] == pytest.approx(10.0)
    assert r["pnl"] == pytest.approx(0.47)
    assert _trade_count(storage, rec["id"]) == 1
    assert (await runtime.recover_all())["processed"] == 0


@pytest.mark.asyncio
async def test_w3_crash_after_journal_before_trade_record_resumes_projection(tmp_path):
    cfg, storage, journal, ledger, runtime, rec = _setup(tmp_path, "w3-after-journal")
    cands = _candidates()
    original_update = storage.update_trade_record
    calls = {"n": 0}

    def _flaky_update(record_id, updates):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash before trade_records commit")
        return original_update(record_id, updates)

    with patch.object(storage, "update_trade_record", side_effect=_flaky_update):
        result = await apply_ghost_bills_with_ledger(
            ledger=ledger, journal=journal, storage=storage, rec=rec,
            candidates=cands, indices=[0, 1], rate=1.0)
    assert result["status"] == "pending"
    group_id = result["group_id"]
    plan = ledger.get_group_plan(group_id)
    assert plan["status"] == "journal_applied"
    assert _trade_count(storage, rec["id"]) == 1
    trade = _row(storage, "trades", "trade_id", rec["id"])
    assert trade["pnl_usdt"] == pytest.approx(0.47)
    assert _row(storage, "trade_records", "id", rec["id"])["status"] == "open"
    assert all(r["status"] == "pending" for r in ledger.get_rows_by_group(group_id))
    assert SYM not in journal._open_positions
    assert journal.get_terminal_snapshot(rec["id"]).is_terminal()

    recovered = await runtime.recover_all()
    assert recovered["outcomes"].get("records_synced") == 1
    closed = _row(storage, "trade_records", "id", rec["id"])
    assert closed["status"] == "closed" and closed["pnl"] == pytest.approx(0.47)
    assert closed["fees"] == pytest.approx(0.04)
    assert _trade_count(storage, rec["id"]) == 1
    assert ledger.get_group_plan(group_id)["status"] == "records_synced"
    assert (await runtime.recover_all())["processed"] == 0


@pytest.mark.asyncio
async def test_w3_crash_after_projections_before_terminal_marks_resume_no_double(tmp_path):
    cfg, storage, journal, ledger, runtime, rec = _setup(tmp_path, "w3-after-records")
    cands = _candidates()
    original_mark = ghost_mod._mark_group_terminal
    calls = {"n": 0}

    def _flaky_mark(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash before ledger terminal marks")
        return original_mark(*args, **kwargs)

    with patch.object(ghost_mod, "_mark_group_terminal", side_effect=_flaky_mark):
        with pytest.raises(RuntimeError):
            await apply_ghost_bills_with_ledger(
                ledger=ledger, journal=journal, storage=storage, rec=rec,
                candidates=cands, indices=[0, 1], rate=1.0)
    # Journal and both projections are already committed; outbox rows are not.
    closed = _row(storage, "trade_records", "id", rec["id"])
    assert closed["status"] == "closed" and closed["pnl"] == pytest.approx(0.47)
    conn = ledger._connect()
    try:
        group_id = conn.execute(
            "SELECT group_id FROM authoritative_fill_ledger WHERE trade_record_id=? "
            "AND group_id<>'' ORDER BY created_at LIMIT 1", (rec["id"],)).fetchone()["group_id"]
    finally:
        conn.close()
    plan = ledger.get_group_plan(group_id)
    assert plan["status"] == "journal_applied"
    assert all(r["status"] == "pending" for r in ledger.get_rows_by_group(group_id))
    assert _trade_count(storage, rec["id"]) == 1

    recovered = await runtime.recover_all()
    assert recovered["outcomes"].get("records_synced") == 1
    assert ledger.get_group_plan(group_id)["status"] == "records_synced"
    assert all(r["status"] == "records_synced"
               for r in ledger.get_rows_by_group(group_id))
    assert _trade_count(storage, rec["id"]) == 1
    assert _row(storage, "trade_records", "id", rec["id"]) == closed
    assert (await runtime.recover_all())["processed"] == 0


@pytest.mark.asyncio
async def test_w3_missing_plan_is_quarantined_only_after_grace_and_writes_nothing(tmp_path):
    cfg, storage, journal, ledger, runtime, rec = _setup(tmp_path, "w3-orphan")
    entries = [{
        "claim_key": "okx_bill_id:w3-orphan-b1", "symbol": SYM, "ord_id": "orphan-o",
        "trade_id": "orphan-t", "bill_ts_ms": 1, "gross": 0.2, "fee": 0.01,
        "size": 4.0, "px": 1.0, "coin_qty": 4.0, "payload": {"op": "ghost_delta"},
        "strategy_name": "trend", "direction": "long", "exit_reason": "recovered_close",
        "trade_record_id": rec["id"],
    }]
    created, rows, _ = ledger.enqueue_ghost_group(
        entries, group_id="orphan-group-without-plan")
    assert created
    before = _row(storage, "trade_records", "id", rec["id"])
    assert (await runtime.recover_all())["processed"] == 0  # fresh row: no plan yet, grace
    conn = ledger._connect()
    try:
        conn.execute("UPDATE authoritative_fill_ledger SET created_at=? WHERE group_id=?",
                     (time.time() - 120, "orphan-group-without-plan"))
    finally:
        conn.close()
    recovered = await runtime.recover_all()
    assert recovered["outcomes"].get("quarantined") == 1
    assert all(r["status"] == "quarantined"
               for r in ledger.get_rows_by_group("orphan-group-without-plan"))
    assert _row(storage, "trade_records", "id", rec["id"]) == before
    assert _trade_count(storage, rec["id"]) == 0


@pytest.mark.asyncio
async def test_w3_ambiguous_recovery_state_quarantines_without_repair(tmp_path):
    cfg, storage, journal, ledger, runtime, rec = _setup(tmp_path, "w3-ambiguous")
    cands = _candidates()
    async def _boom(*args, **kwargs):
        raise RuntimeError("simulated pre-journal crash")
    with patch.object(journal, "record_external_close", _boom):
        result = await apply_ghost_bills_with_ledger(
            ledger=ledger, journal=journal, storage=storage, rec=rec,
            candidates=cands, indices=[0, 1], rate=1.0)
    group_id = result["group_id"]
    # Tamper projection so DB equals neither persisted before nor expected.
    storage.update_trade_record(rec["id"], {"pnl": 999.0})
    tampered = _row(storage, "trade_records", "id", rec["id"])
    recovered = await runtime.recover_all()
    assert recovered["outcomes"].get("quarantined") == 1
    plan = ledger.get_group_plan(group_id)
    assert plan["status"] == "quarantined"
    assert "recovery_state_ambiguous" in plan["last_error"]
    assert all(r["status"] == "quarantined" for r in ledger.get_rows_by_group(group_id))
    assert _row(storage, "trade_records", "id", rec["id"]) == tampered
    assert _trade_count(storage, rec["id"]) == 0


def test_w3_lease_cas_and_quarantine_resolution_metadata(tmp_path):
    ledger = AuthoritativeFillLedger(str(tmp_path / "r245-w3-ledger.db"))
    assert ledger.acquire_lease("lease-1", "owner-a", ttl=30.0)
    assert not ledger.acquire_lease("lease-1", "owner-b", ttl=30.0)
    ledger.release_lease("lease-1", "owner-b")
    assert not ledger.acquire_lease("lease-1", "owner-b", ttl=30.0)
    ledger.release_lease("lease-1", "owner-a")
    assert ledger.acquire_lease("lease-1", "owner-b", ttl=30.0)
    ledger.release_lease("lease-1", "owner-b")

    assert ledger.prepare_group_plan(
        "plan-1", symbol=SYM, trade_id="rec", primary_key="k1",
        before={"a": 1}, expected={"a": 2}, applied_qty=1, applied_gross=0.1,
        applied_fee=0.01, applied_pnl=0.09, delta_price=1.0)
    assert not ledger.prepare_group_plan(
        "plan-1", symbol=SYM, trade_id="rec", primary_key="k1",
        before={"a": 1}, expected={"a": 2}, applied_qty=1, applied_gross=0.1,
        applied_fee=0.01, applied_pnl=0.09, delta_price=1.0)
    assert ledger.transition_group_plan("plan-1", from_status="prepared",
                                        to_status="journal_applied")
    assert not ledger.transition_group_plan("plan-1", from_status="prepared",
                                            to_status="records_synced")
    assert ledger.get_group_plan("plan-1")["status"] == "journal_applied"

    assert ledger.quarantine("q-meta", symbol=SYM, reason="test")
    assert not ledger.resolve_quarantine("q-meta", resolution_code="recovered")
    assert ledger.resolve_quarantine(
        "q-meta", resolution_code="recovered", resolution_ref="evidence://w3",
        evidence={"before": 1, "after": 2}, resolved_by="test")
    assert not ledger.resolve_quarantine(
        "q-meta", resolution_code="recovered", resolution_ref="evidence://again")
    con = ledger._connect()
    try:
        row = dict(con.execute(
            "SELECT * FROM ledger_quarantine WHERE quarantine_key='q-meta'").fetchone())
    finally:
        con.close()
    assert row["resolved"] == 1
    assert row["resolution_code"] == "recovered"
    assert row["resolution_ref"] == "evidence://w3"
    assert row["resolved_by"] == "test"
    assert json.loads(row["evidence_json"]) == {"before": 1, "after": 2}
