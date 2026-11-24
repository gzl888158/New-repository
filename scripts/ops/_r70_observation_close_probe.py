# -*- coding: utf-8 -*-
"""第 70 轮·激活批 观察窗收口探针（只读，零资金动作）。

判据全部按 boot 切窗（R70_BOOT_AT），锚点命中谓词而非文本（#245/#266/#279/#289）。
每个谓词自带「候选/窗外」自证，读不到就 fail-loud 报 EMPTY，绝不打印成绿色。
"""
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
LOGS = os.path.join(ROOT, "logs")
BOOT_AT = os.environ.get("R70_BOOT_AT", "2026-11-24 08:10:55")
BOOT_DT = datetime.strptime(BOOT_AT, "%Y-%m-%d %H:%M:%S")


def ts_to_dt(s):
    s = (s or "").strip()
    if not s:
        return None
    s = s.replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:26], fmt)
        except ValueError:
            continue
    return None


def hd(ms):
    dt = datetime.fromtimestamp(ms / 1000.0)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def line(f, prefix, extra=""):
    print("[" + prefix + "] " + extra)


def section(t):
    print("\n" + "=" * 8 + " " + t + " " + "=" * 8)


section("A 时钟/心跳")
now_dt = datetime.now()
print("NOW %s | BOOT_AT=%s | window_s=%.0f (%.1f min)" % (
    now_dt.strftime("%Y-%m-%d %H:%M:%S"), BOOT_AT, (now_dt - BOOT_DT).total_seconds(),
    (now_dt - BOOT_DT).total_seconds() / 60.0))
hb_path = os.path.join(DATA, "heartbeat.json")
hb = json.load(open(hb_path, encoding="utf-8"))
hb_dt = ts_to_dt(hb.get("last_update"))
print("heartbeat pid=%s age_s=%.1f uptime_s=%.1f threads=%s status=%s start=%s" % (
    hb.get("pid"), (now_dt - hb_dt).total_seconds() if hb_dt else -1,
    hb.get("uptime_seconds"), hb.get("thread_count"), hb.get("status"), hb.get("start_time")))
if hb.get("pid") != 65972:
    print("  ALERT: heartbeat pid != boot pid 65972 ⇒ 期间又重启过")

section("B 栈存活（psutil，排除本探针自身）")
try:
    import psutil
    self_pid = os.getpid()
    rows = []
    for p in psutil.process_iter(["pid", "name", "create_time", "cmdline"]):
        try:
            cl = " ".join(p.info.get("cmdline") or [])
        except Exception:
            continue
        if "python" not in (p.info.get("name") or "").lower():
            continue
        if not re.search(r"main\.py|dashboard_api|start\.py|watchdog|monitor", cl):
            continue
        if p.info["pid"] == self_pid:
            continue
        kind = "ENGINE" if re.search(r"[\\\\/]main\.py", cl) else (
            "DASH" if "dashboard" in cl else ("START" if "start.py" in cl else (
                "WATCHDOG" if "watchdog" in cl else "OTHER")))
        rows.append((kind, p.info["pid"], hd(p.info["create_time"]), cl[:70]))
    for r in sorted(rows):
        print("  %s pid=%s create=%s | %s" % r)
    print("  total=%d  （boot 08:10 之前创建的陈旧进程需单列）" % len(rows))
    stale = [r for r in rows if r[2] < BOOT_AT]
    if stale:
        print("  陈旧（早于 boot）: %s" % stale)
except Exception as exc:
    print("  FAIL-LOUD B 组读不到: %r" % (exc,))

section("C #269/#270/#271 冲突账本（窗内）")
cpath = os.path.join(DATA, "regime_arbiter", "conflicts.jsonl")
rows_in = []
scanned = 0
with open(cpath, encoding="utf-8") as fh:
    for ln in fh:
        scanned += 1
        try:
            r = json.loads(ln)
        except Exception:
            continue
        d = ts_to_dt(r.get("ts"))
        if d is None:
            continue
        if d >= BOOT_DT:
            rows_in.append((d, r))
