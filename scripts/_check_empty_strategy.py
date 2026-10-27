"""查 trade_records 中 strategy_name 分布（找空名字来源）"""
import sqlite3

conn = sqlite3.connect("data/trading.db")
cur = conn.cursor()
cur.execute(
    "SELECT strategy_name, COUNT(*) AS n, SUM(pnl) AS total_pnl "
    "FROM trade_records GROUP BY strategy_name ORDER BY n DESC"
)
print("=== strategy_name 分布 ===")
for row in cur.fetchall():
    name, n, pnl = row
    marker = ""
    if name is None or name == "" or (isinstance(name, str) and not name.strip()):
        marker = "  <<<< EMPTY"
    print(f"  {name!r:30s}  n={n:<5d}  pnl={pnl}{marker}")

# 单独看空名字记录详情
cur.execute(
    "SELECT symbol, pnl, open_time, close_time FROM trade_records "
    "WHERE strategy_name IS NULL OR strategy_name = '' OR TRIM(strategy_name) = '' "
    "ORDER BY close_time DESC LIMIT 10"
)
rows = cur.fetchall()
print(f"\n=== 空名字记录 {len(rows)} 条（最近 10 条） ===")
for r in rows:
    print(f"  {r}")

conn.close()
