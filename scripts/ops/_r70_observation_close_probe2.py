# -*- coding: utf-8 -*-
"""第 70 轮·观察窗收口 pass2：修正 pass1 的三处判据缺陷并补齐 #283。

修正项（登记为 #289 家族，探针自身的坑）：
  B 组 psutil create_time 是「秒」不是「毫秒」⇒ pass1 把存活进程全打成 1970-01-22「陈旧」，属假信号；
  E 组只采 20×3s=60s，短于引擎 300s 全量覆盖周期 ⇒ 0/20 ENGINE 不能判「暴露闭合」，本轮改采 ≥330s；
  D 组对 11-23 stderr 的命中数（64,873）与 #283 原登记（38,723）不同源 ⇒ 本轮把三种谓词并排列出，
     先定「哪个谓词才是冲突告警」，再谈 41% 缺口是否成立。
"""
import json
import os
import re
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
LOGS = os.path.join(ROOT, "logs")
BOOT_AT = os.environ.get("R70_BOOT_AT", "2026-11-24 08:10:55")
BOOT_DT = datetime.strptime(BOOT_AT, "%Y-%m-%d %H:%M:%S")
DAY_PREV = "2026-11-23"
DAY = "2026-11-24"


def ts_to_dt(s):
    s = (s or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:26], fmt)
        except ValueError:
            continue
    return None


