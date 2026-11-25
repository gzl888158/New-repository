# -*- coding: utf-8 -*-
"""r83 取证：白名单拒绝（401 / Your IP）是否在 19:33–19:58 之后继续。只读，单文件分母。"""
import collections
import datetime
import os
import re

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOG = os.path.join(REPO, "logs", "trading_2026-11-25.log")
OUT = os.path.join(REPO, "docs", "ops", "_r83_401_yourip_perminute_2030.txt")
lines = []
lines.append(
    "# 原件 docs/ops/_r83_401_yourip_perminute_2015.txt 的生产脚本当时在临时目录、未入库；"
    "本文件是入库后的同一判据复跑（谓词按记忆重建：同一单文件、同样的两个子串），"
    "两次读数并存，2015 那份不删。"
)


def w(s):
    lines.append(s)


w("probe_at=%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
w("log=%s  (单一文件；error/main_stderr 是同一事件的镜像，不与本文件相加)" % os.path.relpath(LOG, REPO))
minute_401 = collections.Counter()
minute_ip = collections.Counter()
n_401 = n_ip = 0
last_ip = None
gap_401 = 0
with open(LOG, encoding="utf-8", errors="replace") as fh:
    for l in fh:
        if not l.startswith("2026-11-25"):
            continue
        m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", l)
        if not m:
            continue
        minute = m.group(1)
        is_401 = "401" in l
        is_ip = "Your IP" in l
        if is_401:
            n_401 += 1
            minute_401[minute] += 1
        if is_ip:
            n_ip += 1
            minute_ip[minute] += 1
            last_ip = l.strip()[:230]
        if "2026-11-25 19:33" <= minute <= "2026-11-25 19:58" and is_401:
            gap_401 += 1
w("401_lines_today=%d  YourIP_lines_today=%d" % (n_401, n_ip))
w("gap_check_1933_to_1958_YourIP=%d"
  % sum(v for k, v in minute_ip.items() if "2026-11-25 19:33" <= k <= "2026-11-25 19:58"))
w("gap_check_1933_to_1958_401=%d  (该窗内仍有 401 行而无 Your IP 文案＝拒绝换了渲染口径)" % gap_401)
w("per_minute_YourIP_since_1925=%s"
  % sorted((k, v) for k, v in minute_ip.items() if k >= "2026-11-25 19:25"))
w("per_minute_401_last_20=%s" % sorted(minute_401.items())[-20:])
w("last_YourIP_line=%s" % last_ip)
with open(OUT, "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
print("\n".join(lines[:5]))
print("WROTE", OUT)
