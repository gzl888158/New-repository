"""验证修复后的 max_drawdown"""
import sqlite3
from datetime import datetime, timedelta

DB = "data/trading.db"
STRATEGY = "grid"
DAYS = 3
MIN_EQUITY_BASE = 1.0  # 与 adaptive_controller 修复一致

conn = sqlite3.connect(DB)
cur = conn.cursor()
cutoff = (datetime.now() - timedelta(days=DAYS)).strftime("%Y-%m-%d %H:%M:%S")

cur.execute("""
    SELECT close_time, pnl FROM trade_records
    WHERE strategy_name = ? AND status='closed' AND close_time IS NOT NULL AND close_time >= ?
    ORDER BY close_time ASC LIMIT 200
""", (STRATEGY, cutoff))
rows = cur.fetchall()

equity_curve = []
running = 0.0
for _, pnl in rows:
    running += (pnl or 0.0)
    equity_curve.append(running)

# 旧公式
max_eq_old = equity_curve[0]
mdd_old = 0.0
for eq in equity_curve:
    max_eq_old = max(max_eq_old, eq)
    if max_eq_old != 0:
        mdd_old = max(mdd_old, (max_eq_old - eq) / abs(max_eq_old))

# 新公式（修复后）
max_eq_new = equity_curve[0]
mdd_new = 0.0
for eq in equity_curve:
    max_eq_new = max(max_eq_new, eq)
    base = max(abs(max_eq_new), MIN_EQUITY_BASE)
    mdd_new = max(mdd_new, (max_eq_new - eq) / base)

print(f"窗口 {DAYS} 天 / n={len(rows)}")
print(f"  旧公式 max_drawdown = {mdd_old:.4f} ({mdd_old*100:.2f}%)")
print(f"  新公式 max_drawdown = {mdd_new:.4f} ({mdd_new*100:.2f}%)")
print(f"  冻结阈值 = 0.15 (15%)")
print(f"  旧公式判定: {'FROZEN' if mdd_old > 0.15 else 'OK'}")
print(f"  新公式判定: {'FROZEN' if mdd_new > 0.15 else 'OK'}")

# 各窗口
print(f"\n=== 各窗口新公式 ===")
for d in [1, 2, 3, 7]:
    co = (datetime.now() - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("""
        SELECT pnl FROM trade_records
        WHERE strategy_name = ? AND status='closed' AND close_time IS NOT NULL AND close_time >= ?
        ORDER BY close_time ASC LIMIT 200
    """, (STRATEGY, co))
    rs = cur.fetchall()
    if not rs:
        print(f"  days={d}: 无数据")
        continue
    eq = 0.0
    curve = []
    for (p,) in rs:
        eq += (p or 0.0)
        curve.append(eq)
    peak = curve[0]
    mdd = 0.0
    for e in curve:
        peak = max(peak, e)
        base = max(abs(peak), MIN_EQUITY_BASE)
        mdd = max(mdd, (peak - e) / base)
    verdict = "FROZEN" if mdd > 0.15 else "OK"
    print(f"  days={d}: n={len(rs)}  new_max_dd={mdd:.4f} ({mdd*100:.2f}%)  → {verdict}")

conn.close()