first_ts = ts_to_dt(json.loads(open(cpath, encoding="utf-8").readline()).get("ts"))
print("C0 主文件 scanned=%d in_window=%d 首行=%s (%s) size=%.1f MB" % (
    scanned, len(rows_in), first_ts, "窗外" if first_ts and first_ts < BOOT_DT else "窗内",
    os.path.getsize(cpath) / 1048576.0))
if len(rows_in) < 2:
    print("  FAIL-LOUD：窗内行数不足，后续比值无效")
else:
    win_s = (rows_in[-1][0] - rows_in[0][0]).total_seconds() or 1.0
    a0, a1 = rows_in[0][1].get("arbitrations_total"), rows_in[-1][1].get("arbitrations_total")
    c0, c1 = rows_in[0][1].get("conflicts_total"), rows_in[-1][1].get("conflicts_total")
    l0, l1 = rows_in[0][1].get("conflicts_logged"), rows_in[-1][1].get("conflicts_logged")
    supp = sum(int(r.get("suppressed_repeats") or 0) for _, r in rows_in)
    none_sym = sum(1 for _, r in rows_in if not r.get("symbol"))
    print("C1 emitted=%d rate=%.2f/s projected_day=%.0f | suppressed窗内合计=%d" % (
        len(rows_in), len(rows_in) / win_s, len(rows_in) / win_s * 86400, supp))
    print("C2 分母增量 arbitrations=%s conflicts=%s logged=%s ⇒ 冲突率=%s" % (
        None in (a0, a1) and "NA" or a1 - a0,
        None in (c0, c1) and "NA" or c1 - c0,
        None in (l0, l1) and "NA" or l1 - l0,
        "NA" if not a1 else "%.3f" % (c1 / a1)))
    dconf = (c1 - c0) if None not in (c0, c1) else None
    print("C3 闭合判据 emitted+suppressed vs Δconflicts_total: %d+%d=%d vs %s ⇒ match=%s" % (
        len(rows_in), supp, len(rows_in) + supp, dconf,
        (len(rows_in) + supp) == dconf))
    print("C4 symbol=None 占比=%.1f%%（pre-r70 41.8%%，r70 首测 21.3%%）" % (100.0 * none_sym / len(rows_in)))
    print("C5 keys 分布=%s" % Counter((r.get("symbol") or "None") for _, r in rows_in).most_common(6))
    per_sec = defaultdict(int)
    for d, _ in rows_in:
        per_sec[int(d.timestamp())] += 1
    multi = sum(1 for v in per_sec.values() if v > 1)
    print("C6 同秒多行秒数=%d / 覆盖秒=%d ⇒ 单槽折叠仍在轮询（#287）" % (multi, len(per_sec)))
