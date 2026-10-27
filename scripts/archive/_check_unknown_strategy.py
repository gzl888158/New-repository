"""检查 unknown 策略那笔 -832 USDT 记录的时间"""
import sqlite3
from datetime import datetime, timedelta

conn = sqlite3.connect("data/trading.db")
cur = conn.cursor()

# 查 unknown 记录
cur.execute(
    "SELECT strategy_name, symbol, pnl, close_time FROM trade_records "
    "WHERE strategy_name = 'unknown' OR strategy_name IS NULL"
)
print("=== unknown/NULL strategy_name 记录 ===")
for r in cur.fetchall():
    print(r)

# 查近 3 天 unknown 是否参与冻结判定
cutoff = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
cur.execute(
    "SELECT COUNT(*) FROM trade_records WHERE strategy_name='unknown' AND close_time >= ?",
    (cutoff,)
)
recent_count = cur.fetchone()[0]
print(f"\n近 3 天 'unknown' 记录数: {recent_count}")
print(f"cutoff: {cutoff}")

# 近 3 天 close_time < cutoff 的 unknown 不会触发冻结
if recent_count == 0:
    print("✅ unknown 记录不在 3 天窗口内，不会参与冻结判定")
else:
    print("⚠️ unknown 记录在窗口内，需要处理")

conn.close()
