# -*- coding: utf-8 -*-
"""第50轮前置取证（只读）：03:14:36 KillSwitch 自武装的归因 + 22h 栈面计数。

判据纪律（本轮踩过的都写在这）：
  · 日志时间戳是 `T` 分隔，取 `l[:19].replace('T',' ')` 再比字符串；
  · `orders.create_time` 是 epoch **秒**，不是毫秒、也不是文本日期；
  · 计数窗口必须显式绑定 as-of 谓词，否则「N 次」不可证伪（#210/#227）。
"""
import io
import json
import os
import re
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

DAY = os.environ.get("PROBE_DAY", "2026-11-21")
LOG = os.path.join(ROOT, "data", "logs", f"system_{DAY}.log")

SIGS = [
    "no current event loop",
    "Recovery circuit open",
    "Recovery failed for",
    "Event loop blocked",
    "禁止进攻性资金调配",
    "告警无投递通道",
    "本次豁免发布摘除",
    "条件单心跳补挂",
    "已跳过",
    "NETWORK-DOWN",
    "CLOSE-QTY",
    "孤儿持仓止损",
    "Closing blacklisted position",
    "RiskGate BLOCKED signal",
    "kill_switch",
    "risk_direction",
    "drawdown",
]


def scan(path):
    counts = {s: 0 for s in SIGS}
    hits = {s: [] for s in SIGS}
    total = 0
    if not os.path.exists(path):
        return counts, hits, 0, []
    window = []
    with io.open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            total += 1
            ts = line[:19].replace("T", " ")
            for s in SIGS:
                if s in line:
                    counts[s] += 1
                    if len(hits[s]) < 3:
                        hits[s].append(line.rstrip()[:200])
            if "03:1" in ts and ("direction" in line or "kill" in line.lower()
                                 or "emergency" in line.lower() or "RiskGate" in line
                                 or "告警" in line or "mitigation" in line.lower()):
                window.append(line.rstrip()[:260])
    return counts, hits, total, window


def main():
    print("=== log", LOG)
    counts, hits, total, window = scan(LOG)
    print("lines", total, "as-of", DAY, "00:00:00 ->", time.strftime("%H:%M:%S"))
    for s in SIGS:
        if counts[s]:
            print("  %-28s %5d  e.g. %s" % (s, counts[s], hits[s][0][:150] if hits[s] else ""))
    print("=== 03:1x 窗口（KillSwitch 自武装前后）行数", len(window))
    for w in window[:40]:
        print("  ", w)

    print("=== orders.db 自 2026-11-20 21:54:42 起")
    boot_epoch = time.mktime(time.strptime("2026-11-20 21:54:42", "%Y-%m-%d %H:%M:%S"))
    db = os.path.join(ROOT, "data", "orders.db")
    con = sqlite3.connect("file:" + db.replace("\\", "/") + "?mode=ro", uri=True)
    cur = con.cursor()
    cur.execute("SELECT count(*), min(create_time), max(create_time) FROM orders WHERE create_time>=?",
                (boot_epoch,))
    n, lo, hi = cur.fetchone()
    print("  rows_since_boot", n, "first",
          time.strftime("%m-%d %H:%M:%S", time.localtime(lo)) if lo else None,
          "last", time.strftime("%m-%d %H:%M:%S", time.localtime(hi)) if hi else None)
    for q, lbl in (("SELECT status,count(*) FROM orders WHERE create_time>=? GROUP BY status", "status"),
                   ("SELECT cl_ord_id,count(*) FROM orders WHERE create_time>=? AND cl_ord_id LIKE 'okxqt%' GROUP BY 1", "okxqt_prefix_rows")):
        try:
            cur.execute(q, (boot_epoch,))
            print("  ", lbl, cur.fetchall()[:12])
        except Exception as e:
            print("  ", lbl, "ERR", type(e).__name__, str(e)[:80])
    try:
        cur.execute("SELECT reject_reason,count(*) FROM orders WHERE create_time>=? "
                    "AND reject_reason IS NOT NULL AND reject_reason<>'' GROUP BY 1 ORDER BY 2 DESC",
                    (boot_epoch,))
        print("   reject_reason", cur.fetchall()[:10])
    except Exception as e:
        print("   reject_reason ERR", type(e).__name__, str(e)[:80])
    con.close()

    print("=== risk_events.jsonl 自举（处置计数，#180 口径只认 executed*/failed*）")
    p = os.path.join(ROOT, "data", "risk_events.jsonl")
    if os.path.exists(p):
        since = 0
        kinds = {}
        with io.open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                ts = str(d.get("timestamp") or d.get("ts") or "")[:19].replace("T", " ")
                if ts and ts >= "2026-11-20 21:54:42":
                    since += 1
                    k = str(d.get("event_type") or d.get("type") or d.get("title") or "?")
                    kinds[k] = kinds.get(k, 0) + 1
        print("  rows_since_boot", since, "top", sorted(kinds.items(), key=lambda kv: -kv[1])[:8])

    print("=== position_state / 交易所持仓")
    ps = os.path.join(ROOT, "data", "position_state.json")
    if os.path.exists(ps):
        d = json.loads(io.open(ps, encoding="utf-8").read())
        items = d if isinstance(d, list) else list(d.values())
        print("  position_state entries", len(items))
    try:
        from okx_client import OKXClient  # noqa
    except Exception as e:
        print("  (skip exchange read:", type(e).__name__, str(e)[:60], ")")


if __name__ == "__main__":
    main()
