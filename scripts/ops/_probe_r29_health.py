"""第二十九轮实盘健康只读采样：risk_status 摘要 + 14:19 之后（观察期收尾）的事件计数。"""
import json
import re
from collections import Counter

CUT = "14:19:00"

r = json.load(open("data/risk_status.json", encoding="utf-8"))
print("risk_status 顶层键:", list(r)[:14])
print("标量字段:", {k: v for k, v in list(r.items())[:12] if not isinstance(v, (dict, list))})

pat = ("gate CLOSED", "gate OPENED", "Account risk check error: TimeoutError:",
       "过期豁免登记不再生效", "SYSTEM_API_LATENCY_WARNING", "STALL", "Traceback",
       "OrderPatrolService", "startup sync")
c = Counter()
fam = Counter()
ts_re = re.compile(r"^(\S+ \d{2}:\d{2}:\d{2})")
for line in open("logs/trading_2026-11-19.log", encoding="utf-8", errors="replace"):
    m = ts_re.match(line)
    if not m or m.group(1)[-8:] < CUT:
        continue
    for p in pat:
        if p in line:
            c[p] += 1
    if " | ERROR " in line:
        fam[line.split(" | ERROR ")[-1].strip()[:52]] += 1

print("\n=== %s 之后（本轮观察期尾段）===" % CUT)
for p in pat:
    print("  %-42s %d" % (p, c.get(p, 0)))
print("\nERROR 家族 Top:")
for k, v in fam.most_common(8):
    print("  %4d  %s" % (v, k))
if not fam:
    print("  (无)")
