#!/usr/bin/env python3
"""r245 W4: whitelist recovery for ARB lifecycle 4214046094093168641.

Inputs are the read-only OKX fills evidence file and a SQLite database. The
default is an audit/dry-run only. ``--apply`` makes the single transaction
after verifying the exact baseline state and (unless --no-backup) taking a
SQLite backup first. Re-running after success is a zero-change no-op.

No network calls are made by this recovery script: authoritative facts are
fixed in docs/ops/_r245_w4_arb_authoritative_fills.json (and cross-checked by
the bills evidence file in tests/evidence review).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
import time
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from data.fill_ledger import AuthoritativeFillLedger  # noqa: E402
from data.ledger_snapshots import (  # noqa: E402
    SCHEMA_VERSION,
    TERMINAL_STATE,
    TerminalPositionSnapshot,
    ensure_snapshot_schema_sqlite,
    replace_snapshot,
)

SYMBOL = "ARB-USDT-SWAP"
TRADE_RECORD_ID = "4214046094093168641"
FINAL_ORD_ID = "4214101882899771393"
FINAL_TRADE_ID = "410818590"
FINAL_CLAIM_KEY = f"okx_fill:{FINAL_ORD_ID}:{FINAL_TRADE_ID}"
QUARANTINE_KEY = f"ghost:{TRADE_RECORD_ID}:journal_snapshot_missing"
CONTRACT_COINS = Decimal("10")  # ARB-USDT-SWAP ctVal, corroborated by ledger 2.1 -> 21 coins
RESOLUTION_CODE = "W4_AUTHORITATIVE_RECOVERY"
DEFAULT_EVIDENCE = ROOT / "docs/ops/_r245_w4_arb_authoritative_fills.json"

EXPECTED_FILLS = {
    ("4214046094093168641", "410796919"),
    ("4214050069555163137", "410797269"),
    ("4214057955651989505", "410798462"),
    ("4214057955651989505", "410798463"),
    ("4214101882899771393", "410818590"),
}
ADJUSTED_TABLES = {
    "authoritative_fill_ledger", "ledger_trade_links", "trade_lifecycle_snapshots",
    "trade_records", "trades", "ledger_quarantine",
}


class RecoveryRefused(RuntimeError):
    pass


def _num(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def _close(a: Any, b: Any, *, tol: float = 1e-8) -> bool:
    return math.isclose(_num(a), _num(b), rel_tol=1e-8, abs_tol=tol)


def _dec(value: Any) -> Decimal:
    return Decimal(str(value or "0"))


def derive_truth(fills: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Derive the exact lifecycle totals from the five authoritative OKX fills."""
    rows = [f for f in fills if isinstance(f, dict)]
    keys = {(str(f.get("ordId") or ""), str(f.get("tradeId") or "")) for f in rows}
    if keys != EXPECTED_FILLS or len(rows) != len(EXPECTED_FILLS):
        raise RecoveryRefused(f"authoritative fills set mismatch: {sorted(keys)}")
    normalized: List[Dict[str, Any]] = []
    for f in rows:
        if str(f.get("instId") or "") != SYMBOL:
            raise RecoveryRefused(f"unexpected instrument in authoritative fills: {f.get('instId')}")
        if str(f.get("feeCcy") or "USDT") != "USDT":
            raise RecoveryRefused(f"unexpected fee currency: {f.get('feeCcy')}")
        contracts = _dec(f.get("fillSz"))
        px = _dec(f.get("fillPx"))
        fee_raw = _dec(f.get("fee"))
        gross = _dec(f.get("fillPnl") or "0")
        if contracts <= 0 or px <= 0 or fee_raw > 0:
            raise RecoveryRefused(f"invalid authoritative fill values: {f}")
        normalized.append({
            "ord_id": str(f["ordId"]), "trade_id": str(f["tradeId"]),
            "bill_id": str(f.get("billId") or ""),
            "contracts": float(contracts), "coin_qty": float(contracts * CONTRACT_COINS),
            "price": float(px), "gross": float(gross), "fee": float(-fee_raw),
            "ts_ms": int(str(f.get("ts") or 0)), "side": str(f.get("side") or ""),
            "fee_ccy": str(f.get("feeCcy") or "USDT"),
            "raw": dict(f),
        })
    entry = [f for f in normalized if f["ord_id"] == TRADE_RECORD_ID]
    exits = [f for f in normalized if f["ord_id"] != TRADE_RECORD_ID]
    if len(entry) != 1 or len(exits) != 4:
        raise RecoveryRefused(f"unexpected entry/exit leg counts: {len(entry)}/{len(exits)}")
    entry_fill = entry[0]
    exit_contracts = sum((Decimal(str(f["contracts"])) for f in exits), Decimal("0"))
    exit_coins = exit_contracts * CONTRACT_COINS
    exit_gross = sum((Decimal(str(f["gross"])) for f in exits), Decimal("0"))
    exit_fee = sum((Decimal(str(f["fee"])) for f in exits), Decimal("0"))
    entry_fee = Decimal(str(entry_fill["fee"]))
    net = exit_gross - exit_fee
    total_fees = entry_fee + exit_fee
    final_fill = next(f for f in exits if f["ord_id"] == FINAL_ORD_ID)
    if (exit_coins != Decimal("52") or exit_gross != Decimal("0.01731")
            or exit_fee != Decimal("0.002785715") or entry_fee != Decimal("0.00277706")
            or Decimal(str(final_fill["gross"])) != Decimal("0.00077")
            or Decimal(str(final_fill["fee"])) != Decimal("0.00058784")):
        raise RecoveryRefused(
            f"authoritative totals changed: qty={exit_coins} gross={exit_gross} "
            f"exit_fee={exit_fee} entry_fee={entry_fee}")
    entry_price = Decimal(str(entry_fill["price"]))
    return {
        "event": "r245_w4_arb_recovery_truth",
        "record_id": TRADE_RECORD_ID, "symbol": SYMBOL,
        "entry_order_id": entry_fill["ord_id"], "entry_trade_id": entry_fill["trade_id"],
        "entry_price": float(entry_price), "entry_contracts": entry_fill["contracts"],
        "entry_coin_qty": entry_fill["coin_qty"], "entry_fee": float(entry_fee),
        "exit_contracts": float(exit_contracts), "closed_quantity": float(exit_coins),
        "exit_gross": float(exit_gross), "exit_fees": float(exit_fee),
        "total_fees": float(total_fees), "net_pnl": float(net),
        "exit_price": final_fill["price"], "exit_reason": "stop_loss",
        "pnl_ratio": float(net / (entry_price * exit_coins)),
        "final_fill": final_fill, "exit_fills": exits,
        "fills_count": len(normalized), "fills": normalized,
    }


