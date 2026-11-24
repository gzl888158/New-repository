"""只读排查：把重启后每次 Event loop blocked 归因到停摆窗口内真正在写日志的模块/函数。

用法：./.venv/Scripts/python.exe scripts/ops/_probe_stall_ctx.py "2026-11-15 09:21"
"""
import collections
import re
import sys
from datetime import datetime

LOG = "logs/trading_2026-11-15.log"
SINCE = sys.argv[1] if len(sys.argv) > 1 else "2026-11-15 09:21"
HEAD = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \| \w+ *\| - \| ([\w.]+):(\w+):(\d+)")
LAG = re.compile(r"lag=([\d.]+)s.*stalls=(\d+) blocked_total=([\d.]+)s")


def epoch(prefix):
    return datetime.strptime(prefix, "%Y-%m-%d %H:%M:%S").timestamp()


window = collections.deque()
stalls = []
per_stall = []
counter = collections.Counter()
lag_sum = 0.0

with open(LOG, encoding="utf-8", errors="replace") as handle:
    for line in handle:
        m = HEAD.match(line)
        if not m:
            continue
        ts = epoch(m.group(1))
        tag = f"{m.group(2).split('.')[-2] + '.' if m.group(2).count('.') > 1 else ''}{m.group(2).split('.')[-1]}:{m.group(3)}"
        window.append((ts, tag))
        while window and ts - window[0][0] > 6:
            window.popleft()
        if "Event loop blocked" not in line:
            continue
        if m.group(1) < SINCE:
            continue
        lm = LAG.search(line)
        lag = float(lm.group(1)) if lm else 2.0
        lag_sum += lag
        hits = collections.Counter(t for wts, t in window if ts - lag - 0.05 <= wts <= ts + 0.05)
        per_stall.append((m.group(1), lag, hits.most_common(3)))
        for t, n in hits.items():
            counter[t] += n
        stalls.append(m.group(1))

print(f"post-{SINCE} stalls={len(stalls)} blocked_total={lag_sum:.1f}s")
for ts, lag, top in per_stall:
    print(f"{ts} lag={lag:.2f}s | " + "  ".join(f"{t}x{n}" for t, n in top))
print("--- aggregated tags present inside stall windows ---")
for tag, n in counter.most_common(20):
    print(n, tag)
