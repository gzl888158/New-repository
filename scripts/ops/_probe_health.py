#!/usr/bin/env python3
"""Read-only health probe for daily ops inspection."""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sqlite3
from pathlib import Path

BASE = Path(r"E:\新建文件夹\okx_quant_trading")

def check_db():
    db = BASE / "data" / "trading.db"
    if not db.exists():
        print("DB NOT FOUND")
        return
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row

    # trade_records stats
    rows = conn.execute("SELECT COUNT(*) as c FROM trade_records WHERE status='closed'").fetchone()
    total = conn.execute("SELECT COUNT(*) as c FROM trade_records").fetchone()
    pnl_sum = conn.execute("SELECT SUM(pnl) as s FROM trade_records WHERE status='closed'").fetchone()
    print(f"trade_records: {total['c']} total, {rows['c']} closed, pnl_sum={pnl_sum['s']}")

    # recent reconciliation
    try:
        recon = conn.execute("SELECT * FROM pnl_reconciliation ORDER BY timestamp DESC LIMIT 3").fetchall()
        print("\nRecent reconciliation:")
        for r in recon:
            d = dict(r)
            print(f"  {d.get('timestamp','?')} | db_realized={d.get('db_realized_pnl','?')} | "
                  f"okx_total={d.get('okx_total_pnl','?')} | gap={d.get('gap','?')} | "
                  f"gap_alert={d.get('gap_alert','?')}")
    except Exception as e:
        print(f"reconciliation table: {e}")

    # check if since filter works
    try:
        first_ts = conn.execute(
            "SELECT MIN(timestamp) as t FROM pnl_reconciliation"
        ).fetchone()
        print(f"\nFirst reconciliation ts: {first_ts['t']}")
        if first_ts['t']:
            since_rows = conn.execute(
                "SELECT close_time, pnl FROM trade_records WHERE status='closed' AND close_time >= ? ORDER BY close_time DESC LIMIT 3",
                (first_ts['t'],)
            ).fetchall()
            since_sum = conn.execute(
                "SELECT SUM(pnl) as s FROM trade_records WHERE status='closed' AND close_time >= ?",
                (first_ts['t'],)
            ).fetchone()
            print(f"Since {first_ts['t']}: pnl_sum={since_sum['s']}")
            for r in since_rows:
                print(f"  {r['close_time']} | pnl={r['pnl']}")
    except Exception as e:
        print(f"since check: {e}")

    conn.close()

if __name__ == "__main__":
    check_db()
