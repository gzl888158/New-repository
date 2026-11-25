#!/usr/bin/env python3
"""Diagnose reconciliation failure."""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sqlite3
from pathlib import Path

BASE = Path(r"E:\新建文件夹\okx_quant_trading")
DB = BASE / "data" / "trading.db"

conn = sqlite3.connect(str(DB))
conn.row_factory = sqlite3.Row

print("=== DB Open Positions ===")
try:
    opens = conn.execute("SELECT * FROM trade_records WHERE status='open'").fetchall()
    print(f"Open records: {len(opens)}")
    total_margin = 0
    for r in opens:
        d = dict(r)
        m = float(d.get('margin') or 0)
        total_margin += m
        print(f"  {d.get('symbol')} {d.get('side')} qty={d.get('quantity')} margin={m} strategy={d.get('strategy')} status={d.get('status')}")
    print(f"Total strategy margin: {total_margin}")
except Exception as e:
    print(f"Error querying trade_records: {e}")

# Also check if there's a separate positions table
print("\n=== Check positions table ===")
try:
    pos = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%posit%'").fetchall()
    for p in pos:
        print(f"Table: {p['name']}")
except Exception as e:
    print(f"Error: {e}")

conn.close()
print("\n=== Done ===")
