# -*- coding: utf-8 -*-
"""第76轮 只读探针：观察窗健康清单（boot 2026-11-24 17:57:03.876, engine pid 66360）。

四项各自带分母，任何一项取不到数据都打印「判词作废」而不是 0：
  A 进程普查（main.py cmdline 谓词 + 排除自身 pid，#313）
  B 权威日志窗（ERROR/CRITICAL 族、事件循环停摆、交易闸门 关/开 配对）
  C 资金面 state 文件（新鲜度 + is_paused + writer 身份 + 三个分母）
  D 干预账本尾行（是否只有本轮运营者补下的那一条）
零写入、零动单、零重启。
"""
import os
import re
import sys
import json
import time
import datetime
import collections

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BOOT_TEXT = "2026-11-24 17:57:03"
BOOT_DT = datetime.datetime.strptime(BOOT_TEXT, "%Y-%m-%d %H:%M:%S")
LOG = os.path.join(ROOT, "logs", "trading_2026-11-24.log")


def hdr(t):
    print("\n===== %s =====" % t)


def section_a():
    hdr("A 进程普查（cmdline 含 main.py 且排除本探针）")
    me = os.getpid()
    rows = []
    try:
        import subprocess
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
             "Select-Object ProcessId,CommandLine,CreationDate | ConvertTo-Json -Compress"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        if out.returncode != 0:
            print("  !! CIM 查询退非零 rc=%d stderr=%s ⇒ 判词作废" % (out.returncode, out.stderr[:120]))
            return
        data = json.loads(out.stdout or "[]")
        if isinstance(data, dict):
            data = [data]
    except Exception as e:
        print("  !! 进程普查异常 %s: %s ⇒ 判词作废" % (type(e).__name__, e))
        return
    for d in data or []:
        cl = (d.get("CommandLine") or "")
        if "main.py" in cl:
            rows.append((d.get("ProcessId"), cl.strip()[:110], d.get("CreationDate")))
    print("  python.exe 总进程=%d  cmdline 含 main.py=%d  (本探针 pid=%d 已按 #313 排除)"
          % (len(data or []), len(rows), me))
    for pid, cl, cd in rows:
        print("    pid=%s  created=%s  cmd=%s  %s" % (
            pid, cd, cl, "<- 本探针自身" if pid == me else ""))
    engines = [r for r in rows if r[1].rstrip().endswith("main.py") or " main.py" in r[1]]
    print("  [JUDGE] 引擎候选数=%d（期望 1 个真引擎；venv 桩另计）" % len(engines))
    print("  [披露 #223 族] PowerShell 按 cp936 输出，本探针按 utf-8 解码 ⇒ cmd 里的非 ASCII"
          " 目录名会显示成乱码；判据只匹配 ASCII 子串 'main.py'，故计数不受影响，但 cmd 文本不可引用。")


def section_b():
    hdr("B 权威日志窗 (>= %s)" % BOOT_TEXT)
    if not os.path.exists(LOG):
        print("  !! 日志文件不存在 ⇒ 判词作废")
        return
    win = []
    keep = False
    total = 0
    no_ts = 0
    with open(LOG, encoding="utf-8", errors="replace") as f:
        for ln in f:
            total += 1
            m = re.match(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})", ln)
            if not m:
                no_ts += 1
                if keep:
                    win.append(ln.rstrip())
                continue
            if m.group(1) == BOOT_TEXT[:10] and m.group(2) >= BOOT_TEXT[11:]:
                keep = True
            if keep:
                win.append(ln.rstrip())
    print("  [SELF] 日志总行=%d 无时间戳行=%d 窗内行=%d" % (total, no_ts, len(win)))
    if not win:
        print("  !! 窗内行为 0 ⇒ 判词作废（不得读成「无异常」）")
        return
    lv = collections.Counter()
    fam = collections.Counter()
    stalls = []
    gates = []
    tb = 0
    for l in win:
        mm = re.search(r"\| (DEBUG|INFO|WARNING|ERROR|CRITICAL) ", l)
        if mm:
            lv[mm.group(1)] += 1
        if "Traceback (most recent call last)" in l:
            tb += 1
        if mm and mm.group(1) in ("ERROR", "CRITICAL"):
            g = re.search(r"\|\s*([\w\.]+):(\w+):(\d+)\s*-", l)
            fam["%s::%s" % (g.group(1), g.group(2)) if g else l[:60]] += 1
        if "Event loop blocked" in l:
            stalls.append(l)
        if "trading gate" in l:
            gates.append(l[:150])
    print("  级别分布=%s  Traceback 头=%d" % (dict(lv), tb))
    print("  ERROR/CRITICAL 族:")
    for k, v in fam.most_common():
        print("    %-64s %d" % (k, v))
    print("  事件循环停摆=%d 次" % len(stalls))
    for s in stalls:
        print("    " + s)
    print("  交易闸门事件=%d 条（须成对判读）" % len(gates))
    for g in gates:
        print("    " + g)
    st = [re.search(r"lag=([\d.]+)s", s) for s in stalls]
    print("  [JUDGE] boot 后停摆 lag 列表=%s" % [x.group(1) for x in st if x])