print("START %s | BOOT_AT=%s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), BOOT_AT))

print("\n======== B' 栈存活（时间单位修正）========")
try:
    import psutil
    me = os.getpid()
    for p in psutil.process_iter(["pid", "name", "create_time", "cmdline", "ppid"]):
        try:
            cl = " ".join(p.info.get("cmdline") or [])
        except Exception:
            continue
        if "python" not in (p.info.get("name") or "").lower():
            continue
        if not re.search(r"main\.py|dashboard_api|watchdog\.py|start\.py", cl):
            continue
        if p.info["pid"] == me:
            continue
        ct = p.info["create_time"]
        st = "boot 前" if datetime.fromtimestamp(ct) < BOOT_DT else "boot 后"
        role = ("ENGINE" if "main.py" in cl else
                "DASH" if "dashboard_api" in cl else
                "WATCHDOG" if "watchdog.py" in cl else "OTHER")
        print("  pid=%-6s ppid=%-6s %-9s create=%s (%s) | %s" % (
            p.info["pid"], p.info["ppid"], role,
            datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M:%S"), st,
            os.path.basename(cl.split()[0])))
except Exception as exc:
    print("  FAIL-LOUD B' %r" % (exc,))

print("\n======== D' 11-23 冲突告警谓词对照（#283 归因先决）========")
variants = {
    "V1 任意 RegimeArbiter": re.compile(r"RegimeArbiter"),
    "V2 [RegimeArbiter] conflict": re.compile(r"\[RegimeArbiter\] conflict"),
    "V3 WARNING 级且 V2 命中": re.compile(r"\|\s*WARNING\s*\|.*\[RegimeArbiter\] conflict"),
    "V4 行首紧凑日期+V2": re.compile(r"^2026-11-23 \d\d:\d\d:\d\d.*\[RegimeArbiter\] conflict"),
}
sd = os.path.join(LOGS, "main_stderr_" + DAY_PREV.replace("-", "") + ".log")
if os.path.exists(sd):
    counts = dict((k, 0) for k in variants)
    total_lines = 0
    with open(sd, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            total_lines += 1
            for k, rx in variants.items():
                if rx.search(ln):
                    counts[k] += 1
    print("  %s 总行数=%d size=%.1f MB" % (os.path.basename(sd), total_lines, os.path.getsize(sd) / 1048576.0))
    for k in sorted(variants):
        print("  %-28s = %d" % (k, counts[k]))
    # 11-23 jsonl 行数（现居 .1）
    ad = os.path.dirname(os.path.join(DATA, "regime_arbiter", "conflicts.jsonl"))
    j23 = j24 = 0
    for f in sorted(os.listdir(ad)):
        if not f.startswith("conflicts.jsonl."):
            continue
        n = n24 = 0
        if not f.startswith("conflicts.jsonl"):
            continue
        with open(os.path.join(ad, f), encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if '"ts": "' + DAY_PREV in ln:
                    n += 1
                elif '"ts": "' + DAY in ln:
                    n24 += 1
        j23 += n
        j24 += n24
        print("  %s: 11-23 行=%d 11-24 行=%d" % (f, n, n24))
    # 主文件（未轮转部分）也并入
    mf = os.path.join(ad, "conflicts.jsonl")
    if os.path.exists(mf):
        n = n24 = 0
        with open(mf, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if '"ts": "' + DAY_PREV in ln:
                    n += 1
                elif '"ts": "' + DAY in ln:
                    n24 += 1
        j23 += n
        j24 += n24
        print("  conflicts.jsonl(主): 11-23 行=%d 11-24 行=%d" % (n, n24))
    print("  11-23 jsonl 合计=%d | 11-24 jsonl 合计=%d" % (j23, j24))
    mf = os.path.join(ad, "conflicts.jsonl")
    nm = sum(1 for ln in open(mf, encoding="utf-8", errors="replace") if DAY_PREV in ln[:40])
    j23 += nm
    print("  主文件 conflicts.jsonl 内 11-23 行=%d（轮转后应≈0）" % nm)
    print("  ⇒ #283 比值（jsonl 11-23 vs stderr V2 11-23）= %s / %s = %s" % (
        j23, counts["V2 [RegimeArbiter] conflict"],
        "%.3f" % (j23 / counts["V2 [RegimeArbiter] conflict"]) if counts["V2 [RegimeArbiter] conflict"] else "NA"))
    print("  ⇒ 与 V3(WARNING) 比 = %s" % ("%.3f" % (j23 / counts["V3 WARNING 级且 V2 命中"])
                                    if counts["V3 WARNING 级且 V2 命中"] else "NA"))
else:
    print("  FAIL-LOUD: %s 不存在（#238 轮转可能已吞，读数不可得）" % sd)
zips = [x for x in os.listdir(LOGS) if "stderr" in x and x.endswith(".zip")]
print("  stderr 归档件=%s（若主文件被轮转须并扫 zip 才是全量）" % zips)

print("\n======== E' 双写主暴露（≥330s，覆盖引擎 300s 周期）========")
rb = os.path.join(DATA, "risk_budget_state.json")
seq = []
owner = {}
lock = {}
mtimes = []
t0 = datetime.now()
while (datetime.now() - t0).total_seconds() < 336:
    try:
        st = os.stat(rb)
        d = json.load(open(rb, encoding="utf-8"))
        o = "ENGINE" if "snapshots" in d else ("ADAPTIVE" if "streak_lock_active" in d else "UNKNOWN")
        seq.append((datetime.now().strftime("%H:%M:%S"), o, d.get("streak_lock_active", "<ABSENT>"),
                    round(st.st_mtime)))
        owner[o] = owner.get(o, 0) + 1
        lock[o + ":" + str(d.get("streak_lock_active", "<ABSENT>"))] = lock.get(
            o + ":" + str(d.get("streak_lock_active", "<ABSENT>")), 0) + 1
        mtimes.append(round(st.st_mtime))
    except Exception as exc:
        seq.append((datetime.now().strftime("%H:%M:%S"), "READ_ERR", repr(exc), 0))
    import time as _t
    _t.sleep(3)
print("E'0 采样=%d 时长=%.0fs owner=%s" % (len(seq), (datetime.now() - t0).total_seconds(), owner))
print("E'1 lock 组合分布=%s" % lock)
print("E'2 mtime 变更次数=%d（写事件计数）" % len(set(mtimes)))
eng = [s for s in seq if s[1] == "ENGINE"]
print("E'3 ENGINE 快照命中=%d 次，时刻=%s" % (len(eng), [e[0] for e in eng][:12]))
print("E'4 判据：pre-r70 300s 窗 9/57（≈15%%），本轮 336s 窗 %d/%d（≈%.1f%%）⇒ %s" % (
    len(eng), len(seq), 100.0 * len(eng) / max(1, len(seq)),
    "暴露仍在" if eng else "本窗未命中（仍不等于闭合）"))
tr = json.load(open(os.path.join(DATA, "risk_status.json"), encoding="utf-8"))
print("E'5 risk_status 现值 current_drawdown=%s is_paused=%s tiers=%s" % (
    tr.get("current_drawdown"), tr.get("is_paused"), tr.get("tier_triggered")))
print("END %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
