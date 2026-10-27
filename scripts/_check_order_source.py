"""权益轨迹 + MAGIC/BAT trades（修正列名）"""
import sqlite3
from datetime import datetime, timedelta

conn = sqlite3.connect("data/trading.db")
cur = conn.cursor()

print("=== trades 表近 3h MAGIC/BAT ===")
co = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
cur.execute(
    "SELECT trade_id, symbol, strategy_name, direction, quantity, leverage, entry_time, exit_time, pnl, exit_reason "
    "FROM trades WHERE (symbol LIKE '%MAGIC%' OR symbol LIKE '%BAT%') "
    "AND COALESCE(entry_time, created_at) >= ? ORDER BY COALESCE(entry_time, created_at) DESC LIMIT 12", (co,))
rows = cur.fetchall()
if not rows:
    print("  (无记录)")
for r in rows:
    print(" ", r)

print("\n=== account_history 权益轨迹（近 3h，每 ~20 分钟采样） ===")
co = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
cur.execute(
    "SELECT timestamp, total_equity, unrealized_pnl FROM account_history "
    "WHERE timestamp >= ? ORDER BY timestamp ASC", (co,))
rows = cur.fetchall()
last_min20 = None
for ts, eq, upnl in rows:
    # 每 20 分钟采样
    hh, mm = int(ts[11:13]), int(ts[14:16])
    bucket = (hh * 60 + mm) // 20
    if bucket != last_min20:
        last_min20 = bucket
        print(f"  {ts[:19]}  eq={eq:.4f}  upnl={upnl:.4f}")

conn.close()
