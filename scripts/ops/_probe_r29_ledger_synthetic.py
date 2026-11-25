"""#147 外延取证：notification_log.jsonl / metrics_pipeline.jsonl 里的测试伪造记录。

只读扫描。判定口径＝内容特征（测试 fixture 的字面量），不靠 mtime（实盘也在写同一文件）。
"""
import json
import os
from collections import Counter
from datetime import datetime

DATA = "data"


def tail_schema(fp, n=1):
    out = []
    with open(fp, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(line)
                if len(out) > n:
                    out.pop(0)
    return out


def scan(fp, patterns):
    """patterns: {label: predicate(rec) or callable on raw line}"""
    counts = Counter()
    total = 0
    with open(fp, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            total += 1
            for label, pred in patterns.items():
                if pred(line):
                    counts[label] += 1
    return total, counts


for name in ("notification_log.jsonl", "metrics_pipeline.jsonl", "parameter_write_audit.jsonl",
             "expired_residue_cleaner_audit.jsonl"):
    fp = os.path.join(DATA, name)
    if not os.path.exists(fp):
        print("%s 不存在" % name)
        continue
    print("\n" + "=" * 78)
    print("%s  %dB  mtime %s" % (name, os.path.getsize(fp),
          datetime.fromtimestamp(os.path.getmtime(fp)).strftime("%m-%d %H:%M:%S")))
    for ln in tail_schema(fp):
        print("  tail: %s" % ln[:300])

# notification：测试 fixture 的字面量（test_p2_defensive_regressions 用 title="test"/message="hello"）
fp = os.path.join(DATA, "notification_log.jsonl")
pats = {
    'title=="test"': lambda l: '"title": "test"' in l or '"title":"test"' in l,
    'message=="hello"': lambda l: '"message": "hello"' in l or '"message":"hello"' in l,
    'title 含 test': lambda l: 'test' in l.lower() and '"title"' in l,
}
total, c = scan(fp, pats)
print("\n=== notification_log.jsonl：总 %d 行 ===" % total)
for k, v in c.most_common():
    print("  %-22s %d" % (k, v))
# 按 status/channel 分布，找结构性异常
stat, chan = Counter(), Counter()
with open(fp, encoding="utf-8", errors="replace") as fh:
    for line in fh:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        stat[str(rec.get("status"))] += 1
        chan[str(rec.get("channel"))] += 1
print("  status:", dict(stat))
print("  channel:", dict(chan))

# metrics_pipeline：按 record 类型/标签聚类
fp = os.path.join(DATA, "metrics_pipeline.jsonl")
keys = Counter()
samples = {}
n = 0
with open(fp, encoding="utf-8", errors="replace") as fh:
    for line in fh:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        n += 1
        k = str(rec.get("metric_type") or rec.get("type") or rec.get("name") or "?")
        keys[k] += 1
        samples.setdefault(k, line.strip()[:220])
print("\n=== metrics_pipeline.jsonl：解析 %d 行，Top 类型 ===" % n)
for k, v in keys.most_common(12):
    print("  %-34s %6d" % (k[:34], v))
    print("      e.g. %s" % samples[k])
