import os, re, sqlite3, datetime, collections
END = "2026-11-21T21:00:00"
BOOT = "2026-11-21T20:33:33"
f = os.path.join("data", "logs", "system_2026-11-21.log")
L = re.compile(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)')
recs = [l.rstrip() for l in open(f, encoding="utf-8", errors="replace") if L.match(l)]
ts = [L.match(l).group(1) for l in recs]
win = [l for l, t in zip(recs, ts) if BOOT <= t < END]
print("last_line_ts", ts[-1], "win_lines", len(win))
def c(sub):
    return sum(1 for l in win if sub in l)
for k in ["EMERGENCY REGIME DETECTED", "已放开", "本次豁免发布摘除", "liveness 回执", "Event loop blocked",
          "KillSwitch restored as ENABLED", "liveness"]:
    print("WIN", k, c(k))
print("WIN CRITICAL", sum(1 for l in win if "| CRITICAL |" in l), "WIN ERROR", sum(1 for l in win if "| ERROR |" in l))
print("WIN ERROR list", [l[:100] for l in win if "| ERROR |" in l])
def d(sub):
    return sum(1 for l, t in zip(recs, ts) if t.startswith("2026-11-21") and sub in l)
for k in ["EMERGENCY REGIME DETECTED", "RiskGate BLOCKED", "告警无投递通道", "禁止进攻性资金调配",
          "Capital utilization reconciliation failed", "Orphan position tracked", "检测到框架外持仓"]:
    print("DAY", k, d(k))
tr = re.compile(r"Reducing position by \d+% for ([A-Z0-9]+-USDT-SWAP)")
fc = re.compile(r"Full close threshold reached for ([A-Z0-9]+-USDT-SWAP)")
le = re.compile(r"Position loss [0-9.]+% exceeds full close threshold for ([A-Z0-9]+-USDT-SWAP)")
day = [l for l, t in zip(recs, ts) if t.startswith("2026-11-21")]
print("DAY reduce50", sum(1 for l in day if tr.search(l)), "fullclose_reached", sum(1 for l in day if fc.search(l)),
      "loss_exceeds", sum(1 for l in day if le.search(l)))
db = sqlite3.connect(os.path.join("data", "trading.db"))
q = "SELECT COUNT(*) FROM trade_records WHERE replace(close_time,'T',' ') > '{}'"
print("trade_records_since_boot", db.execute(q.format("2026-11-21 20:33:33")).fetchone()[0])
print("trade_records_today", db.execute(q.format("2026-11-21 00:00:00")).fetchone()[0])
print("trades_today", db.execute("SELECT COUNT(*), ROUND(SUM(pnl_usdt),4), ROUND(SUM(fee),4) FROM trades WHERE replace(exit_time,'T',' ') > '2026-11-21 00:00:00'").fetchone())
o = sqlite3.connect(os.path.join("data", "orders.db"))
bt = datetime.datetime.fromisoformat(BOOT).timestamp()
d0 = datetime.datetime(2026, 11, 21).timestamp()
print("orders_since_boot", o.execute("SELECT COUNT(*) FROM orders WHERE create_time >= ?", (bt,)).fetchone()[0])
print("orders_today", o.execute("SELECT COUNT(*) FROM orders WHERE create_time >= ?", (d0,)).fetchone()[0])
print("orders_today_status", o.execute("SELECT status, COUNT(*) FROM orders WHERE create_time >= ? GROUP BY 1", (d0,)).fetchall())
print("exempt_mtime", datetime.datetime.fromtimestamp(os.path.getmtime(os.path.join("data", "manual_override_positions.json"))).isoformat(timespec="seconds"))
print("ks_mtime", datetime.datetime.fromtimestamp(os.path.getmtime(os.path.join("data", "kill_switch_state.json"))).isoformat(timespec="seconds"))
print("ks_body", open(os.path.join("data", "kill_switch_state.json"), encoding="utf-8").read()[:260])
