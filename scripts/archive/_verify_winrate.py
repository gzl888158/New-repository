"""验证修复后交易胜率：筛选启动时间之后的新交易并统计"""
import sqlite3
from datetime import datetime

DB = "data/trading.db"
CUTOFF = "2026-10-10 12:48:30"  # 本次系统启动时间

conn = sqlite3.connect(DB)
cur = conn.cursor()

print(f"=== cutoff: {CUTOFF} ===\n")

# 方案1: trade_records (主表, 含 pnl + close_time)
print("--- trade_records (closed after cutoff) ---")
cur.execute("""
    SELECT COUNT(*) FROM trade_records
    WHERE close_time IS NOT NULL AND close_time >= ?
""", (CUTOFF,))
total_closed = cur.fetchone()[0]
print(f"closed_count: {total_closed}")

if total_closed > 0:
    cur.execute("""
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
            SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) AS losses,
            SUM(CASE WHEN pnl = 0 THEN 1 ELSE 0 END) AS breakeven,
            ROUND(AVG(pnl), 6) AS avg_pnl,
            ROUND(SUM(pnl), 6) AS total_pnl,
            ROUND(AVG(CASE WHEN pnl > 0 THEN pnl END), 6) AS avg_win,
            ROUND(AVG(CASE WHEN pnl < 0 THEN pnl END), 6) AS avg_loss
        FROM trade_records
        WHERE close_time IS NOT NULL AND close_time >= ?
    """, (CUTOFF,))
    row = cur.fetchone()
    total, wins, losses, be, avg_pnl, total_pnl, avg_win, avg_loss = row
    wr = (wins / total * 100) if total else 0
    rr = abs(avg_win / avg_loss) if (avg_win and avg_loss and avg_loss != 0) else 0
    print(f"total={total} wins={wins} losses={losses} breakeven={be}")
    print(f"win_rate={wr:.2f}%  avg_pnl={avg_pnl}  total_pnl={total_pnl}")
    print(f"avg_win={avg_win}  avg_loss={avg_loss}  RR={rr:.2f}:1")

    print("\n--- per-strategy breakdown ---")
    cur.execute("""
        SELECT strategy_name, COUNT(*) AS n,
               SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
               ROUND(SUM(pnl), 4) AS pnl_sum
        FROM trade_records
        WHERE close_time IS NOT NULL AND close_time >= ?
        GROUP BY strategy_name
        ORDER BY n DESC
    """, (CUTOFF,))
    for r in cur.fetchall():
        s, n, w, p = r
        wr_s = (w / n * 100) if n else 0
        print(f"  {s:30s} n={n:3d}  wins={w:3d}  wr={wr_s:5.2f}%  pnl={p}")

    print("\n--- latest 20 closed trades ---")
    cur.execute("""
        SELECT symbol, strategy_name, side, pnl, close_time
        FROM trade_records
        WHERE close_time IS NOT NULL AND close_time >= ?
        ORDER BY close_time DESC LIMIT 20
    """, (CUTOFF,))
    for r in cur.fetchall():
        print(f"  {r[4]}  {r[0]:20s} {r[1]:15s} {r[2]:5s} pnl={r[3]}")

# 方案2: trades 表 (含 win 标志)
print("\n--- trades (win flag, after cutoff) ---")
try:
    cur.execute("""
        SELECT COUNT(*) FROM trades
        WHERE exit_time IS NOT NULL AND exit_time >= ?
    """, (CUTOFF,))
    n2 = cur.fetchone()[0]
    print(f"closed_count: {n2}")
    if n2 > 0:
        cur.execute("""
            SELECT COUNT(*),
                   SUM(CASE WHEN win=1 THEN 1 ELSE 0 END),
                   ROUND(SUM(pnl_usdt), 6)
            FROM trades
            WHERE exit_time IS NOT NULL AND exit_time >= ?
        """, (CUTOFF,))
        t, w, p = cur.fetchone()
        wr2 = (w / t * 100) if t else 0
        print(f"total={t} wins={w} wr={wr2:.2f}% total_pnl_usdt={p}")
except Exception as e:
    print(f"trades table query failed: {e}")

# 全量历史对照（修复前）
print("\n=== historical baseline (last 7d before cutoff) ===")
cur.execute("""
    SELECT COUNT(*),
           SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END),
           ROUND(AVG(pnl), 6),
           ROUND(SUM(pnl), 6)
    FROM trade_records
    WHERE close_time IS NOT NULL
      AND close_time >= datetime('2026-10-03 12:48:30')
      AND close_time < ?
""", (CUTOFF,))
t, w, a, s = cur.fetchone()
if t:
    wr_h = (w / t * 100) if t else 0
    print(f"total={t} wins={w} wr={wr_h:.2f}% avg_pnl={a} total_pnl={s}")
else:
    print("(no historical data in window)")

conn.close()
