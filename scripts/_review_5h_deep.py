"""深挖：两笔止损详情 + MAGIC 结局 + trade_records 近 14h"""
import sqlite3
from datetime import datetime, timedelta

conn = sqlite3.connect("data/trading.db")
cur = conn.cursor()

print("=" * 70)
print("A. 两笔 ARB 止损完整详情")
print("=" * 70)
cur.execute(
    "SELECT symbol, direction, quantity, leverage, entry_price, exit_price, "
    "entry_time, exit_time, pnl_usdt, fees, slippage_cost, funding_cost, spread_cost, "
    "exit_reason, entry_signal_type, confidence "
    "FROM trades WHERE symbol LIKE '%ARB%' AND COALESCE(exit_time, created_at) >= ? "
    "ORDER BY exit_time",
    ((datetime.now() - timedelta(hours=14)).strftime("%Y-%m-%d %H:%M:%S"),))
for r in cur.fetchall():
    sym, d, q, lev, ep, xp, et, xt, pnl, fees, slip, fund, spread, reason, sig, conf = r
    print(f"\n  {sym} {d} {q}张 {lev}x")
    print(f"  entry={ep}  exit={xp}  价格变动={(xp-ep)/ep:+.3%}")
    print(f"  entry_time={et}")
    print(f"  exit_time ={xt}  reason={reason}")
    print(f"  pnl={pnl:.4f} fees={fees} slippage={slip} funding={fund} spread={spread}")
    print(f"  signal={sig} confidence={conf}")
    try:
        from datetime import datetime as dt
        e = dt.fromisoformat(str(et).replace("Z", ""))
        x = dt.fromisoformat(str(xt).replace("Z", ""))
        print(f"  持仓时长={x - e}")
    except Exception as ex:
        print(f"  时长计算失败: {ex}")

print("\n" + "=" * 70)
print("B. trade_records 表近 14h（含非策略闭环/外部仓位）")
print("=" * 70)
cur.execute("PRAGMA table_info(trade_records)")
print("columns:", [c[1] for c in cur.fetchall()])
co14 = (datetime.now() - timedelta(hours=14)).strftime("%Y-%m-%d %H:%M:%S")
cur.execute(
    "SELECT strategy_name, symbol, pnl, close_time, status FROM trade_records "
    "WHERE close_time >= ? ORDER BY close_time", (co14,))
rr = cur.fetchall()
print(f"\n近 14h trade_records: {len(rr)} 条")
tot = 0.0
for r in rr:
    tot += r[2] or 0
    print(f"  {str(r[3])[:19]} {r[0]:12s} {r[1]:20s} pnl={r[2]:>9.4f} status={r[4]}")
print(f"  合计={tot:.4f}")

print("\n" + "=" * 70)
print("C. MAGIC 历史记录（全部）")
print("=" * 70)
cur.execute(
    "SELECT strategy_name, symbol, pnl, close_time, status FROM trade_records "
    "WHERE symbol LIKE '%MAGIC%' ORDER BY close_time DESC LIMIT 10")
for r in cur.fetchall():
    print(f"  {str(r[3])[:19]} {r[0]:12s} pnl={r[2]:>9.4f} status={r[4]}")
cur.execute(
    "SELECT symbol, strategy_name, direction, pnl_usdt, exit_time, exit_reason FROM trades "
    "WHERE symbol LIKE '%MAGIC%' ORDER BY COALESCE(exit_time, created_at) DESC LIMIT 10")
for r in cur.fetchall():
    print(f"  trades: {r}")

conn.close()
