"""#128 T+60 空载复测（一次性取证脚本，不提交）。

用法: python scripts/ops/_diag_128_t60.py --end 19:33:00
"""
import argparse
import datetime as dt
import json
import re
import sys
from collections import Counter

STDERR = "logs/main_stderr_20261117.log"
WD = "logs/ops_watchdog.log"
HB = "data/heartbeat.json"
BOOT = "18:33:02"

TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def parse_ts(line):
    m = TS.match(line)
    return dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") if m else None


def read(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.readlines()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", default=None)
    args = ap.parse_args()
    day = dt.date.today().isoformat()
    since = dt.datetime.fromisoformat(f"{day} {BOOT}")
    end = dt.datetime.fromisoformat(f"{day} {args.end}") if args.end else None

    seg_bounds = [
        ("boot 18:33-18:57", since, dt.datetime.fromisoformat(f"{day} 18:57:00")),
        ("regression 18:57-19:04", dt.datetime.fromisoformat(f"{day} 18:57:00"),
         dt.datetime.fromisoformat(f"{day} 19:04:00")),
        ("quiet 19:04-end", dt.datetime.fromisoformat(f"{day} 19:04:00"),
         end or dt.datetime.now()),
    ]

    def seg_of(ts):
        for name, a, b in seg_bounds:
            if a <= ts < b:
                return name
        return None

    st = {name: Counter() for name, _, _ in seg_bounds}
    mx = {name: {} for name, _, _ in seg_bounds}
    gate_seq = []
    stall_lines = []

    for line in read(STDERR):
        if not line.startswith(day):
            continue
        ts = parse_ts(line)
        if ts is None or ts < since or (end and ts > end):
            continue
        s = seg_of(ts)
        if not s:
            continue
        c = st[s]
        if "Event loop blocked" in line:
            c["stall_warn"] += 1
            m = re.search(r"lag=([\d.]+)s.*?stalls=(\d+) blocked_total=([\d.]+)s", line)
            if m:
                mx[s]["lag_max"] = max(mx[s].get("lag_max", 0), float(m.group(1)))
                mx[s]["stalls_cum"] = max(mx[s].get("stalls_cum", 0), int(m.group(2)))
                mx[s]["blocked_total_last"] = float(m.group(3))
            stall_lines.append((ts, line.strip()[-70:]))
        if "slow patrol I/O" in line:
            c["slow_patrol"] += 1
            m = re.search(r"run=([\d.]+)s", line)
            if m:
                mx[s]["patrol_run_max"] = max(mx[s].get("patrol_run_max", 0), float(m.group(1)))
                if float(m.group(1)) >= 5:
                    c["slow_patrol_ge5s"] += 1
        if "patrol I/O timed out" in line:
            c["patrol_timeout"] += 1
            m = re.search(r"running_for>=([\d.]+)s", line)
            if m:
                mx[s]["timeout_for_max"] = max(mx[s].get("timeout_for_max", 0), float(m.group(1)))
        if "trading gate CLOSED" in line:
            c["gate_closed"] += 1
            gate_seq.append((ts, "CLOSED", s))
        if "trading gate OPENED" in line:
            c["gate_opened"] += 1
            gate_seq.append((ts, "OPENED", s))

    print(f"=== #128 T+60  since={since}  end={end or 'now'} ===")
    for name, a, b in seg_bounds:
        span = (b - a).total_seconds() / 60.0
        c = st[name]
        span_s = max(span * 60.0, 1)
        print(f"\n[{name}]  {span:.1f} 分钟")
        print(f"  停摆告警(stall)      : {c['stall_warn']}   最大 lag={mx[name].get('lag_max')}  "
              f"累计 stalls 计数={mx[name].get('stalls_cum')}  blocked_total={mx[name].get('blocked_total_last')}")
        print(f"  slow patrol I/O     : {c['slow_patrol']} ({c['slow_patrol'] / span_s:.3f}/s)  "
              f"其中 >=5s: {c['slow_patrol_ge5s']}  最大 run={mx[name].get('patrol_run_max')}")
        print(f"  patrol 超时(关闸原因): {c['patrol_timeout']}  最大 running_for={mx[name].get('timeout_for_max')}")
        print(f"  gate CLOSED/OPENED  : {c['gate_closed']} / {c['gate_opened']}")

    print("\n=== 停摆事件明细（本轮窗口内全部）===")
    for ts, tail in stall_lines:
        print(f"  {ts}  {tail}")
    if not stall_lines:
        print("  (无)")

    print("\n=== 闸门 CLOSED/OPENED 配对（全部）===")
    for ts, kind, s in gate_seq:
        print(f"  {ts}  {kind}  [{s}]")
    if gate_seq:
        print(f"  最后状态: {gate_seq[-1][1]} @ {gate_seq[-1][0]}")

    acts = Counter()
    ages = []
    for line in read(WD):
        ts = parse_ts(line)
        if ts is None or ts < since or (end and ts > end):
            continue
        m = re.search(r"probe=(\{.*?\}) decision=(\{.*?\})\s*$", line.strip())
        if not m:
            acts["<unparsed>"] += 1
            continue
        d = json.loads(m.group(2))
        p = json.loads(m.group(1))
        acts[str(d.get("action"))] += 1
        ages.append(float(p.get("heartbeat_age", 999)))
    print(f"\n=== ops_watchdog 巡检 ===")
    print(f"  巡检次数={sum(acts.values())}  actions={dict(acts)}")
    if ages:
        print(f"  heartbeat_age: 中位={sorted(ages)[len(ages)//2]:.1f}s  最大={max(ages):.1f}s  "
              f">30s 次数={sum(1 for a in ages if a > 30)}")

    with open(HB, encoding="utf-8") as fh:
        hb = json.load(fh)
    print("\n=== heartbeat ===")
    print("  " + json.dumps(hb, ensure_ascii=False)[:300])


if __name__ == "__main__":
    sys.exit(main())