def _table_names(conn: sqlite3.Connection) -> List[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name")]


def _rows_for_table(conn: sqlite3.Connection, table: str):
    try:
        cur = conn.execute(f'SELECT rowid AS __rowid, * FROM "{table}" ORDER BY rowid')
        return [dict(r) for r in cur.fetchall()]
    except sqlite3.OperationalError:
        return [dict(r) for r in conn.execute(f'SELECT * FROM "{table}"')]


def _canon(row: Dict[str, Any]) -> str:
    return json.dumps(row, ensure_ascii=False, sort_keys=True, default=str,
                      separators=(",", ":"))


def _row_hash(row: Dict[str, Any]) -> str:
    return hashlib.sha256(_canon(row).encode("utf-8")).hexdigest()


def table_fingerprints(conn: sqlite3.Connection) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for table in _table_names(conn):
        h = hashlib.sha256()
        for row in _rows_for_table(conn, table):
            h.update(_row_hash(row).encode("ascii"))
            h.update(b"\n")
        out[table] = h.hexdigest()
    return out


def affected_row_maps(conn: sqlite3.Connection) -> Dict[str, Dict[str, str]]:
    return {t: {str(r.get("__rowid", i)): _row_hash({k: v for k, v in r.items() if k != "__rowid"})
                for i, r in enumerate(_rows_for_table(conn, t))}
            for t in sorted(ADJUSTED_TABLES)}


def _one(conn: sqlite3.Connection, sql: str, params: Tuple[Any, ...] = ()):
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def _all(conn: sqlite3.Connection, sql: str, params: Tuple[Any, ...] = ()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def read_state(conn: sqlite3.Connection) -> Dict[str, Any]:
    rec = _one(conn, "SELECT * FROM trade_records WHERE id=?", (TRADE_RECORD_ID,))
    trade = _one(conn, "SELECT * FROM trades WHERE trade_id=?", (TRADE_RECORD_ID,))
    ledger = _all(conn, "SELECT claim_key,symbol,source,ord_id,trade_id,status,coin_qty,"
                        "gross_pnl,fee,size,px,applied_trade_id,trade_record_id "
                        "FROM authoritative_fill_ledger WHERE applied_trade_id=? OR trade_record_id=? "
                        "ORDER BY created_at", (TRADE_RECORD_ID, TRADE_RECORD_ID))
    links = _all(conn, "SELECT claim_key,trade_id,status,applied_qty,applied_gross,"
                       "applied_fee,applied_pnl FROM ledger_trade_links WHERE trade_id=? "
                       "ORDER BY created_at", (TRADE_RECORD_ID,))
    # SELECT * keeps read-only dry-run compatible with the pre-W3 schema
    # (resolution_* columns are added only by an explicit --apply migration).
    quarantine = _one(conn, "SELECT * FROM ledger_quarantine WHERE quarantine_key=?",
                      (QUARANTINE_KEY,))
    snap = None
    if "trade_lifecycle_snapshots" in _table_names(conn):
        snap = _one(conn, "SELECT record_id,symbol,state,closed_quantity,remaining_quantity,"
                          "entry_fee,exit_fees,realized_pnl,last_exit_price,last_exit_reason,"
                          "snapshot_hash FROM trade_lifecycle_snapshots WHERE record_id=?",
                    (TRADE_RECORD_ID,))
    totals = _one(conn, "SELECT COUNT(*) n,COALESCE(SUM(coin_qty),0) qty,"
                        "COALESCE(SUM(gross_pnl),0) gross,COALESCE(SUM(fee),0) fee "
                        "FROM authoritative_fill_ledger WHERE applied_trade_id=? "
                        "AND status IN ('applied','records_synced')", (TRADE_RECORD_ID,))
    return {"record": rec, "trade": trade, "ledger": ledger, "links": links,
            "quarantine": quarantine, "snapshot": snap, "applied_totals": totals,
            "unresolved_quarantine": int(conn.execute(
                "SELECT COUNT(*) FROM ledger_quarantine WHERE resolved=0").fetchone()[0]),
            "nonterminal_ledger": int(conn.execute(
                "SELECT COUNT(*) FROM authoritative_fill_ledger "
                "WHERE status NOT IN ('applied','records_synced')").fetchone()[0])}


def _ledger_initial(ledger: List[Dict[str, Any]]) -> bool:
    if len(ledger) != 2:
        return False
    a = next((r for r in ledger if r["ord_id"] == "4214050069555163137"), None)
    b = next((r for r in ledger if r["ord_id"] == "4214057955651989505"), None)
    if a is None or b is None:
        return False
    return (a["claim_key"] == "okx_fill:4214050069555163137:410797269"
            and a["source"] == "order_tracking" and a["status"] == "records_synced"
            and _close(a["coin_qty"], 21.0) and _close(a["gross_pnl"], 0.00294)
            and _close(a["fee"], 0.001122975)
            and b["claim_key"] == "okx_fill:4214057955651989505:410798463"
            and b["source"] == "algo" and b["status"] == "records_synced"
            and _close(b["coin_qty"], 20.0) and _close(b["gross_pnl"], 0.0136)
            and _close(b["fee"], 0.0010749))


def is_initial_state(state: Dict[str, Any]) -> bool:
    rec, trade, q = state["record"], state["trade"], state["quarantine"]
    if not rec or not trade or not q:
        return False
    return (
        rec["status"] == "closed" and _close(rec["quantity"], 11.0)
        and _close(rec["pnl"], 0.014342125000000028)
        and _close(rec["fees"], 0.004974935) and rec["exit_reason"] == "ghost_close"
        and _close(rec["filled_price"], 0.10681) and _close(rec["margin"], 2.77862)
        and trade["exit_reason"] == "stop_loss" and _close(trade["quantity"], 52.0)
        and _close(trade["pnl_usdt"], 0.013466866000000036)
        and _close(trade["fees"], 0.002785715)
        and _close(trade["slippage_cost"], 0.000587455)
        and _close(trade["funding_cost"], 0.000117491)
        and _close(trade["spread_cost"], 0.000352473)
        and _close(trade["exit_price"], 0.10688)
        and _ledger_initial(state["ledger"]) and len(state["links"]) == 2
        and state["snapshot"] is None and q["resolved"] == 0
        and q["quarantine_key"] == QUARANTINE_KEY
        and state["unresolved_quarantine"] == 1)


def is_recovered_state(state: Dict[str, Any], truth: Dict[str, Any]) -> bool:
    rec, trade, q, snap = state["record"], state["trade"], state["quarantine"], state["snapshot"]
    if not rec or not trade or not q or not snap:
        return False
    totals = state["applied_totals"]
    return (
        rec["status"] == "closed" and _close(rec["quantity"], truth["closed_quantity"])
        and _close(rec["pnl"], truth["net_pnl"]) and _close(rec["fees"], truth["total_fees"])
        and rec["exit_reason"] == truth["exit_reason"]
        and _close(rec["filled_price"], truth["exit_price"])
        and _close(rec["pnl_percent"], truth["net_pnl"] / _num(rec["margin"]) * 100.0)
        and _close(rec["slippage_cost"], 0.0) and _close(rec["funding_cost"], 0.0)
        and _close(rec["spread_cost"], 0.0)
        and trade["exit_reason"] == truth["exit_reason"]
        and _close(trade["quantity"], truth["closed_quantity"])
        and _close(trade["pnl_usdt"], truth["net_pnl"]) and _close(trade["fees"], truth["exit_fees"])
        and _close(trade["pnl"], truth["pnl_ratio"])
        and _close(trade["exit_price"], truth["exit_price"])
        and _close(trade["slippage_cost"], 0.0) and _close(trade["funding_cost"], 0.0)
        and _close(trade["spread_cost"], 0.0)
        and _close(trade["direction_gross_pnl_usdt"], truth["exit_gross"])
        and _ledger_initial(state["ledger"][:2] if len(state["ledger"]) == 3 else [])
        and len(state["ledger"]) == 3
        and any(r["claim_key"] == FINAL_CLAIM_KEY and r["status"] == "records_synced"
                and r["source"] == "fills" and _close(r["coin_qty"], 11.0)
                and _close(r["gross_pnl"], 0.00077) and _close(r["fee"], 0.00058784)
                for r in state["ledger"])
        and totals["n"] == 3 and _close(totals["qty"], truth["closed_quantity"])
        and _close(totals["gross"], truth["exit_gross"])
        and _close(totals["fee"], truth["exit_fees"])
        and any(l["claim_key"] == FINAL_CLAIM_KEY and l["status"] == "records_synced"
                for l in state["links"])
        and snap["state"] == TERMINAL_STATE
        and _close(snap["closed_quantity"], truth["closed_quantity"])
        and _close(snap["remaining_quantity"], 0.0)
        and _close(snap["entry_fee"], truth["entry_fee"])
        and _close(snap["exit_fees"], truth["exit_fees"])
        and _close(snap["realized_pnl"], truth["net_pnl"])
        and snap["last_exit_reason"] == truth["exit_reason"]
        and q["resolved"] == 1 and q["resolution_code"] == RESOLUTION_CODE
        and str(q.get("resolution_ref") or "") != ""
        and state["unresolved_quarantine"] == 0 and state["nonterminal_ledger"] == 0)


def _expected_snapshot(truth: Dict[str, Any], trade: Dict[str, Any], rec: Dict[str, Any]):
    snap = replace_snapshot(TerminalPositionSnapshot(
        record_id=TRADE_RECORD_ID, symbol=SYMBOL, strategy_name=str(rec.get("strategy_name") or ""),
        direction="long", quantity=0.0, closed_quantity=truth["closed_quantity"],
        avg_cost=truth["entry_price"], entry_fee=truth["entry_fee"],
        total_fees=truth["exit_fees"], realized_pnl_usdt=truth["net_pnl"],
        gross_pnl_usdt=truth["exit_gross"], leverage=int(rec.get("leverage") or 2),
        opened_at=str(trade.get("entry_time") or ""),
        terminal_at=str(trade.get("exit_time") or ""),
        exit_price=truth["exit_price"], exit_reason=truth["exit_reason"],
        state=TERMINAL_STATE, revision=1, signal_type=str(rec.get("signal_type") or ""),
        trace_id=str(rec.get("trace_id") or "")))
    return snap


def _snapshot_insert(conn: sqlite3.Connection, snap: TerminalPositionSnapshot, now: float) -> None:
    payload = asdict(snap)
    payload["schema_version"] = SCHEMA_VERSION
    conn.execute(
        "INSERT INTO trade_lifecycle_snapshots"
        "(record_id,schema_version,symbol,strategy_name,direction,opened_at,terminal_at,"
        "closed_quantity,remaining_quantity,avg_cost,last_exit_price,last_exit_reason,"
        "entry_fee,exit_fees,realized_pnl,gross_pnl,leverage,state,revision,"
        "signal_type,trace_id,snapshot_hash,payload_json,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (snap.record_id, SCHEMA_VERSION, snap.symbol, snap.strategy_name, snap.direction,
         snap.opened_at, snap.terminal_at, snap.closed_quantity, snap.quantity,
         snap.avg_cost, snap.exit_price, snap.exit_reason, snap.entry_fee, snap.total_fees,
         snap.realized_pnl_usdt, snap.gross_pnl_usdt, snap.leverage, snap.state,
         snap.revision, snap.signal_type, snap.trace_id, snap.snapshot_hash,
         json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
         now, now))


def apply_recovery(conn: sqlite3.Connection, truth: Dict[str, Any], *,
                   evidence_ref: str, evidence_sha256: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Single transaction from verified initial state to verified recovered state."""
    now = time.time() if now is None else float(now)
    conn.row_factory = sqlite3.Row
    state = read_state(conn)
    if is_recovered_state(state, truth):
        return {"status": "already_recovered", "changed": False}
    if not is_initial_state(state):
        rec, trade = state.get("record"), state.get("trade")
        raise RecoveryRefused(
            "database does not match exact initial incident state; refusing. "
            f"record={rec and {k: rec.get(k) for k in ('status','quantity','pnl','fees','exit_reason')}} "
            f"trade={trade and {k: trade.get(k) for k in ('quantity','pnl_usdt','fees','exit_reason')}} "
            f"ledger_rows={len(state.get('ledger') or [])} "
            f"quarantine={state.get('quarantine')} snapshot={state.get('snapshot')}")
    rec, trade = state["record"], state["trade"]
    final_fill = truth["final_fill"]
    final_net = final_fill["gross"] - final_fill["fee"]
    before_state = {
        "trade": {k: trade.get(k) for k in (
            "pnl_usdt", "pnl", "fees", "quantity", "exit_price", "exit_reason",
            "slippage_cost", "funding_cost", "spread_cost", "direction_gross_pnl_usdt")},
        "record": {k: rec.get(k) for k in (
            "status", "quantity", "pnl", "pnl_percent", "fees", "filled_price",
            "exit_reason", "close_time", "slippage_cost", "funding_cost", "spread_cost")},
    }
    expected_after = {
        "trade": {"pnl_usdt": truth["net_pnl"], "pnl": truth["pnl_ratio"],
                  "fees": truth["exit_fees"], "quantity": truth["closed_quantity"],
                  "exit_price": truth["exit_price"], "exit_reason": truth["exit_reason"],
                  "slippage_cost": 0.0, "funding_cost": 0.0, "spread_cost": 0.0,
                  "direction_gross_pnl_usdt": truth["exit_gross"]},
        "record": {"status": "closed", "quantity": truth["closed_quantity"],
                   "pnl": truth["net_pnl"],
                   "pnl_percent": truth["net_pnl"] / _num(rec["margin"]) * 100.0,
                   "fees": truth["total_fees"], "filled_price": truth["exit_price"],
                   "exit_reason": truth["exit_reason"],
                   "close_time": str(trade.get("exit_time") or "").replace("T", " "),
                   "slippage_cost": 0.0, "funding_cost": 0.0, "spread_cost": 0.0},
    }
    snap = _expected_snapshot(truth, trade, rec)
    before_fp = table_fingerprints(conn)
    before_rows = affected_row_maps(conn)
    old_rowids = {
        "trades": _one(conn, "SELECT rowid rid FROM trades WHERE trade_id=?",
                       (TRADE_RECORD_ID,))["rid"],
        "trade_records": _one(conn, "SELECT rowid rid FROM trade_records WHERE id=?",
                              (TRADE_RECORD_ID,))["rid"],
        "ledger_quarantine": _one(conn, "SELECT rowid rid FROM ledger_quarantine WHERE quarantine_key=?",
                                  (QUARANTINE_KEY,))["rid"],
    }
    evidence = {
        "schema": "r245_w4_recovery.v1", "evidence_ref": evidence_ref,
        "evidence_sha256": evidence_sha256, "truth": {
            k: truth[k] for k in ("closed_quantity", "entry_fee", "exit_fees", "total_fees",
                                  "exit_gross", "net_pnl", "exit_price", "exit_reason")},
        "final_fill": final_fill, "before": before_state, "after": expected_after,
        "terminal_snapshot_hash": snap.snapshot_hash,
    }
    evidence_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True, default=str)
    try:
        conn.execute("BEGIN IMMEDIATE")
        payload = {"op": "recovery_authoritative_fill", "recovery": True,
                   "evidence_ref": evidence_ref, "evidence_sha256": evidence_sha256,
                   "raw_fill": final_fill["raw"], "normalized": final_fill}
        conn.execute(
            "INSERT INTO authoritative_fill_ledger"
            "(claim_key,symbol,source,ord_id,trade_id,bill_ts_ms,gross_pnl,fee,size,px,status,"
            "applied_trade_id,created_at,applied_at,payload,coin_qty,contracts,strategy_name,"
            "direction,exit_reason,trade_record_id,journal_applied_at,records_synced_at,last_error,"
            "attempts,updated_at,quarantine_reason,group_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,'records_synced',?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,'','')",
            (FINAL_CLAIM_KEY, SYMBOL, "fills", FINAL_ORD_ID, FINAL_TRADE_ID,
             int(final_fill["ts_ms"]), final_fill["gross"], final_fill["fee"],
             final_fill["contracts"], final_fill["price"], TRADE_RECORD_ID, now, now,
             json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
             final_fill["coin_qty"], final_fill["contracts"], rec.get("strategy_name", "trend"),
             "sell", truth["exit_reason"], TRADE_RECORD_ID, now, now, "", now))
        conn.execute(
            "INSERT INTO ledger_trade_links"
            "(claim_key,trade_id,symbol,applied_qty,applied_gross,applied_fee,applied_pnl,"
            "before_json,expect_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (FINAL_CLAIM_KEY, TRADE_RECORD_ID, SYMBOL, final_fill["coin_qty"],
             final_fill["gross"], final_fill["fee"], final_net,
             json.dumps(before_state, ensure_ascii=False, sort_keys=True),
             json.dumps(expected_after, ensure_ascii=False, sort_keys=True),
             "records_synced", now, now))
        _snapshot_insert(conn, snap, now)
        conn.execute(
            "UPDATE trades SET pnl_usdt=?,pnl=?,fees=?,win=1,exit_reason=?,exit_price=?,"
            "slippage_cost=0,funding_cost=0,spread_cost=0,direction_gross_pnl_usdt=?,"
            "direction_realized=1,quantity=? WHERE trade_id=?",
            (truth["net_pnl"], truth["pnl_ratio"], truth["exit_fees"], truth["exit_reason"],
             truth["exit_price"], truth["exit_gross"], truth["closed_quantity"], TRADE_RECORD_ID))
        conn.execute(
            "UPDATE trade_records SET quantity=?,pnl=?,pnl_percent=?,fees=?,status='closed',"
            "exit_reason=?,filled_price=?,close_time=?,slippage_cost=0,funding_cost=0,"
            "spread_cost=0 WHERE id=?",
            (truth["closed_quantity"], truth["net_pnl"],
             truth["net_pnl"] / _num(rec["margin"]) * 100.0, truth["total_fees"],
             truth["exit_reason"], truth["exit_price"],
             str(trade.get("exit_time") or "").replace("T", " "), TRADE_RECORD_ID))
        cur = conn.execute(
            "UPDATE ledger_quarantine SET resolved=1,resolved_at=?,resolution_code=?,"
            "resolution_ref=?,resolved_by=?,evidence_json=? "
            "WHERE quarantine_key=? AND resolved=0",
            (now, RESOLUTION_CODE, evidence_ref, "r245_recover_arb_4214046094093168641.py",
             evidence_json, QUARANTINE_KEY))
        if cur.rowcount != 1:
            raise RecoveryRefused("target quarantine row did not update exactly once")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    after_state = read_state(conn)
    if not is_recovered_state(after_state, truth):
        raise RecoveryRefused("post-apply verification failed")
    after_fp = table_fingerprints(conn)
    after_rows = affected_row_maps(conn)
    diff_errors: List[str] = []
    for table, digest in before_fp.items():
        if table not in ADJUSTED_TABLES and after_fp.get(table) != digest:
            diff_errors.append(f"unexpected change in unrelated table {table}")
    expected_added = {"authoritative_fill_ledger": 1, "ledger_trade_links": 1,
                      "trade_lifecycle_snapshots": 1, "trades": 0, "trade_records": 0,
                      "ledger_quarantine": 0}
    for table in ADJUSTED_TABLES:
        before_map = before_rows.get(table, {})
        after_map = after_rows.get(table, {})
        if set(before_map) - set(after_map):
            diff_errors.append(f"{table}: rows deleted")
        changed = {k for k in before_map if k in after_map and before_map[k] != after_map[k]}
        allowed_changed = {str(old_rowids[table])} if table in old_rowids else set()
        if not changed.issubset(allowed_changed):
            diff_errors.append(f"{table}: unexpected changed rowids {sorted(changed - allowed_changed)}")
        added = set(after_map) - set(before_map)
        if len(added) != expected_added[table]:
            diff_errors.append(f"{table}: added {len(added)} rows, expected {expected_added[table]}")
    if diff_errors:
        raise RecoveryRefused("whitelist diff verification failed after commit: " + "; ".join(diff_errors))
    return {
        "status": "recovered", "changed": True, "final_claim_key": FINAL_CLAIM_KEY,
        "snapshot_hash": snap.snapshot_hash, "net_pnl": truth["net_pnl"],
        "exit_fees": truth["exit_fees"], "total_fees": truth["total_fees"],
        "closed_quantity": truth["closed_quantity"], "quarantine_resolved": True,
        "changed_tables": sorted(ADJUSTED_TABLES),
        "unrelated_tables_unchanged": len([t for t in before_fp if t not in ADJUSTED_TABLES]),
        "after_state": after_state,
    }


def backup_database(db_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"trading_pre_r245_w4_recovery_{stamp}.db"
    src = sqlite3.connect(str(db_path), timeout=30)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dest


def run(db_path: Path, evidence_path: Path, *, apply: bool = False,
        backup_dir: Optional[Path] = None, evidence_ref: str = "",
        report_path: Optional[Path] = None) -> Dict[str, Any]:
    evidence_bytes = evidence_path.read_bytes()
    evidence_sha = hashlib.sha256(evidence_bytes).hexdigest()
    payload = json.loads(evidence_bytes.decode("utf-8"))
    truth = derive_truth(payload.get("fills") or [])
    ref = evidence_ref or str(evidence_path.relative_to(ROOT)).replace("\\", "/")
    if not apply:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            state = read_state(conn)
            if is_recovered_state(state, truth):
                result = {"status": "already_recovered", "mode": "read_only", "changed": False}
            elif is_initial_state(state):
                result = {"status": "ready_for_apply", "mode": "read_only", "changed": False,
                          "truth": {k: truth[k] for k in (
                              "closed_quantity", "entry_fee", "exit_fees", "total_fees",
                              "exit_gross", "net_pnl", "exit_price", "exit_reason")},
                          "final_claim_key": FINAL_CLAIM_KEY, "quarantine_key": QUARANTINE_KEY}
            else:
                raise RecoveryRefused("state is neither verified initial nor recovered")
            if report_path:
                report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2,
                                                   default=str) + "\n", encoding="utf-8")
            return result
        finally:
            conn.close()
    backup_path = None
    if backup_dir is not None:
        backup_path = backup_database(db_path, backup_dir)
    # Additive schema creation/migration only (new snapshot/plan/quarantine columns).
    AuthoritativeFillLedger(str(db_path))
    schema_conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        ensure_snapshot_schema_sqlite(schema_conn)
        schema_conn.commit()
    finally:
        schema_conn.close()
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RecoveryRefused("quick_check failed before apply")
        result = apply_recovery(conn, truth, evidence_ref=ref, evidence_sha256=evidence_sha)
        result.update({"mode": "apply", "db": str(db_path), "evidence": str(evidence_path),
                       "evidence_sha256": evidence_sha})
        if backup_path is not None:
            result["backup_path"] = str(backup_path)
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RecoveryRefused("quick_check failed after apply")
        if report_path:
            report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2,
                                               default=str) + "\n", encoding="utf-8")
        return result
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(ROOT / "data" / "trading.db"))
    ap.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    ap.add_argument("--apply", action="store_true", help="apply single whitelist transaction")
    ap.add_argument("--backup-dir", default=str(ROOT / "backups"))
    ap.add_argument("--no-backup", action="store_true", help="only for an isolated candidate copy")
    ap.add_argument("--evidence-ref", default="")
    ap.add_argument("--report", default="")
    args = ap.parse_args()
    try:
        result = run(
            Path(args.db).resolve(), Path(args.evidence).resolve(), apply=args.apply,
            backup_dir=None if args.no_backup else Path(args.backup_dir).resolve(),
            evidence_ref=args.evidence_ref,
            report_path=Path(args.report).resolve() if args.report else None)
    except RecoveryRefused as exc:
        print(json.dumps({"status": "refused", "reason": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
