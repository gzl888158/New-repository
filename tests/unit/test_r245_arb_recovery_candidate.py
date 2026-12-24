"""r245 W4: ARB whitelist recovery candidate, idempotence/refusal/rollback evidence."""
import hashlib
import importlib.util
import json
import sqlite3
import time
from pathlib import Path

import pytest

from data.fill_ledger import AuthoritativeFillLedger
from data.ledger_snapshots import LedgerSnapshotStore
from data.sqlite_storage import SQLiteStorage
from data.trade_journal import TradeJournal

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ops/r245_recover_arb_4214046094093168641.py"
EVIDENCE = ROOT / "docs/ops/_r245_w4_arb_authoritative_fills.json"
BILLS = ROOT / "docs/ops/_r245_w4_arb_authoritative_bills.json"
RID = "4214046094093168641"
QF = "ghost:4214046094093168641:journal_snapshot_missing"
FINAL_KEY = "okx_fill:4214101882899771393:410818590"


def _load_script():
    spec = importlib.util.spec_from_file_location("r245_recovery_script", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cfg(path):
    return {"sqlite": {"db_path": str(path)},
            "trading": {"total_capital": 100.0, "min_hold_minutes": 10,
                        "trend_allocation": 1.0, "max_concurrent_positions": 10}}


def _seed_initial(path: Path):
    cfg = _cfg(path)
    storage = SQLiteStorage(cfg)
    TradeJournal(cfg, storage, None)
    ledger = AuthoritativeFillLedger(str(path))
    now = time.time() - 5000
    c = sqlite3.connect(str(path))
    c.execute(
        "INSERT INTO trades(trade_id,symbol,strategy_name,direction,entry_price,exit_price,"
        "quantity,leverage,entry_time,exit_time,fees,pnl,pnl_usdt,win,entry_signal_type,"
        "exit_reason,slippage_cost,funding_cost,spread_cost,trace_id,mfe_usdt,mae_usdt,"
        "direction_gross_pnl_usdt,direction_realized,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (RID, "ARB-USDT-SWAP", "trend", "long", 0.10681, 0.10688, 52.0, 2,
         "2026-12-24T13:39:21.683277", "2026-12-24T14:07:04.671640",
         0.002785715, 0.0006553693474393841, 0.013466866000000036, 1, "trend_entry",
         "stop_loss", 0.000587455, 0.000117491, 0.000352473, "trace-r245-w4", 0.0, 0.0,
         0.017310000000000034, 1, "2026-12-24T14:07:04.672638"))
    c.execute(
        "INSERT INTO trade_records(id,symbol,strategy_name,side,order_type,signal_type,quantity,"
        "price,filled_price,leverage,margin,pnl,pnl_percent,status,create_time,close_time,"
        "exit_reason,fees,slippage_cost,funding_cost,spread_cost,trace_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (RID, "ARB-USDT-SWAP", "trend", "long", "limit", "trend_entry", 11.0,
         0.10687, 0.10681, 2, 2.77862, 0.014342125000000028, 0.5161600002879136,
         "closed", "2026-12-24 13:39:20.288069", "2026-12-24 14:08:11.818926",
         "ghost_close", 0.004974935, 0.0, 0.0, 0.0, "trace-r245-w4"))
    rows = [
        ("okx_fill:4214050069555163137:410797269", "order_tracking", "4214050069555163137",
         "410797269", 21.0, 0.00294, 0.001122975, 2.1, 0.10695),
        ("okx_fill:4214057955651989505:410798463", "algo", "4214057955651989505",
         "410798463", 20.0, 0.0136, 0.0010749, 2.0, 0.10749),
    ]
    for i, (key, source, oid, tid, qty, gross, fee, size, px) in enumerate(rows):
        c.execute(
            "INSERT INTO authoritative_fill_ledger(claim_key,symbol,source,ord_id,trade_id,"
            "status,created_at,coin_qty,gross_pnl,fee,size,px,applied_trade_id,trade_record_id,"
            "updated_at) VALUES(?,?,?,?,?,'records_synced',?,?,?,?,?,?,?,?,?)",
            (key, "ARB-USDT-SWAP", source, oid, tid, now + i, qty, gross, fee, size, px,
             RID, RID, now + i))
        c.execute(
            "INSERT INTO ledger_trade_links(claim_key,trade_id,symbol,applied_qty,applied_gross,"
            "applied_fee,applied_pnl,before_json,expect_json,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'records_synced',?,?)",
            (key, RID, "ARB-USDT-SWAP", qty, gross, fee, gross - fee,
             "{}", "{}", now + i, now + i))
    c.execute(
        "INSERT INTO ledger_quarantine(quarantine_key,symbol,source,reason,detail,claim_key,"
        "created_at,resolved) VALUES(?,?,?,?,?,?,?,0)",
        (QF, "ARB-USDT-SWAP", "ghost_bill", "journal_snapshot_missing",
         "ARB-USDT-SWAP no snapshot", "", now))
    c.commit()
    c.close()
    return cfg


