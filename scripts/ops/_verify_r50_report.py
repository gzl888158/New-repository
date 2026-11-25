import os, re, json, sqlite3, datetime
L = re.compile(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)')
files = [os.path.join("data", "logs", "system_2026-11-2%d.log" % i) for i in (0, 1)]
lines = []
for f in files:
    if not os.path.exists(f):
        print("MISSING", f)
        continue
    with open(f, "r", encoding="utf-8", errors="replace") as fh:
        for l in fh:
            m = L.match(l)
            if m:
                lines.append((m.group(1), l))
print("stamped_total", len(lines))
BOOT = "2026-11-21T20:33:33"
win = [l for t, l in lines if t >= BOOT]
print("win_lines", len(win), "win_first", win[0][:19] if win else None, "win_last", win[-1][:19] if win else None)

def cnt(sub, pool=None):
    pool = win if pool is None else pool
    return sum(1 for l in pool if sub in l)

today = [l for t, l in lines if t.startswith("2026-11-21")]
print("--- window (since 20:33:33) ---")
for k in ["#129 正解A liveness 构造", "liveness loop started", "liveness 回执", "已放开", "本次豁免发布摘除",
          "Event loop blocked", "KillSwitch restored as ENABLED"]:
    print(repr(k), cnt(k))
print("CRITICAL_win", sum(1 for l in win if "| CRITICAL |" in l))
print("EMERGENCY_WIN", cnt("EMERGENCY REGIME DETECTED"))
print("ERROR_win", [l[:120] for l in win if "| ERROR |" in l])
print("--- today (11-21) ---")
for k in ["EMERGENCY REGIME DETECTED", "Capital utilization reconciliation failed", "禁止进攻性资金调配",
          "RiskGate BLOCKED", "告警无投递通道", "close_qty_zero_no_exchange_position",
          "Reducing position by 50%", "Full close threshold reached", "检测到框架外持仓",
          "Orphan position tracked", "Drawdown 8", "no positions to reduce"]:
    print(repr(k), sum(1 for l in today if k in l))
# dispositions announced on exempt symbols
ex = set()
for k in json.load(open(os.path.join("data", "manual_override_positions.json"), encoding="utf-8")):
    ex.add(k.split(":")[0])
print("exempt_full_symbols", len(ex), sorted(ex)[:6])
hit = [l for l in today if ("Reducing position by 50%" in l or "Full close threshold reached" in l)
       and any(s in l for s in ex)]
print("announced_on_exempt_today", len(hit))
print("--- state files ---")
for f in ["kill_switch_state.json", "manual_override_positions.json", "risk_status.json", "heartbeat.json"]:
    p = os.path.join("data", f)
    print(f, datetime.datetime.fromtimestamp(os.path.getmtime(p)).isoformat(timespec="seconds"))
print("--- db ---")
c = sqlite3.connect(os.path.join("data", "trading.db"))
boot_dt = datetime.datetime.fromisoformat("2026-11-21T20:33:33")
day0 = datetime.datetime(2026, 11, 21).timestamp()
print("orders_since_boot", c.execute("SELECT COUNT(*) FROM orders WHERE create_time >= ?", (boot_dt.timestamp(),)).fetchone()[0])
print("orders_today", c.execute("SELECT COUNT(*) FROM orders WHERE create_time >= ?", (day0,)).fetchone()[0])
print("trade_records_since_boot", c.execute("SELECT COUNT(*) FROM trade_records WHERE strftime('%Y-%m-%dT%H:%M:%S', exit_time) >= ?", ("2026-11-21T20:33:33",)).fetchone()[0])
print("reject_reason_dist_today", c.execute("SELECT reject_reason, COUNT(*) FROM orders WHERE create_time >= ? GROUP BY 1", (day0,)).fetchall())
