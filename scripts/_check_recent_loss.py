"""近 2 小时亏损来源分析"""
import sqlite3
from datetime import datetime, timedelta

conn = sqlite3.connect("data/trading.db")
cur = conn.cursor()

cutoff = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
print(f"cutoff: {cutoff}\n")

# 近 2 小时平仓记录
cur.execute(
    "SELECT strategy_name, symbol, pnl, close_time, status FROM trade_records "
    "WHERE close_time >= ? ORDER BY close_time ASC",
    (cutoff,),
)
rows = cur.fetchall()
print(f"=== 近 2h 平仓记录: {len(rows)} 条 ===")
total = 0.0
for r in rows:
    total += (r[2] or 0)
    print(f"  {r[4]:10s} {r[0]:12s} {r[1]:22s} pnl={r[2]:>10.4f}  {r[3]}")
print(f"  TOTAL = {total:.4f} USDT\n")

# 当前持仓
cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
tables = [t[0] for t in cur.fetchall()]
print(f"tables: {tables}")

conn.close()