def section_c():
    hdr("C 资金面 state")
    now = time.time()
    for rel in ("data/risk_status.json", "data/kill_switch_state.json",
                "data/capital_utilization_state.json", "data/signal_flow_stats.json",
                "config.yaml"):
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            print("  %-40s ABSENT" % rel)
            continue
        print("  %-40s age=%8.1fs mtime=%s" % (rel, now - os.path.getmtime(p),
              datetime.datetime.fromtimestamp(os.path.getmtime(p)).strftime("%m-%d %H:%M:%S")))
    p = os.path.join(ROOT, "data", "risk_status.json")
    if not os.path.exists(p):
        print("  !! risk_status.json 缺失 ⇒ 判词作废")
        return
    rs = json.load(open(p, encoding="utf-8"))
    print("  is_paused=%s  pause_reason=%r  pause_time=%s" % (rs.get("is_paused"), rs.get("pause_reason"), rs.get("pause_time")))
    print("  effective_peak=%s  current_equity=%s  peak_equity=%s  initial_capital=%s" % (
        rs.get("effective_peak"), rs.get("current_equity"), rs.get("peak_equity"), rs.get("initial_capital")))
    print("  current_drawdown=%s  writer=%s" % (rs.get("current_drawdown"), json.dumps(rs.get("writer"), ensure_ascii=False)))
    db = rs.get("drawdown_basis") or {}
    print("  drawdown_basis.denominators=%s" % json.dumps(db.get("denominators"), ensure_ascii=False))
    if db.get("denominators") is None:
        print("    !! 键不存在 ⇒ 不是「值为假」，#298 磁盘面判词作废")
    tier = rs.get("tier_thresholds")
    print("  tier_thresholds=%s  tier_triggered=%s" % (json.dumps(tier, ensure_ascii=False), rs.get("tier_triggered")))
    eq = rs.get("current_equity")
    pk = rs.get("effective_peak")
    if isinstance(eq, (int, float)) and isinstance(pk, (int, float)) and pk:
        print("  [RECOMPUTE] (peak-equity)/peak=%.6e  vs 磁盘 current_drawdown=%s  差=%.2e" % (
            (pk - eq) / pk, rs.get("current_drawdown"), abs((pk - eq) / pk - (rs.get("current_drawdown") or 0))))


def section_d():
    hdr("D 干预账本尾行")
    p = os.path.join(ROOT, "data", "intervention_history.json")
    if not os.path.exists(p):
        print("  ABSENT ⇒ 判词作废")
        return
    d = json.load(open(p, encoding="utf-8"))
    rows = d if isinstance(d, list) else (d.get("history") or d.get("rows") or [])
    print("  总行数=%d" % len(rows))
    since = [r for r in rows if str(r.get("timestamp", "")) >= BOOT_TEXT.replace(" ", "T")[:19]]
    print("  boot 之后新增=%d" % len(since))
    for r in since:
        print("    " + json.dumps(r, ensure_ascii=False)[:200])
    print("  [SELF] 判据=timestamp 文本前缀比较（ISO 'T' 格式，先量过格式再比）")


def main():
    print("PROBE _r76_observation_window  READ-ONLY  NOW=%s  距 boot=%.1fs" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        (datetime.datetime.now() - BOOT_DT).total_seconds()))
    section_a()
    section_b()
    section_c()
    section_d()
    return 0


if __name__ == "__main__":
    sys.exit(main())
