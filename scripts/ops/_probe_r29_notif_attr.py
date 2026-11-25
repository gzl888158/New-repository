"""notification_log.jsonl 伪造记录归属量化（只读）：按 title 聚类 + 按 message_id 内嵌毫秒时间戳分小时。"""
import json
import re
from collections import Counter, defaultdict
from datetime import datetime

FP = "data/notification_log.jsonl"
titles = Counter()
hours = Counter()
hours_test = Counter()
n = bad = 0
sig = {"title==test": 0, "hello": 0, "boom": 0}
first_test_ts = last_test_ts = None
per_day = Counter()

with open(FP, encoding="utf-8", errors="replace") as fh:
    for line in fh:
        line = line.strip()
        if not line:
            continue
        n += 1
        try:
            rec = json.loads(line)
        except Exception:
            bad += 1
            continue
        t = str(rec.get("title"))
        titles[t] += 1
        m = re.match(r"notif_(\d+)_", str(rec.get("message_id") or ""))
        ts = int(m.group(1)) / 1000.0 if m else None
        if ts:
            dt = datetime.fromtimestamp(ts)
            hours[dt.strftime("%m-%d %H")] += 1
            is_test = (t == "test" or "hello" in str(rec.get("error", ""))
                       or rec.get("error") == "boom" or "测试" in t)
            if is_test:
                hours_test[dt.strftime("%m-%d %H")] += 1
                per_day[dt.strftime("%m-%d")] += 1
                first_test_ts = ts if first_test_ts is None else min(first_test_ts, ts)
                last_test_ts = ts if last_test_ts is None else max(last_test_ts, ts)
        if t == "test":
            sig["title==test"] += 1
        if "hello" in str(rec.get("title", "")) + str(rec.get("message", "")):
            sig["hello"] += 1
        if rec.get("error") == "boom":
            sig["boom"] += 1

print("总行 %d  解析失败 %d" % (n, bad))
print("特征命中:", dict(sig))
print("\n-- title Top 15（伪造面判读）--")
for k, v in titles.most_common(15):
    mark = "  <== 测试" if (k == "test" or "测试" in k) else ""
    print("%6d  %-42s%s" % (v, k[:42], mark))
print("\n-- 测试伪造记录按日 --")
for k, v in sorted(per_day.items()):
    print("  %s  %5d" % (k, v))
if first_test_ts:
    print("\n首条 %s   末条 %s" % (datetime.fromtimestamp(first_test_ts).strftime("%m-%d %H:%M:%S"),
                                datetime.fromtimestamp(last_test_ts).strftime("%m-%d %H:%M:%S")))
print("\n-- 今日按小时（总/测试）--")
for k in sorted(hours):
    if k.startswith("11-19"):
        print("  %s  总 %4d  测试 %4d" % (k, hours[k], hours_test.get(k, 0)))
print("\n-- 昨日按小时（总/测试）--")
for k in sorted(hours):
    if k.startswith("11-18"):
        print("  %s  总 %4d  测试 %4d" % (k, hours[k], hours_test.get(k, 0)))