def _state_counts(path):
    c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return {
            "ledger": c.execute("SELECT COUNT(*) FROM authoritative_fill_ledger").fetchone()[0],
            "links": c.execute("SELECT COUNT(*) FROM ledger_trade_links").fetchone()[0],
            "snapshots": c.execute("SELECT COUNT(*) FROM trade_lifecycle_snapshots").fetchone()[0],
            "unresolved": c.execute("SELECT COUNT(*) FROM ledger_quarantine WHERE resolved=0").fetchone()[0],
            "record": c.execute("SELECT status,quantity,pnl,fees,exit_reason,filled_price "
                                "FROM trade_records WHERE id=?", (RID,)).fetchone(),
            "trade": c.execute("SELECT pnl_usdt,fees,pnl,exit_reason,slippage_cost,funding_cost,"
                               "spread_cost FROM trades WHERE trade_id=?", (RID,)).fetchone(),
        }
    finally:
        c.close()


def test_w4_evidence_totals_corroborated_by_independent_bills():
    mod = _load_script()
    fills = json.loads(EVIDENCE.read_text(encoding="utf-8"))["fills"]
    bills = json.loads(BILLS.read_text(encoding="utf-8"))["bills"]
    truth = mod.derive_truth(fills)
    assert truth["closed_quantity"] == pytest.approx(52.0)
    assert truth["entry_fee"] == pytest.approx(0.00277706)
    assert truth["exit_fees"] == pytest.approx(0.002785715)
    assert truth["total_fees"] == pytest.approx(0.005562775)
    assert truth["exit_gross"] == pytest.approx(0.01731)
    assert truth["net_pnl"] == pytest.approx(0.014524285)
    assert truth["final_fill"]["fee"] == pytest.approx(0.00058784)
    assert len(bills) == 5 and len(fills) == 5
    assert sum(float(b["pnl"]) for b in bills) == pytest.approx(truth["exit_gross"])
    assert sum(-float(b["fee"]) for b in bills) == pytest.approx(truth["total_fees"])
    assert sum(float(b["balChg"]) for b in bills) == pytest.approx(
        truth["net_pnl"] - truth["entry_fee"])


