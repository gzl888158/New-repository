# -*- coding: utf-8 -*-
"""r83 取证 3：19:32 之后 50110 为何停止 —— 归因到具体事件，而不是读成「门在保护」。"""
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
T0 = "2026-11-25 19:25"
T1 = "2026-11-25 23:59"


def hm(line):
    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
    return m.group(1) if m else None


lines = []
with open(LOG, encoding="utf-8", errors="replace") as f:
    for line in f:
        t = hm(line)
        if t and T0 <= t[:len(T0)] <= T1:
            lines.append(line.rstrip("\n"))
w("window_lines_19:25_onwards=%d" % len(lines))

c = Counter()
for line in lines:
    for k, pat in (("50110", "50110"), ("401", "| 401 "), ("rotate_key", "切换密钥"),
                   ("OKX-50110-attrib", "OKX-50110"), ("Account updated", "Account updated"),
                   ("order_placed", "order_placed"), ("risk_gate_blocked", "risk_gate_blocked"),
                   ("capital_focus", "capital_focus"), ("code 0 sig ok", '"code":"0"'),
                   ("proxy", "代理"), ("single_instance", "single_instance"),
                   ("ERROR", "| ERROR"), ("CRITICAL", "| CRITICAL"),
                   ("breaker", "breaker"), ("grid", "Grid")
                   ):
        if pat in line:
            c[k] += 1
w("counts=%s" % dict(c))

# 最后一条 50110 与它前后 20 行
idx = [i for i, x in enumerate(lines) if "50110" in x]
w("last_50110_idx=%s of %d" % (idx[-1] if idx else None, len(lines)))
if idx:
    i = idx[-1]
    w("--- context around last 50110 ---")
    for x in lines[max(0, i - 3):i + 1]:
        w("  B %s" % x[:200])
    for x in lines[i + 1:i + 25]:
        w("  A %s" % x[:200])

# 19:32 之后还在打的成功签名调用（证明出口现在能用）
w("--- first 10 lines AFTER last 50110 containing 'Account updated' or 'code' ---")
k = 0
for x in lines[idx[-1] + 1:] if idx else []:
    if "Account updated" in x or '"code":"0"' in x or "balance" in x.lower():
        w("  %s" % x[:200])
        k += 1
        if k >= 6:
            break

# 是否有重启/新进程迹象
boot = [x for x in lines if ("启动" in x or "Git 提交" in x or "boot_fingerprint" in x.lower()
                             or "single_instance" in x)]
w("boot_like_lines=%d" % len(boot))
for x in boot[-6:]:
    w("  %s" % x[:200])
open(OUT, "w", encoding="utf-8").write("\n".join(L) + "\n")
print("\n".join(L))
