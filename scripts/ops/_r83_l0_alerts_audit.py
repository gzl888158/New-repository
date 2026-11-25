# -*- coding: utf-8 -*-
"""r83 取证 5：L0 拦截去重、告警投递真实键集、control_audit 的 payload 归因面。"""
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime

REPO = sys.argv[1]
OUT = sys.argv[2]
L = []
def w(s): L.append(str(s))

LOG = os.path.join(REPO, "logs", "trading_2026-11-25.log")
T0 = "2026-11-25 19:32:35"


def ts_of(line):
    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
    return m.group(1) if m else None


events = Counter()
per_min = Counter()
with open(LOG, encoding="utf-8", errors="replace") as f:
    for line in f:
        t = ts_of(line)
        if not t or t < T0 or "layer=L0_kill_switch" not in line:
            continue
        sym = re.search(r"symbol=(\S+)", line)
        st = re.search(r"strategy=(\S+)", line)
        act = re.search(r"action=(\S+)", line)
        key = (t[:16], sym.group(1) if sym else "?", st.group(1) if st else "?",
               act.group(1) if act else "?")
        events[key] += 1
        per_min[t[:16]] += 1
w("L0_block_log_lines=%d distinct(min,symbol,strategy,action)=%d"
  % (sum(events.values()), len(events)))
w("L0_per_min=%s" % sorted(per_min.items()))
w("L0_distinct_sample=%s" % list(events.items())[:8])

# ---- 告警投递：真实键集 + 按投递结论分类 ----
alp = os.path.join(REPO, "data", "alert_delivery.jsonl")
rows = [r.strip() for r in open(alp, encoding="utf-8", errors="replace") if r.strip()]
d0 = json.loads(rows[-1])
w("alert_delivery last row keys=%s" % sorted(d0))
w("alert_delivery last row full=%s" % json.dumps(d0, ensure_ascii=False)[:600])
day = datetime.now().strftime("%Y-%m-%d")
by = Counter()
crit_no_channel = 0
ext = Counter()
for r in rows:
    try:
        d = json.loads(r)
    except Exception:
        continue
    if not str(d.get("ts", "")).startswith(day):
        continue
    sv = str(d.get("severity"))
    dl = d.get("delivery") or d.get("receipt") or d.get("status") or d.get("result")
    ch = d.get("channels") or d.get("channel") or d.get("delivered_to")
    by[(sv, str(dl))] += 1
    if sv in ("CRITICAL", "EMERGENCY") and str(dl) in ("no_channel_configured", "logged_only"):
        crit_no_channel += 1
    if isinstance(ch, list):
        for c in ch:
            ext[str(c)] += 1
    elif ch:
        ext[str(ch)] += 1
w("today_by_(severity,delivery)=%s" % by.most_common(16))
w("today_CRITICAL+EMERGENCY_without_external_channel=%d" % crit_no_channel)
w("channels_seen=%s" % ext.most_common(10))

# ---- control_audit 的 payload：归因面到底有没有 ----
cap = os.path.join(REPO, "data", "control_audit.jsonl")
rows = [r.strip() for r in open(cap, encoding="utf-8", errors="replace") if r.strip()]
w("control_audit rows=%d" % len(rows))
for r in rows[-4:]:
    d = json.loads(r)
    w("  ts=%s action=%s result=%s source=%s" % (
        datetime.fromtimestamp(d["ts"]).strftime("%m-%d %H:%M:%S"), d.get("action"),
        d.get("result"), d.get("source")))
    w("    payload_keys=%s payload=%s" % (sorted((d.get("payload") or {})),
                                          json.dumps(d.get("payload"), ensure_ascii=False)[:300]))
open(OUT, "w", encoding="utf-8").write("\n".join(L) + "\n")
print("\n".join(L))
