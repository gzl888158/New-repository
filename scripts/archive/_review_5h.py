"""近 5 小时亏损复盘：A.时间分段 B.平仓原因 C.峰值留存 D.币种贡献"""
import sqlite3
from datetime import datetime, timedelta

conn = sqlite3.connect("data/trading.db")
cur = conn.cursor()

cutoff = (datetime.now() - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")
print(f"now={datetime.now():%Y-%m-%d %H:%M:%S}  cutoff={cutoff}\n")

# ---------- trades 表（策略闭环记录）----------
print("=" * 70)
print("A. trades 表近 5h 平仓明细")
print("=" * 70)
cur.execute("PRAGMA table_info(trades)")
cols = [c[1] for c in cur.fetchall()]
cur.execute(
    "SELECT symbol, strategy_name, direction, quantity, leverage, entry_time, exit_time, "
    "pnl, pnl_usdt, win, exit_reason, entry_price, exit_price, fees "
    "FROM trades WHERE COALESCE(exit_time, created_at) >= ? "
    "ORDER BY COALESCE(exit_time, created_at) ASC", (cutoff,))
rows = cur.fetchall()
print(f"平仓笔数: {len(rows)}\n")
total_pnl = 0.0
wins = 0
for r in rows:
    sym, strat, direc, qty, lev, et, xt, pnl, pnl_usd, win, reason, ep, xp, fees = r
    total_pnl += (pnl_usd or 0)
    wins += 1 if (win or 0) else 0
    print(f"{str(xt)[:19]} {sym:18s} {direc:5s} qty={qty:<10g} {lev}x "
          f"pnl={pnl_usd:>9.4f} win={win} reason={reason}")
if rows:
    print(f"\n合计 pnl_usdt={total_pnl:.4f}  胜率={wins/len(rows):.1%} ({wins}/{len(rows)})")

# ---------- 平仓原因贡献 ----------
print("\n" + "=" * 70)
print("B. 平仓原因贡献")
print("=" * 70)
cur.execute(
    "SELECT exit_reason, COUNT(*), SUM(pnl_usdt), AVG(pnl_usdt) "
    "FROM trades WHERE COALESCE(exit_time, created_at) >= ? GROUP BY exit_reason ORDER BY 3", (cutoff,))
for reason, n, s, a in cur.fetchall():
    print(f"  {str(reason):28s} n={n:<4d} sum={s:>9.4f} avg={a:>8.4f}")

# ---------- 币种贡献 ----------
print("\n" + "=" * 70)
print("C. 币种贡献")
print("=" * 70)
cur.execute(
    "SELECT symbol, COUNT(*), SUM(pnl_usdt), SUM(CASE WHEN win=1 THEN 1 ELSE 0 END) "
    "FROM trades WHERE COALESCE(exit_time, created_at) >= ? GROUP BY symbol ORDER BY 3", (cutoff,))
for sym, n, s, w in cur.fetchall():
    print(f"  {sym:20s} n={n:<4d} sum={s:>9.4f} wins={w}")

# ---------- 权益曲线 ----------
print("\n" + "=" * 70)
print("D. account_history 权益轨迹（每 30 分钟）")
print("=" * 70)
cur.execute(
    "SELECT timestamp, total_equity, available_balance, unrealized_pnl "
    "FROM account_history WHERE timestamp >= ? ORDER BY timestamp ASC", (cutoff,))
eq_rows = cur.fetchall()
last_bucket = None
prev_eq = None
for ts, eq, bal, upnl in eq_rows:
    hh, mm = int(ts[11:13]), int(ts[14:16])
    bucket = (hh * 60 + mm) // 30
    if bucket != last_bucket:
        last_bucket = bucket
        delta = "" if prev_eq is None else f" Δ={eq - prev_eq:+.4f}"
        print(f"  {ts[:19]} eq={eq:>10.4f} upnl={upnl:>9.4f}{delta}")
        prev_eq = eq

# ---------- 当前持仓 ----------
print("\n" + "=" * 70)
print("E. 当前持仓（position_history 最新快照/币种聚合）")
print("=" * 70)
cur.execute(
    "SELECT symbol, side, quantity, avg_cost, mark_price, unrealized_pnl, leverage, timestamp "
    "FROM position_history ORDER BY timestamp DESC LIMIT 15")
for r in cur.fetchall():
    print(f"  {r[7][:19]} {r[0]:20s} {r[1]:6s} qty={r[2]:<10g} cost={r[3]:.5f} "
          f"mark={r[4]:.5f} upnl={r[5]:>9.4f} {r[6]}x")

conn.close()
