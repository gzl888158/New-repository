import os, re, json, sqlite3, datetime, collections
f = os.path.join("data", "logs", "system_2026-11-21.log")
L = re.compile(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)')
recs = []
for l in open(f, encoding="utf-8", errors="replace"):
    m = L.match(l)
    if m:
        recs.append((m.group(1), l.rstrip()))
ex = {k.split(":")[0] for k in json.load(open(os.path.join("data", "manual_override_positions.json"), encoding="utf-8"))}
BOOT = "2026-11-21T20:33:33"
win = [l for t, l in recs if t >= BOOT]
print("win", len(win), win[0][:19], "->", win[-1][:19], "minutes", round((datetime.datetime.fromisoformat(win[-1][:19]) - datetime.datetime.fromisoformat(win[0][:19])).total_seconds() / 60, 1))

R1 = re.compile(r"Reducing position by (\d+)% for ([A-Z0-9]+-USDT-SWAP)")
R2 = re.compile(r"Full close threshold reached for ([A-Z0-9]+-USDT-SWAP)")
R3 = re.compile(r"Position loss [0-9.]+% exceeds full close threshold for ([A-Z0-9]+-USDT-SWAP)")
R4 = re.compile(r"SKIPPED\(manual_override guard\)")
buckets = collections.Counter()
skipped = collections.Counter()
first = last = {}
for t, l in recs:
    for tag, rx, gi in (("reduce50", R1, 2), ("fullclose_reached", R2, 1), ("loss_exceeds", R3, 1)):
        m = rx.search(l)
        if m:
            buckets[(tag, m.group(gi) in ex, m.group(gi))] += 1
            k = (tag, m.group(gi))
            first.setdefault(k, t); last[k] = t
    if R4.search(l):
        skipped[l[:200]] += 1
tot_ex = sum(v for (tag, isex, sym), v in buckets.items() if isex)
print("announce_by_tag_exempt", {t: sum(v for (tg, i, s), v in buckets.items() if tg == t and i) for t in ("reduce50", "fullclose_reached", "loss_exceeds")})
print("announce_non_exempt", {k: v for k, v in buckets.items() if not k[1]})
print("TOTAL_announce_on_exempt", tot_ex, "by_symbol", {s: sum(v for (tg, i, sy), v in buckets.items() if sy == s) for s in ex if any(sy == s for (_, _, sy) in buckets)})
print("span", {k: (first[k][:19], last[k][:19]) for k in first})
print("SKIPPED_guard_lines", sum(skipped.values()))
for k, v in skipped.most_common(6):
    print("  ", v, k[:160])
print("ORPHAN_skip_CRIT", sum(1 for t, l in recs if "孤儿持仓止损/止盈循环 已跳过" in l), "cond_hb", sum(1 for t, l in recs if "条件单心跳补挂止损/止盈 已跳过" in l))

c = sqlite3.connect(os.path.join("data", "trading.db"))
tb = datetime.datetime.fromisoformat(BOOT).timestamp()
print("trade_records_since_boot", c.execute("SELECT COUNT(*) FROM trade_records WHERE replace(exit_time,'T',' ') > '2026-11-21 20:33:33'").fetchone()[0])
print("trade_records_today", c.execute("SELECT COUNT(*) FROM trade_records WHERE replace(exit_time,'T',' ') > '2026-11-21 00:00:00'").fetchone()[0])
print("trading.db tables", [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()][:20])
