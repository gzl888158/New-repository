#!/usr/bin/env python3
"""Deep diagnosis of the stale ARB open record."""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sqlite3
from pathlib import Path

BASE = Path(r"E:\新建文件夹\okx_quant_trading")
DB = BASE / "data" / "trading.db"

conn = sqlite3.connect(str(DB))
conn.row_factory = sqlite3.Row

print("=== Stale Open Record Full Details ===")
opens = conn.execute("SELECT * FROM trade_records WHERE status='open'").fetchall()
for r in opens:
    for k, v in dict(r).items():
        print(f"  {k}: {v}")
    print()

# Also check closed records for ARB
print("=== Recent ARB closed records ===")
arb_closed = conn.execute(
    "SELECT * FROM trade_records WHERE symbol LIKE '%ARB%' AND status='closed' ORDER BY close_time DESC LIMIT 5"
).fetchall()
for r in arb_closed:
    d = dict(r)
    print(f"  {d.get('close_time')} | side={d.get('side')} qty={d.get('quantity')} pnl={d.get('pnl')} status={d.get('status')}")

conn.close()
print("\n=== Done ===")
