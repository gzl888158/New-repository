import os, re, json, collections, sqlite3, datetime, zipfile
L = re.compile(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)')
f = os.path.join("data", "logs", "system_2026-11-21.log")
recs = []
with open(f, "r", encoding="utf-8", errors="replace") as fh:
    for l in fh:
        m = L.match(l)
        if m:
            recs.append((m.group(1), l.rstrip("\n")))
print("stamped", len(recs))
ex = {k.split(":")[0] for k in json.load(open(os.path.join("data", "manual_override_positions.json"), encoding="utf-8"))}
print("exempt", len(ex))

# 1) shape census of lines that mention an exempt symbol AND any disposition verb
pat = re.compile(r"Reducing|Full close|close|Close|reduce|Reduce|SKIPPED|止损失效|平仓|减仓|止损|止盈")
c = collections.Counter()
for t, l in recs:
    if any(s in l for s in ex) and pat.search(l):
        shape = re.sub(r"\d+(\.\d+)?", "N", l[20:])[:110]
        c[shape] += 1
print("--- top shapes on exempt symbols ---")
for k, v in c.most_common(25):
    print(v, "|", k)

# 2) window since boot, with the strict boundary
BOOT = "2026-11-21T20:33:33"
win = [l for t, l in recs if t >= BOOT]
print("--- window", len(win), "from", win[0][:19], "to", win[-1][:19])
for k in ["EMERGENCY REGIME DETECTED", "已放开", "本次豁免发布摘除", "liveness 回执", "Event loop blocked"]:
    print(repr(k), sum(1 for l in win if k in l))
print("CRIT", sum(1 for l in win if "| CRITICAL |" in l), "ERR", sum(1 for l in win if "| ERROR |" in l))
print("ERR lines", [l[:110] for l in win if "| ERROR |" in l])

# 3) orders.db
db = os.path.join("data", "orders.db")
print("orders.db tables", [r[0] for r in sqlite3.connect(db).execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()][:12])
c1 = sqlite3.connect(db)
boot_ts = datetime.datetime.fromisoformat(BOOT).timestamp()
day0 = datetime.datetime(2026, 11, 21).timestamp()
for tbl in ("orders",):
    try:
        print(tbl, "since_boot", c1.execute("SELECT COUNT(*) FROM %s WHERE create_time >= ?" % tbl, (boot_ts,)).fetchone()[0],
              "today", c1.execute("SELECT COUNT(*) FROM %s WHERE create_time >= ?" % tbl, (day0,)).fetchone()[0])
        print(tbl, "reason_dist", c1.execute("SELECT reject_reason, COUNT(*) FROM %s WHERE create_time >= ? GROUP BY 1 ORDER BY 2 DESC" % tbl, (day0,)).fetchall())
        print(tbl, "status_dist", c1.execute("SELECT status, COUNT(*) FROM %s WHERE create_time >= ? GROUP BY 1" % tbl, (day0,)).fetchall())
    except Exception as e:
        print(tbl, "ERR", e)