def test_w4_candidate_apply_is_atomic_verified_idempotent_and_rollbackable(tmp_path):
    mod = _load_script()
    db = tmp_path / "candidate.db"
    cfg = _seed_initial(db)
    before = _state_counts(db)
    assert before["ledger"] == 2 and before["unresolved"] == 1
    assert before["snapshots"] == 0

    dry = mod.run(db, EVIDENCE, apply=False)
    assert dry["status"] == "ready_for_apply" and dry["changed"] is False
    assert _state_counts(db) == before

    backup_dir = tmp_path / "backups"
    result = mod.run(db, EVIDENCE, apply=True, backup_dir=backup_dir,
                     evidence_ref="docs/ops/_r245_w4_arb_recovery_candidate.out")
    assert result["status"] == "recovered" and result["changed"] is True
    assert result["closed_quantity"] == pytest.approx(52.0)
    assert result["net_pnl"] == pytest.approx(0.014524285)
    assert Path(result["backup_path"]).exists()
    after = _state_counts(db)
    assert after["ledger"] == 3 and after["links"] == 3 and after["snapshots"] == 1
    assert after["unresolved"] == 0
    assert after["record"][:2] == ("closed", pytest.approx(52.0))
    assert after["record"][2] == pytest.approx(0.014524285)
    assert after["record"][3] == pytest.approx(0.005562775)
    assert after["record"][4] == "stop_loss" and after["record"][5] == pytest.approx(0.10688)
    assert after["trade"][0] == pytest.approx(0.014524285)
    assert after["trade"][1] == pytest.approx(0.002785715)
    assert after["trade"][2] == pytest.approx(0.0026150470281520745)
    assert after["trade"][3] == "stop_loss"
    assert after["trade"][4:] == (0.0, 0.0, 0.0)
    loaded = LedgerSnapshotStore(SQLiteStorage(cfg)).load(RID)
    assert loaded is not None and loaded.is_terminal()
    assert loaded.snapshot_hash == result["snapshot_hash"]
    assert loaded.realized_pnl_usdt == pytest.approx(0.014524285)

    c = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        final = c.execute("SELECT status,source,coin_qty,gross_pnl,fee,applied_trade_id "
                          "FROM authoritative_fill_ledger WHERE claim_key=?", (FINAL_KEY,)).fetchone()
        q = c.execute("SELECT resolved,resolution_code,resolution_ref,resolved_at,evidence_json "
                      "FROM ledger_quarantine WHERE quarantine_key=?", (QF,)).fetchone()
    finally:
        c.close()
    assert final == ("records_synced", "fills", 11.0, pytest.approx(0.00077),
                     pytest.approx(0.00058784), RID)
    assert q[0] == 1 and q[1] == "W4_AUTHORITATIVE_RECOVERY"
    assert q[2] == "docs/ops/_r245_w4_arb_recovery_candidate.out"
    assert json.loads(q[4])["truth"]["net_pnl"] == pytest.approx(0.014524285)

    # Re-apply must be a true zero-change no-op.
    digest_before = hashlib.sha256(db.read_bytes()).hexdigest()
    again = mod.run(db, EVIDENCE, apply=True, backup_dir=None)
    assert again["status"] == "already_recovered" and again["changed"] is False
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest_before

    # The pre-apply backup remains a restorable initial candidate.
    restored = tmp_path / "restored_from_backup.db"
    src = sqlite3.connect(result["backup_path"])
    dst = sqlite3.connect(str(restored))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    assert mod.run(restored, EVIDENCE, apply=False)["status"] == "ready_for_apply"
    assert mod.run(db, EVIDENCE, apply=False)["status"] == "already_recovered"


def test_w4_tampered_precondition_is_refused_without_changes(tmp_path):
    mod = _load_script()
    db = tmp_path / "tampered.db"
    _seed_initial(db)
    c = sqlite3.connect(str(db))
    c.execute("UPDATE trade_records SET pnl=999 WHERE id=?", (RID,))
    c.commit()
    c.close()
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    with pytest.raises(mod.RecoveryRefused, match="exact initial incident state"):
        mod.run(db, EVIDENCE, apply=True, backup_dir=None)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert _state_counts(db)["ledger"] == 2 and _state_counts(db)["unresolved"] == 1
    with pytest.raises(mod.RecoveryRefused):
        mod.run(db, EVIDENCE, apply=False)


def test_w4_missing_final_leg_evidence_refuses_before_any_write(tmp_path):
    mod = _load_script()
    db = tmp_path / "missing-evidence.db"
    _seed_initial(db)
    bad = tmp_path / "fills_missing_final.json"
    payload = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    payload["fills"] = [f for f in payload["fills"] if f["ordId"] != "4214101882899771393"]
    bad.write_text(json.dumps(payload), encoding="utf-8")
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    with pytest.raises(mod.RecoveryRefused, match="authoritative fills set mismatch"):
        mod.run(db, bad, apply=True, backup_dir=None)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert _state_counts(db)["ledger"] == 2
