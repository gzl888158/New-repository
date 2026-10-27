"""验证当前仓位 + grid 下单 + 冻结细节"""
import sqlite3
from datetime import datetime

conn = sqlite3.connect("data/trading.db")
cur = conn.cursor()

print("=== position_history 最新 8 条 ===")
cur.execute(
    "SELECT symbol, side, quantity, avg_cost, mark_price, unrealized_pnl, timestamp "
    "FROM position_history ORDER BY timestamp DESC LIMIT 8")
for r in cur.fetchall():
    print(f"  {r[6][:19]}  {r[0]:20s} {r[1]:6s} qty={r[2]:<10g} cost={r[3]:.5f} mark={r[4]:.5f} upnl={r[5]:.4f}")

print("\n=== trades 近 30 分钟 ===")
co = (datetime.now().timestamp() - 1800)
cur.execute(
    "SELECT symbol, strategy_name, direction, quantity, pnl, exit_reason, COALESCE(exit_time, created_at) "
    "FROM trades WHERE COALESCE(exit_time, created_at) >= ? ORDER BY 7 DESC LIMIT 10",
    (datetime.fromtimestamp(co).strftime("%Y-%m-%d %H:%M:%S"),))
rows = cur.fetchall()
if not rows:
    print("  (无)")
for r in rows:
    print(f"  {r}")

conn.close()

print("\n=== 冻结细节与 grid 信号（20:17 后） ===")
import re
with open("logs/trading_2026-10-10.log", "r", encoding="utf-8", errors="ignore") as f:
    lines = f.readlines()
recent = [l for l in lines if l >= "2026-10-10 20:17"]
pat = re.compile(r"FreezePolicy|max_drawdown|consecutive|grid.*signal|signal.*grid|ARB-USDT|detect_freeze|probe|观察期")
seen = 0
for l in recent:
    if pat.search(l) and seen < 25:
        print("  " + l.rstrip()[:215])
        seen += 1
