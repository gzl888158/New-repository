# -*- coding: utf-8 -*-
"""r83 收口取证 2：50110 每分钟走势（修正分桶）、trade_records 今日 820 行的归属、resume 请求面。"""
import glob
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime

REPO = sys.argv[1]
OUT = sys.argv[2]
L = []
def w(s): L.append(str(s))

# ---- 1) 50110 分分钟计数（键=YYYY-MM-DD HH:MM，别再截成前 5 个字符）----
files = sorted(glob.glob(os.path.join(REPO, "logs", "*2026-11-25*.log"))
               + glob.glob(os.path.join(REPO, "logs", "*20261125*.log")),
               key=os.path.getmtime)
per_min = Counter()
per_src = defaultdict(Counter)
last_lines = []
for lp in files:
    with open(lp, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if "50110" not in line:
                continue
            m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", line)
            if not m:
                m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})", line)
            if m:
                key = m.group(1).replace("T", " ")
                per_min[key] += 1
                per_src[key][os.path.basename(lp)] += 1
                last_lines.append((key, os.path.basename(lp), line[:120].rstrip()))
w("50110_total=%d distinct_min=%d" % (sum(per_min.values()), len(per_min)))
tail = sorted(per_min.items())[-20:]
w("50110_tail_20min:")
for k, v in tail:
    w("  %s %4d  %s" % (k, v, dict(per_src[k])))
# 最后一次之后有没有其它签名成功（code 0 的 account/positions 调用）
w("now=%s" % datetime.now().strftime("%H:%M:%S"))

# ---- 2) trade_records 今日 820 行到底是什么 ----
p = os.path.join(REPO, "data", "trading.db")
con = sqlite3.connect("file:%s?mode=ro" % p.replace("\\", "/"), uri=True, timeout=5)
cur = con.cursor()
cols = [r[1] for r in cur.execute("pragma table_info(trade_records)")]
w("trade_records cols=%s" % cols)
n = cur.execute("select count(*) from trade_records").fetchone()[0]
w("trade_records total=%d" % n)
mn, mx = cur.execute("select min(create_time),max(create_time) from trade_records").fetchone()
def f(t):
    try:
        return datetime.fromtimestamp(float(t)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(t)
w("create_time min=%s max=%s" % (f(mn), f(mx)))
w("distinct_instid=%s" % cur.execute(
    "select count(distinct instrument_id) from trade_records").fetchone()[0] if "instrument_id" in cols else "n/a")
q = "select * from trade_records order by create_time desc limit 5"
for r in cur.execute(q):
    w("  row=%s" % (dict(zip(cols, r)),))
q2 = "select * from trade_records order by create_time asc limit 2"
for r in cur.execute(q2):
    w("  asc=%s" % (dict(zip(cols, r)),))
# 唯一性：同一 ordId 是否重复 ⇒ 是同步快照还是逐笔成交
if "id" in cols:
    w("distinct id=%s" % cur.execute("select count(distinct id) from trade_records").fetchone()[0])
for cand in ("ord_id", "ordId", "order_id", "trade_id", "exec_id"):
    if cand in cols:
        w("distinct %s=%s" % (cand, cur.execute("select count(distinct %s) from trade_records" % cand).fetchone()[0]))
# 其它表今天有没有动
for t in ("position_history", "account_history", "risk_events", "equity_curve"):
    c2 = [r[1] for r in cur.execute("pragma table_info(%s)" % t)]
    tc = None
    for k in ("create_time", "timestamp", "ts", "time", "dt"):
        if k in c2:
            tc = k
            break
    if tc:
        lo, hi = cur.execute("select min(%s),max(%s) from %s" % (tc, tc, t)).fetchone()
        tot = cur.execute("select count(*) from %s" % t).fetchone()[0]
        w("%s total=%d min=%s max=%s" % (t, tot, f(lo), f(hi)))
con.close()

# ---- 3) resume 请求面：谁在请求恢复 ----
pat = re.compile(r"resume", re.I)
hits = Counter()
samples = {}
for lp in files + [os.path.join(REPO, "logs", "trading_2026-11-25.log")]:
    if not os.path.exists(lp):
        continue
    with open(lp, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not pat.search(line):
                continue
            m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", line)
            key = m.group(1) if m else "?"
            hits[key] += 1
            samples.setdefault(key, line[:160].rstrip())
w("resume_lines_by_min_tail:")
for k, v in sorted(hits.items())[-12:]:
    w("  %s %d | %s" % (k, v, samples[k]))

# ---- 4) risk_status 的 writer 字段与 resume 回执 ----
d = json.loads(open(os.path.join(REPO, "data", "risk_status.json"), encoding="utf-8").read())
w("writer=%s" % d.get("writer"))
w("resume_receipt_if_requested=%s" % d.get("resume_receipt_if_requested"))
w("is_paused=%s pause_owner=%s last_resume_time=%s" % (d.get("is_paused"), d.get("pause_owner"), d.get("last_resume_time")))
w("drawdown_basis=%s" % d.get("drawdown_basis"))
open(OUT, "w", encoding="utf-8").write("\n".join(L) + "\n")
print("\n".join(L))
