# -*- coding: utf-8 -*-
"""r83 取证：19:25 之后的 CRITICAL/EMERGENCY（撤回「0 条」误判）。只读。"""
import collections
import glob
import json
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LO, HI = "2026-11-25 19:25", "2026-11-25 23:59"
OUT = os.path.join(REPO, "docs", "ops", "_r83_critical_after_1925_2020.txt")
lines = []


def w(s):
    lines.append(s)


def norm_ts(d):
    return str(d.get("ts", "")).replace("T", " ")


rows = []
path = os.path.join(REPO, "data", "alert_delivery.jsonl")
with open(path, encoding="utf-8", errors="replace") as fh:
    for raw in fh:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rows.append(json.loads(raw))
        except Exception:
            pass
today = [d for d in rows if norm_ts(d).startswith("2026-11-25")]
w("delivery_ledger_today_rows=%d" % len(today))
pairs = collections.Counter((d.get("severity"), d.get("delivery")) for d in today)
w("delivery_ledger_today_pairs=%s" % sorted(pairs.items(), key=lambda x: -x[1]))
w("delivery_ledger_today_sum_pairs=%d" % sum(pairs.values()))
w(
    "delivery_ledger_today_CRIT=%d EMERG=%d"
    % (
        sum(v for k, v in pairs.items() if k[0] == "CRITICAL"),
        sum(v for k, v in pairs.items() if k[0] == "EMERGENCY"),
    )
)
w(
    "delivery_ledger_channels_seen=%s"
    % dict(collections.Counter(json.dumps(d.get("channels")) for d in today))
)
win = [d for d in today if LO <= norm_ts(d)[:16] <= HI]
hi_win = [d for d in win if d.get("severity") in ("CRITICAL", "EMERGENCY")]
w("window_rows_all=%d window_CRIT_EMERG=%d" % (len(win), len(hi_win)))
w(
    "window_by_type=%s"
    % sorted(
        collections.Counter((d.get("severity"), d.get("alert_type")) for d in hi_win).items(),
        key=lambda x: -x[1],
    )
)
w("window_distinct_alert_ids=%d" % len({d.get("alert_id") for d in hi_win}))
w("window_delivery=%s" % dict(collections.Counter(d.get("delivery") for d in hi_win)))
for d in sorted(hi_win, key=norm_ts):
    w(
        "  row ts=%s type=%s delivery=%s msg=%s"
        % (norm_ts(d), d.get("alert_type"), d.get("delivery"), str(d.get("message"))[:120])
    )
pat = re.compile(r"2026-11-25 (19:2[5-9]|19:[3-5]\d|2[01]:\d\d)")
log_hits = collections.Counter()
log_lines = []
for f in glob.glob(os.path.join(REPO, "logs", "*.log")):
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for l in fh:
                if "CRITICAL" in l and pat.match(l):
                    log_hits[os.path.basename(f)] += 1
                    log_lines.append((os.path.basename(f), l.strip()))
    except Exception:
        continue
w("log_CRIT_lines_in_window_by_file=%s" % dict(log_hits))
w("log_CRIT_lines_in_window_total=%d  (同一事件镜像到多个文件，不作单一分母)" % len(log_lines))
seen = {}
for f, l in log_lines:
    key = re.sub(r"^\S+ \S+ \|\S* ?\|? ?", "", l)[:90]
    seen.setdefault(key, (f, l))
w("log_CRIT_distinct_normalized=%d" % len(seen))
for k, (f, l) in list(seen.items())[:12]:
    w("  %s :: %s" % (f, l[:180]))
w("repo=%s" % REPO)
with open(OUT, "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
print("\n".join(lines[:12]))
print("WROTE %s rc=%d" % (OUT, 0 if sys.version_info[0] == 3 else 1))
