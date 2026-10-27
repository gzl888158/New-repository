"""查近 2h 权益变化 + 当前持仓"""
import sqlite3
from datetime import datetime, timedelta

conn = sqlite3.connect("data/trading.db")
cur = conn.cursor()

cutoff = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")

print("=== account_history 近 2h ===")
try:
    cur.execute("PRAGMA table_info(account_history)")
    cols = [c[1] for c in cur.fetchall()]
    print(f"columns: {cols}")
    cur.execute("SELECT * FROM account_history ORDER BY rowid DESC LIMIT 5")
    for r in cur.fetchall():
        print(f"  {r}")
except Exception as e:
    print(f"err: {e}")

print("\n=== equity_curve 近 2h ===")
try:
    cur.execute("PRAGMA table_info(equity_curve)")
    cols = [c[1] for c in cur.fetchall()]
    print(f"columns: {cols}")
    cur.execute("SELECT * FROM equity_curve ORDER BY rowid DESC LIMIT 5")
    for r in cur.fetchall():
        print(f"  {r}")
except Exception as e:
    print(f"err: {e}")

print("\n=== position_history 近 2h ===")
try:
    cur.execute("PRAGMA table_info(position_history)")
    cols = [c[1] for c in cur.fetchall()]
    print(f"columns: {cols}")
    cur.execute("SELECT * FROM position_history ORDER BY rowid DESC LIMIT 5")
    for r in cur.fetchall():
        print(f"  {r}")
except Exception as e:
    print(f"err: {e}")

conn.close()
