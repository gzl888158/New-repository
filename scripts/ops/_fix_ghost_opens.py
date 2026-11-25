#!/usr/bin/env python3
"""Fix stale open records that have matching closed records (ghost opens).

Background: The ARB-USDT-SWAP long 154.0 was opened at 00:43:20 and closed at 00:44:31,
but the original open record (id=4096519494775312384) was never updated to 'closed'.
This causes margin_reconciliation_ok=False because the strategy ledger thinks there's
a 5.63 USDT margin usage that doesn't exist on OKX.
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sqlite3
from pathlib import Path
from datetime import datetime

BASE = Path(r"E:\新建文件夹\okx_quant_trading")
DB = BASE / "data" / "trading.db"
BACKUP_DIR = BASE / "data" / "backups"
BACKUP_DIR.mkdir(exist_ok=True)

# Step 1: Backup
backup_name = f"trading_{datetime.now().strftime('%Y%m%d_%H%M%S')}_before_ghost_fix.db"
import shutil
shutil.copy2(str(DB), str(BACKUP_DIR / backup_name))
print(f"Backup created: {backup_name}")

conn = sqlite3.connect(str(DB))
conn.row_factory = sqlite3.Row

# Step 2: Find ghost opens (open records that should be closed)
# For each open record, check if there's a matching closed record 
# (same symbol, side, quantity within tolerance, close_time > create_time)
print("\n=== Checking for ghost open records ===")

opens = conn.execute("SELECT * FROM trade_records WHERE status='open'").fetchall()
ghost_ids = []

for op in opens:
    d = dict(op)
    symbol = d['symbol']
    side = d['side']
    qty = float(d['quantity'])
    op_id = d['id']
    create_time = d['create_time']
    
    # Look for matching closed
    match = conn.execute(
        """SELECT * FROM trade_records 
           WHERE symbol=? AND side=? AND status='closed' 
           AND ABS(quantity - ?) < 0.01
           AND close_time > ?
           ORDER BY close_time ASC LIMIT 1""",
        (symbol, side, qty, create_time)
    ).fetchone()
    
    if match:
        mc = dict(match)
        print(f"  GHOST: {symbol} {side} qty={qty} open_id={op_id} create={create_time}")
        print(f"    matched closed_id={mc['id']} close_time={mc['close_time']}")
        ghost_ids.append(op_id)
    else:
        # No closed match - check if this is truly an open position
        print(f"  CHECK: {symbol} {side} qty={qty} open_id={op_id} - no closed match found")

# Step 3: Fix - update ghost opens to closed with the close time from their match
if ghost_ids:
    print(f"\n=== Fixing {len(ghost_ids)} ghost open records ===")
    for gid in ghost_ids:
        # Find the matching closed record again for close_time
        op = conn.execute("SELECT * FROM trade_records WHERE id=?", (gid,)).fetchone()
        od = dict(op)
        
        match = conn.execute(
            """SELECT * FROM trade_records 
               WHERE symbol=? AND side=? AND status='closed' 
               AND ABS(quantity - ?) < 0.01
               AND close_time > ?
               ORDER BY close_time ASC LIMIT 1""",
            (od['symbol'], od['side'], float(od['quantity']), od['create_time'])
        ).fetchone()
        
        if match:
            mc = dict(match)
            conn.execute(
                "UPDATE trade_records SET status='closed', close_time=?, pnl=?, pnl_percent=? WHERE id=?",
                (mc['close_time'], mc.get('pnl', 0), mc.get('pnl_percent', 0), gid)
            )
            print(f"  Fixed id={gid}: status=closed, close_time={mc['close_time']}, pnl={mc.get('pnl', 0)}")
    
    conn.commit()
    print("\nCommit successful!")
else:
    print("\nNo ghost open records to fix.")

# Step 4: Verify
print("\n=== Verification ===")
remaining_opens = conn.execute("SELECT COUNT(*) as c FROM trade_records WHERE status='open'").fetchone()
print(f"Remaining open records: {remaining_opens['c']}")

if remaining_opens['c'] > 0:
    opens = conn.execute("SELECT symbol, side, quantity, margin FROM trade_records WHERE status='open'").fetchall()
    total_margin = sum(float(d['margin'] or 0) for d in [dict(r) for r in opens])
    print(f"Total strategy margin from open records: {total_margin}")

conn.close()
print("\n=== Done ===")
