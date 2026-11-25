# -*- coding: utf-8 -*-
"""r83 收口取证（只读）：装载态、门状态、50110 走势、今日下单面、告警投递面。

放在仓库外的临时目录 ⇒ 必须显式传入仓库根（探针自指 __file__ 会把 data/ 读成缺失）。
"""
import glob
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime

REPO = sys.argv[1]
OUT = sys.argv[2]
L = []


def w(s):
    L.append(str(s))


def ts(t):
    try:
        return datetime.fromtimestamp(float(t)).strftime("%H:%M:%S")
    except Exception:
        return str(t)


w("probe_at=%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
w("repo=%s" % REPO)

# ---- 1) 门与暂停的真实状态（磁盘面）----
for name in ("risk_status.json", "kill_switch_state.json", "risk_control.json",
             "pause_state.json"):
    p = os.path.join(REPO, "data", name)
    if not os.path.exists(p):
        w("%s: ABSENT" % name)
        continue
    st = os.stat(p)
    w("%s: mtime=%s size=%d" % (name, ts(st.st_mtime), st.st_size))
    try:
        d = json.loads(open(p, encoding="utf-8").read())
    except Exception as e:
        w("  parse_err=%s" % e)
        continue
    if isinstance(d, dict):
        for k in sorted(d):
            v = d[k]
            if isinstance(v, list):
                w("  %s = list(len=%d)" % (k, len(v)))
            elif isinstance(v, dict):
                w("  %s = dict(keys=%s)" % (k, sorted(v)[:12]))
            else:
                w("  %s = %r" % (k, v))

ks = os.path.join(REPO, "data", "kill_switch_state.json")
if os.path.exists(ks):
    try:
        hj = json.loads(open(ks, encoding="utf-8").read())
        hist = hj.get("history") or []
        w("kill_switch.history_len=%d" % len(hist))
        for h in hist[-8:]:
            w("  keys=%s  %s" % (sorted(h), {k: h[k] for k in ("action", "by", "at", "reason",
                                                              "enabled_by", "timestamp") if k in h}))
    except Exception as e:
        w("kill_switch hist err %s" % e)

# ---- 2) 启动指纹（装载证明 #368）----
for p in sorted(glob.glob(os.path.join(REPO, "data", "boot_fingerprint*.json"))):
    w("boot_fingerprint %s mtime=%s" % (os.path.basename(p), ts(os.stat(p).st_mtime)))
    try:
        d = json.loads(open(p, encoding="utf-8").read())
        for k in sorted(d):
            w("  %s = %r" % (k, d[k]))
    except Exception as e:
        w("  parse_err=%s" % e)

# ---- 3) 50110 走势：分窗口计数（累计存量不是窗口速率）----
logs = sorted(glob.glob(os.path.join(REPO, "logs", "*.log")), key=os.path.getmtime)[-6:]
w("logs_scanned=%s" % [os.path.basename(x) for x in logs])
pat = re.compile(r"50110")
buckets = {}
first = last = None
ipct = {}
for lp in logs:
    with open(lp, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not pat.search(line):
                continue
            m = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}):(\d{2})", line)
            if not m:
                continue
            hm = "%s %s:%s" % (m.group(1), m.group(2), m.group(3))
            buckets.setdefault(hm[:5], 0)
            buckets[hm[:5]] += 1
            first = first or line[:25]
            last = line[:25]
            ip = re.search(r"Your IP ([0-9a-fA-F:.]+)", line)
            if ip:
                ipct[ip.group(1)] = ipct.get(ip.group(1), 0) + 1
w("50110_first=%s last=%s" % (first, last))
w("50110_total_in_scanned=%d" % sum(buckets.values()))
w("50110_per_minute_tail=%s" % sorted(buckets.items())[-12:])
w("50110_exits=%s" % sorted(ipct.items(), key=lambda x: -x[1])[:8])

# ---- 4) 今日下单面（create_time 是 epoch，不能用 like 日期）----
for db in ("data/trading.db", "data/orders.db"):
    p = os.path.join(REPO, db)
    if not os.path.exists(p):
        w("%s: ABSENT" % db)
        continue
    uri = "file:%s?mode=ro" % p.replace("\\", "/")
    try:
        con = sqlite3.connect(uri, uri=True, timeout=3)
        cur = con.cursor()
        tabs = [r[0] for r in cur.execute(
            "select name from sqlite_master where type='table'")]
        w("%s tables=%s" % (db, tabs[:12]))
        day0 = time.mktime(time.strptime(datetime.now().strftime("%Y-%m-%d"), "%Y-%m-%d"))
        for t in ("orders", "trade_records", "positions"):
            if t not in tabs:
                continue
            cols = [r[1] for r in cur.execute("pragma table_info(%s)" % t)]
            tcol = None
            for cand in ("create_time", "timestamp", "ts", "ctTime", "updated_at"):
                if cand in cols:
                    tcol = cand
                    break
            if tcol is None:
                w("  %s.%s: no time col (%s)" % (db, t, cols[:10]))
                continue
            q = "select count(*) from %s where %s >= ?" % (t, tcol)
            try:
                n = cur.execute(q, (day0,)).fetchone()[0]
            except Exception:
                q = "select count(*) from %s where cast(%s as text) like ?" % (t, tcol)
                n = cur.execute(q, (datetime.now().strftime("%Y-%m-%d") + "%",)).fetchone()[0]
            tot = cur.execute("select count(*) from %s" % t).fetchone()[0]
            w("  %s.%s today=%s total=%s (col=%s)" % (db, t, n, tot, tcol))
            if t == "orders" and "status" in cols:
                for r in cur.execute("select status,count(*) from %s where %s>=? "
                                     "group by status" % (t, tcol), (day0,)):
                    w("    status=%s n=%s" % r)
        con.close()
    except Exception as e:
        w("%s: err=%s" % (db, e))

# ---- 5) 告警投递面（#340）----
try:
    sys.path.insert(0, REPO)
    from scripts.alert_ledger import summarise  # 若签名不同则走 except
except Exception as e:
    summarise = None
    w("alert_ledger import err=%s" % e)

alp = os.path.join(REPO, "data", "alert_delivery_ledger.jsonl")
if os.path.exists(alp):
    kinds = {}
    delivered = 0
    n = 0
    with open(alp, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            n += 1
            try:
                d = json.loads(line)
            except Exception:
                continue
            sev = str(d.get("severity") or d.get("level") or "?")
            st = str(d.get("channel") or d.get("receipt") or d.get("status") or "?")
            kinds.setdefault((sev, st), 0)
            kinds[(sev, st)] += 1
            if st not in ("no_channel_configured", "logged_only"):
                delivered += 1
    w("alert_ledger lines=%d delivered!=logged/no_channel=%d" % (n, delivered))
    for k, v in sorted(kinds.items(), key=lambda x: -x[1])[:14]:
        w("  %s -> %d" % (k, v))

open(OUT, "w", encoding="utf-8").write("\n".join(L) + "\n")
print("\n".join(L))