rot = [x for x in os.listdir(os.path.dirname(cpath)) if "conflicts.jsonl." in x]
print("C7 轮转件=%s sizes=%s" % (sorted(rot), [round(os.path.getsize(os.path.join(os.path.dirname(cpath), x)) / 1048576.0, 1) for x in sorted(rot)]))
if rot:
    tot = 0
    with open(os.path.join(os.path.dirname(cpath), sorted(rot)[0]), encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            if '"ts": "2026-11-24 0' in ln or '"ts": "2026-11-24T0' in ln:
                tot += 1
    print("C8 %s 内 11-24 行数=%d（日均须并扫 .1..3）" % (sorted(rot)[0], tot))

section("D sink 迁移自证（#289/#245/#266：不只看 stderr）")
files = {
    "stderr": os.path.join(LOGS, "main_stderr_20261124.log"),
    "applog": os.path.join(LOGS, "trading_2026-11-24.log"),
    "stderr_prev": os.path.join(LOGS, "main_stderr_20261123.log"),
}
pat = re.compile(r"\[RegimeArbiter\] conflict")
for k, f in files.items():
    if not os.path.exists(f):
        print("D %s: 文件不存在（谓词不可用，非「0 条」）" % k)
        continue
    hit = miss = 0
    with open(f, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            if not pat.search(ln):
                continue
            m = re.match(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})", ln)
            d = ts_to_dt(m.group(1)) if m else None
            if k.endswith("prev"):
                hit += 1  # 11-23 基线整日计数
            elif d and d >= BOOT_DT:
                hit += 1
            else:
                miss += 1
    print("D %s: %s 命中窗内=%d 窗外=%d 全量=%d" % (
        k, os.path.basename(f), hit, miss, hit + (miss if not k.endswith("prev") else 0)))
print("  判读：11-24 stderr=0 而 applog>0 ⇒ sink 已迁 loguru，grep stderr 是假缺席")

section("E #282 双写主暴露（20×3s 采样）")
rb = os.path.join(DATA, "risk_budget_state.json")
owner = Counter()
lock_vals = Counter()
snap_present = Counter()
samples = []
for i in range(20):
    try:
        d = json.load(open(rb, encoding="utf-8"))
        o = "ENGINE" if "snapshots" in d else ("ADAPTIVE" if "streak_lock_active" in d else "UNKNOWN")
        owner[o] += 1
        lock_vals[d.get("streak_lock_active", "<ABSENT>")] += 1
        snap_present[len(d.get("snapshots") or []) if "snapshots" in d else "<ABSENT>"] += 1
        samples.append((datetime.now().strftime("%H:%M:%S"), o))
    except Exception as exc:
        owner["READ_ERR"] += 1
        print("  READ ERR %r" % (exc,))
    if i < 19:
        time.sleep(3)
print("E0 采样=%d owner=%s" % (sum(owner.values()), dict(owner)))
print("E1 streak_lock_active=%s snapshots=%s" % (dict(lock_vals), dict(snap_present)))
print("E2 尾部序列=%s" % samples[-8:])
print("E3 判据：ENGINE 占比=%.1f%%（pre-r70 ≈15%%）；若 >0 ⇒ #282 反向危害仍开放" % (
    100.0 * owner["ENGINE"] / max(1, sum(owner.values()))))

section("F 错误日志族（窗内）+ 进程身份（#288）")
el = os.path.join(LOGS, "error_2026-11-24.log")
fam = Counter()
ident = Counter()
tot = inwin = 0
if os.path.exists(el):
    with open(el, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            tot += 1
            d = ts_to_dt(ln[:23])
            if not d or d < BOOT_DT:
                continue
            inwin += 1
            m = re.match(r"[^|]+\|\s*(\w+)\s*\|\s*([\w-]+)\s*\|\s*pid=(\d+)", ln)
            if m:
                ident[(m.group(2), m.group(3))] += 1
            msg = ln.split(" - ", 2)[-1].strip() if " - " in ln else ln.strip()
            fam[re.sub(r"\d+(\.\d+)?", "N", msg)[:70]] += 1
    print("F0 scanned=%d in_window=%d" % (tot, inwin))
    print("F1 身份分布=%s ⇒ #288 未闭" % ident.most_common(6))
    print("F2 族（窗内）：")
    for k, v in fam.most_common(12):
        print("     %4d  %s" % (v, k))
else:
    print("  FAIL-LOUD: %s 不存在" % el)

section("G 资金面（只读）")
for db, sqls in [
    ("data/trading.db", [("active_orders", "select count(*) from active_orders"),
                         ("order_attempts_today", "select count(*) from order_attempts where date(created_at)=date('now','localtime')"),
                         ("risk_events_today", "select count(*) from risk_events where substr(ts,1,10)='2026-11-24'")]),
    ("data/orders.db", [("orders_today", "select count(*) from orders where date(created_at)=date('now','localtime')")]),
]:
    p = os.path.join(ROOT, db)
    if not os.path.exists(p):
        print("G %s 不存在" % db)
        continue
    con = sqlite3.connect(p)
    for name, q in sqls:
        try:
            print("G %s.%s = %s" % (db, name, con.execute(q).fetchone()[0]))
        except Exception as exc:
            print("G %s.%s FAIL (%r)" % (db, name, exc))
    try:
        cur = con.execute("select name from sqlite_master where type='table' and name like '%trade%'")
        for (tn,) in cur.fetchall():
            try:
                n = con.execute("select count(*) from %s where substr(timestamp,1,10)='2026-11-24'" % tn).fetchone()[0]
            except Exception:
                try:
                    n = con.execute("select count(*) from %s where date(close_time)=date('now','localtime')" % tn).fetchone()[0]
                except Exception as exc2:
                    n = "FAIL %r" % (exc2,)
            print("G %s.%s 今日成交=%s" % (db, tn, n))
    except Exception as exc:
        print("G trade 表枚举 FAIL %r" % (exc,))
    con.close()
tr = json.load(open(os.path.join(DATA, "risk_status.json"), encoding="utf-8"))
print("G risk_status is_paused=%s reason=%s drawdown_pct=%s equity=%s effective_peak=%s peak=%s" % (
    tr.get("is_paused"), tr.get("pause_reason"), tr.get("drawdown_pct"),
    tr.get("current_equity"), tr.get("effective_peak"), tr.get("peak_equity")))
print("G tiers=%s" % tr.get("tier_triggered"))
ks = os.path.join(DATA, "kill_switch_state.json")
kdd = json.load(open(ks, encoding="utf-8"))
print("G kill_switch enabled=%s mtime=%s" % (kdd.get("enabled"), hd(os.path.getmtime(ks) * 1000)))

section("H 看板只读出口（带 token）")
token = ""
envp = os.path.join(ROOT, ".env")
if os.path.exists(envp):
    for ln in open(envp, encoding="utf-8", errors="replace"):
        if ln.startswith("DASHBOARD_TOKEN="):
            token = ln.split("=", 1)[1].strip().strip('"')
def get(path):
    req = urllib.request.Request("http://127.0.0.1:8080" + path)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except Exception as exc:
        return "ERR", repr(exc)
if not token:
    print("H0 跳过：.env 无 DASHBOARD_TOKEN")
for path, keys in [("/api/health", ["restart_count", "status"]),
                   ("/api/adaptive_tuning/audit", ["written_at", "threshold_adaptation"]),
                   ("/api/regime_gate/stats", ["rejected", "reasons", "total_evaluated"])]:
    st, body = get(path)
    if st == "ERR":
        print("H %s → %s（FAIL-LOUD，不可当成 0）" % (path, body))
        continue
    if isinstance(body, dict) and isinstance(body.get("data"), dict):
        body = body["data"]
    out = {}
    for k in keys:
        if isinstance(body, dict) and k in body:
            v = body[k]
            out[k] = v if not isinstance(v, dict) else {kk: vv for kk, vv in list(v.items())[:8]}
        else:
            out[k] = "<ABSENT>"
    print("H %s [%s] %s" % (path, st, json.dumps(out, ensure_ascii=False, default=str)[:600]))
    if path.endswith("audit") and isinstance(body, dict):
        ta = body.get("threshold_adaptation") or {}
        print("   audit.threshold_adaptation.status=%s evidence_paths=%s" % (
            ta.get("status"), str(ta.get("evidence_paths"))[:200]))
        print("   written_at=%s ⇒ #290：null 仍不能区分「未装载」与「装载但无写事件」" % body.get("written_at"))

section("I 计划外重启检查")
wd = os.path.join(LOGS, "watchdog_2026-11-24.log")
if os.path.exists(wd):
    ev = []
    with open(wd, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            d = ts_to_dt(ln[:23])
            if d and d >= BOOT_DT and re.search(r"restart|重启|拉起|spawn|start|心跳超时|timeout", ln, re.I):
                ev.append(ln.strip()[:150])
    print("I watchdog 窗内命中=%d" % len(ev))
    for e in ev[-6:]:
        print("   " + e)
else:
    print("  watchdog 日志不存在")
print("\nEND %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
