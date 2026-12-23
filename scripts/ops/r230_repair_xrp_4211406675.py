#!/usr/bin/env python3
"""r230 whitelist repair: XRP trade 4211406675225849857 contaminated by float dust.

Live preconditions (r229 pid10752):
  * first lifecycle closed 7.000000000000001 - 3 - 4 = 8.88e-16 and left a
    zombie _open_positions snapshot because TradeJournal tested remaining<=0;
  * next entry (same symbol/direction) was `_add_to_position` on that zombie:
    old closed_quantity/fees/realized PnL/leverage metadata leaked into the new
    lifecycle and the final close was quarantined post_apply_state_mismatch;
  * ghost cleanup later overwrote exit reason to ghost_close and quantities.

OKX fills truth used here (read-only fetched 2026-12-23):
  entry order 4211406675225849857: 0.07 contracts @0.7734, fee 0.0027069,
    fillTime 1798012099440
  exit order 4211407189011312641: 0.07 contracts @0.7735, fillPnl 0.0007,
    fee 0.00270725, fillTime 1798012114752
Correct lifecycle: qty=7.000000000000001 coins; gross=0.000699999999999923;
exit_fee=0.00270725; net=pnl_usdt=-0.002007250000000077;
records.fees=entry_fee+exit_fee=0.0054141499999999995; entry recorded from the
new order's raw_json metadata (confidence/signal_id).

Default is dry-run/read-only. `--apply` changes only the whitelisted rows for
this claim inside one transaction and refuses if any precondition changed.
Run only after the trading stack is stopped and a SQLite backup exists.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TRADE_ID = "4211406675225849857"
ORD_ID = "4211407189011312641"
CLAIM_KEY = "okx_fill:4211407189011312641:978373401"
Q_KEY = CLAIM_KEY + ":post_apply_state_mismatch"
ENTRY_FILL_MS = 1798012099440  # OKX fills entry 4211406675225849857
EXPECTED_CURRENT = {
    "trade": {"quantity": 14.0, "exit_reason": "ghost_close",
              "pnl_usdt": -0.0014059999999999754, "exit_price": 0.7734,
              "fees": 0.005405999999999999},
    "record": {"status": "closed", "exit_reason": "ghost_close",
               "pnl": -0.0014059999999999754, "fees": 0.01081,
               "filled_price": 0.7734, "quantity": 8.881784197001252e-16},
    "ledger": {"status": "quarantined", "quarantine_reason": "post_apply_state_mismatch",
               "fee": 0.00270725, "gross_pnl": 0.000699999999999923,
               "tree": None},
    "link": {"status": "applying", "applied_fee": 0.00270725,
             "applied_gross": 0.000699999999999923},
}


def _close(a, b, *, tol=1e-9):
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return a == b
    return math.isclose(a, b, rel_tol=tol, abs_tol=tol)


def _check(name, cur, expected):
    for k, v in expected.items():
        if k == "tree":
            continue
        got = cur[k]
        if isinstance(v, str):
            if str(got) != v:
                raise RuntimeError(f"precondition failed {name}.{k}: {got!r} != {v!r}")
        elif not _close(got, v):
            raise RuntimeError(f"precondition failed {name}.{k}: {got!r} != {v!r}")


def _one(con, sql, params=()):
    row = con.execute(sql, params).fetchone()
    return dict(row) if row else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "trading.db"))
    ap.add_argument("--orders-db", default=str(ROOT / "data" / "orders.db"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    db = Path(args.db)
    if not db.exists():
        raise SystemExit(f"db missing: {db}")
    mode = "ro" if not args.apply else "rw"
    con = sqlite3.connect(f"file:{db.as_posix()}?mode={mode}", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        trade = _one(con, "SELECT * FROM trades WHERE trade_id=?", (TRADE_ID,))
        rec = _one(con, "SELECT * FROM trade_records WHERE id=?", (TRADE_ID,))
        led = _one(con, "SELECT * FROM authoritative_fill_ledger WHERE claim_key=?", (CLAIM_KEY,))
        link = _one(con, "SELECT * FROM ledger_trade_links WHERE claim_key=?", (CLAIM_KEY,))
        q = _one(con, "SELECT * FROM ledger_quarantine WHERE claim_key=? ORDER BY id LIMIT 1", (CLAIM_KEY,))
        if not all((trade, rec, led, link, q)):
            raise RuntimeError("one or more whitelist rows are missing")
        _check("trade", trade, EXPECTED_CURRENT["trade"])
        _check("record", rec, EXPECTED_CURRENT["record"])
        _check("ledger", led, {"status": "quarantined", "quarantine_reason": "post_apply_state_mismatch",
                                "fee": 0.00270725, "gross_pnl": 0.000699999999999923})
        _check("link", link, {"status": "applying", "applied_fee": 0.00270725,
                               "applied_gross": 0.000699999999999923})
        if int(q["resolved"] or 0) != 0 or str(q["reason"]) != "post_apply_state_mismatch":
            raise RuntimeError("quarantine row is not the expected unresolved row")

        # Reconstruct from the r228 ledger claim + the verified OKX fill semantics.
        qty = float(led["coin_qty"])
        gross = float(led["gross_pnl"])
        exit_fee = float(led["fee"])
        net = gross - exit_fee
        entry_price = float(trade["entry_price"])
        exit_price = float(led["px"])
        leverage = int(trade["leverage"] or 1)
        before = json.loads(link["before_json"] or "{}")
        entry_fee = float((before.get("record") or {}).get("fees") or 0.0)
        if entry_fee <= 0:
            raise RuntimeError("before_json entry fee missing")
        rec_fees = entry_fee + exit_fee
        margin = qty * entry_price / leverage
        if entry_price <= 0:
            raise RuntimeError("entry price invalid")
        ratio = ((exit_price - entry_price) / entry_price
                 if str(trade["direction"]).lower() == "long"
                 else (entry_price - exit_price) / entry_price)
        pnl_percent = net / margin * 100.0 if margin > 0 else 0.0
        entry_dt = datetime.fromtimestamp(ENTRY_FILL_MS / 1000)
        exit_dt = datetime.fromtimestamp(int(led["bill_ts_ms"]) / 1000)
        # New order metadata was lost when _add_to_position kept the old snapshot.
        ocon = sqlite3.connect(f"file:{Path(args.orders_db).as_posix()}?mode=ro", uri=True)
        ocon.row_factory = sqlite3.Row
        try:
            orow = _one(ocon, "SELECT raw_json,cl_ord_id FROM orders WHERE exchange_order_id=?", (TRADE_ID,))
        finally:
            ocon.close()
        raw = json.loads(orow["raw_json"]) if orow and orow.get("raw_json") else {}
        new_trade = {
            "exit_price": exit_price, "quantity": qty, "fees": exit_fee,
            "pnl": ratio, "pnl_usdt": net, "win": int(net > 0),
            "exit_reason": str(led["exit_reason"] or "unknown"),
            "entry_time": entry_dt.isoformat(), "exit_time": exit_dt.isoformat(),
            "direction_gross_pnl_usdt": gross, "direction_realized": 1,
            "entry_price": entry_price,
            "confidence": float(raw.get("confidence") or trade["confidence"] or 0.0),
            "signal_id": str(raw.get("signal_id") or ""),
            "decision_context": json.dumps(raw.get("decision_context") or {}, ensure_ascii=False),
            "mfe_usdt": 0.0, "mae_usdt": 0.0,  # no live excursion samples in truth window
        }
        new_rec = {
            "status": "closed", "quantity": qty, "pnl": net, "fees": rec_fees,
            "filled_price": exit_price, "exit_reason": str(led["exit_reason"] or "unknown"),
            "pnl_percent": pnl_percent,
            "close_time": exit_dt.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "slippage_cost": 0.0, "funding_cost": 0.0, "spread_cost": 0.0,
        }
        expected = {
            "trade": {"exit_reason": new_trade["exit_reason"], "fees": new_trade["fees"],
                      "pnl_usdt": new_trade["pnl_usdt"], "quantity": qty},
            "record": {"status": "closed", "quantity": qty, "pnl": net, "fees": rec_fees,
                       "filled_price": exit_price, "exit_reason": new_trade["exit_reason"],
                       "slippage_cost": 0.0, "funding_cost": 0.0, "spread_cost": 0.0},
        }
        report = {
            "db": str(db), "apply": bool(args.apply), "claim_key": CLAIM_KEY,
            "precondition": "PASS", "truth": {"qty": qty, "gross": gross, "exit_fee": exit_fee,
                                              "net": net, "entry_fee": entry_fee, "rec_fees": rec_fees,
                                              "exit_price": exit_price},
            "before": {"trade_qty": trade["quantity"], "trade_pnl": trade["pnl_usdt"],
                       "trade_fees": trade["fees"], "record_fees": rec["fees"],
                       "record_exit_reason": rec["exit_reason"], "ledger_status": led["status"],
                       "link_status": link["status"]},
            "new_trade": new_trade, "new_record": new_rec,
            "new_expected": expected,
        }
        if not args.apply:
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
            return
        now = time.time()
        try:
            con.execute("BEGIN IMMEDIATE")
            sets = ", ".join(f"{k}=?" for k in new_trade)
            cur = con.execute(f"UPDATE trades SET {sets} WHERE trade_id=? AND quantity=? AND exit_reason=?",
                              (*new_trade.values(), TRADE_ID, 14.0, "ghost_close"))
            if cur.rowcount != 1:
                raise RuntimeError("trade update rowcount != 1")
            sets = ", ".join(f"{k}=?" for k in new_rec)
            cur = con.execute(f"UPDATE trade_records SET {sets} WHERE id=? AND exit_reason=?",
                              (*new_rec.values(), TRADE_ID, "ghost_close"))
            if cur.rowcount != 1:
                raise RuntimeError("record update rowcount != 1")
            cur = con.execute(
                "UPDATE ledger_trade_links SET expect_json=?,status='records_synced',updated_at=? "
                "WHERE claim_key=? AND status='applying'",
                (json.dumps(expected, ensure_ascii=False, sort_keys=True), now, CLAIM_KEY))
            if cur.rowcount != 1:
                raise RuntimeError("link update rowcount != 1")
            cur = con.execute(
                "UPDATE authoritative_fill_ledger SET status='records_synced',applied_trade_id=?,"
                "applied_at=COALESCE(applied_at,?),journal_applied_at=COALESCE(journal_applied_at,?),"
                "records_synced_at=COALESCE(records_synced_at,?),updated_at=?,last_error='',"
                "quarantine_reason='' WHERE claim_key=? AND status='quarantined'",
                (TRADE_ID, now, now, now, now, CLAIM_KEY))
            if cur.rowcount != 1:
                raise RuntimeError("ledger update rowcount != 1")
            cur = con.execute("UPDATE ledger_quarantine SET resolved=1 WHERE claim_key=? AND resolved=0",
                              (CLAIM_KEY,))
            if cur.rowcount != 1:
                raise RuntimeError("quarantine update rowcount != 1")
            con.commit()
        except Exception:
            con.rollback()
            raise
        report["committed_at"] = now
        report["ledger_stats"] = dict(con.execute(
            "SELECT status,COUNT(*) FROM authoritative_fill_ledger GROUP BY status").fetchall())
        report["unresolved_quarantine"] = con.execute(
            "SELECT COUNT(*) FROM ledger_quarantine WHERE resolved=0").fetchone()[0]
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    finally:
        con.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"r230 repair REFUSED: {exc}", file=sys.stderr)
        raise SystemExit(2)
