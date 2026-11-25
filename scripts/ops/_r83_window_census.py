# -*- coding: utf-8 -*-
"""r83 取证 4：50110 停歇窗口的拦截归因 + 今日告警投递面 + 控制审计尾条。"""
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
NOW = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
w("probe_at=%s" % NOW)

LOG = os.path.join(REPO, "logs", "trading_2026-11-25.log")
T0 = "2026-11-25 19:32:35"


def ts_of(line):
    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
    return m.group(1) if m else None


reason = Counter()
gate = Counter()
l0_actions = Counter()
crit = []
blocked_signals = []
n_win = 0
with open(LOG, encoding="utf-8", errors="replace") as f:
    for line in f:
        t = ts_of(line)
        if not t or t < T0:
            continue
        n_win += 1
        if "risk_gate_blocked" in line or "RiskGate BLOCKED" in line or "[FUNNEL] reject" in line:
            m = re.search(r"gate=(\w+)", line)
            m2 = re.search(r"reason=(\w+)", line)
            m3 = re.search(r"layer=([^\s|]+)", line)
            if m2:
                reason[m2.group(1)] += 1
            if m:
                gate[m.group(1)] += 1
            if m3:
                gate["layer:" + m3.group(1)] += 1
            if "L0_kill_switch" in line:
                l0_actions["L0"] += 1
                mm = re.search(r"strategy=(\S+)\s+(\S+)\s+(\S+)", line)
                if len(blocked_signals) < 30:
                    blocked_signals.append(line[:190].rstrip())
        if "开仓信号" in line and len(blocked_signals) < 200:
            pass
        if "| CRITICAL" in line or "| ERROR" in line and "CRITICAL" in line:
            crit.append(line[:180].rstrip())
w("window_lines_since_1932_35=%d" % n_win)
w("reject_reasons=%s" % reason.most_common(14))
w("gates=%s" % gate.most_common(14))
w("L0_block_lines=%d" % l0_actions["L0"])
w("CRITICAL_lines_in_window=%d" % len(crit))
for x in crit[-12:]:
    w("  C %s" % x)
w("--- sample L0 blocks (first/last) ---")
for x in blocked_signals[:3] + blocked_signals[-3:]:
    w("  %s" % x)

# 真实开仓信号在窗口内产生多少条（进攻压力）
sig = 0
sig_first = sig_last = None
with open(LOG, encoding="utf-8", errors="replace") as f:
    for line in f:
        t = ts_of(line)
        if not t or t < T0:
            continue
        if "开仓信号" in line:
            sig += 1
            sig_first = sig_first or line[:19].rstrip()
            sig_last = line[:19].rstrip()
w("entry_signals_since_1932=%d first=%s last=%s" % (sig, sig_first, sig_last))

# ---- 今日告警投递面 ----
alp = os.path.join(REPO, "data", "alert_delivery.jsonl")
if os.path.exists(alp):
    day = datetime.now().strftime("%Y-%m-%d")
    kinds = Counter()
    sev_kinds = Counter()
    tot = today = 0
    with open(alp, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            tot += 1
            try:
                d = json.loads(line)
            except Exception:
                kinds["<unparsable>"] += 1
                continue
            at = str(d.get("at") or d.get("ts") or d.get("timestamp") or "")
            if at.startswith(day):
                today += 1
                ch = str(d.get("channel") or d.get("receipt") or d.get("status") or "?")
                sv = str(d.get("severity") or d.get("level") or "?")
                kinds[(sv, ch)] += 1
                sev_kinds[sv] += 1
    w("alert_delivery total=%d today=%d" % (tot, today))
    w("  today_by_severity=%s" % dict(sev_kinds))
    for k, v in kinds.most_common(12):
        w("  %s -> %d" % (k, v))
    with open(alp, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    w("  last_row=%s" % lines[-1][:240].rstrip() if lines else "  empty")

# ---- 控制审计尾条（归因面）----
cap = os.path.join(REPO, "data", "control_audit.jsonl")
if os.path.exists(cap):
    rows = [r.strip() for r in open(cap, encoding="utf-8", errors="replace") if r.strip()]
    w("control_audit rows=%d mtime=%s" % (len(rows),
      datetime.fromtimestamp(os.stat(cap).st_mtime).strftime("%H:%M:%S")))
    for r in rows[-6:]:
        try:
            d = json.loads(r)
            w("  keys=%s" % sorted(d))
            w("   %s" % {k: d[k] for k in d if k in ("ts", "command", "action", "by", "actor_ip",
                                                    "actor_ua", "actor_token_fp", "actor_receipt",
                                                    "receipt", "request_id", "result")})
        except Exception as e:
            w("  err=%s raw=%s" % (e, r[:160]))
open(OUT, "w", encoding="utf-8").write("\n".join(L) + "\n")
print("\n".join(L))
