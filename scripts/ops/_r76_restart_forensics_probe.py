"""第76轮 重启装载取证（只读）：boot 健康清单 + 裸奔窗 + 装载后判据。

零写入：不写 data/、不动任何订单/风控状态。
窗谓词按**行内时间戳**过滤（不是文件 mtime）——文件级过滤会把整天历史读成窗内命中（#245/#289 家族）。
main_stderr_*.log 与 trading_*.log 是同事件双写，故只读 trading_*.log 一份。
"""
import glob
import json
import os
import re
import sqlite3
import time
from datetime import datetime

import psutil

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
LOGS = os.path.join(ROOT, "logs")

LINE_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})")


def _line(msg):
    print(msg, flush=True)


def stack_pids():
    """按 cmdline 参数末段判脚本名，并排除本进程（#313 自匹配规避）。"""
    me = os.getpid()
    rows = []
    for p in psutil.process_iter(["pid", "cmdline"]):
        try:
            if p.info["pid"] == me:
                continue
            cmd = p.info["cmdline"] or []
            if not cmd:
                continue
            tail = [os.path.basename(c) for c in cmd]
            for name in ("main.py", "watchdog.py", "dashboard_api.py"):
                if name in tail:
                    rows.append((name, p.info["pid"], p.create_time(), " | ".join(cmd)[:120]))
                    break
        except Exception:
            continue
    return rows


def line_epoch(line):
    m = LINE_TS.match(line)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S.%f").timestamp()
    except Exception:
        return None


def scan(files, needles, win_lo, win_hi):
    """返回 (hits, 总行数, 窗内行数, 无时间戳行数)。窗=[win_lo, win_hi]。"""
    hits = {k: [] for k in needles}
    total = in_win = no_ts = 0
    for fp in files:
        with open(fp, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                total += 1
                ts = line_epoch(line)
                if ts is None:
                    no_ts += 1
                    continue
                if not (win_lo <= ts <= win_hi):
                    continue
                in_win += 1
                for n in needles:
                    if n in line:
                        hits[n].append((os.path.basename(fp), line.rstrip()[:280]))
    return hits, total, in_win, no_ts


def main():
    now = time.time()
    _line(f"=== 第76轮 重启取证 {datetime.now().isoformat()} ===")

    rows = stack_pids()
    _line("[进程]")
    boot = None
    for name, pid, ct, cmd in sorted(rows, key=lambda r: r[2]):
        _line(f"  {name:16s} pid={pid} born={datetime.fromtimestamp(ct).strftime('%H:%M:%S.%f')[:-3]} {cmd}")
        if name == "main.py" and "Program Files" in cmd:
            boot = ct if boot is None else min(boot, ct)
    if boot is None:
        _line("  !! 引擎 worker 出生时间不可得 ⇒ 窗判据作废")
        return 2
    boot_hms = datetime.fromtimestamp(boot).strftime("%H:%M:%S.%f")[:-3]
    _line(f"  boot(引擎 worker)={boot_hms} epoch={boot}")

    hb_path = os.path.join(DATA, "heartbeat.json")
    if os.path.exists(hb_path):
        hb = json.load(open(hb_path, encoding="utf-8"))
        _line(f"[心跳] pid={hb.get('pid')} uptime={hb.get('uptime_seconds')} "
              f"age={round(now - os.path.getmtime(hb_path), 1)}s")

    files = sorted(glob.glob(os.path.join(LOGS, "trading_*.log")))
    _line(f"[取证面] 文件={[os.path.basename(f) for f in files]}")

    # ---- 1. boot 后（至今）健康清单 ----
    needles = ["startup sync", "trading gate OPENED", "OrderPatrolService started",
               "trading gate CLOSED", "已消费干预信号 global_pause", "Event loop blocked",
               "Traceback", "dirty=", "Effective peak reset to current equity",
               "Initial equity:", "Failed to load peak equity from DB"]
    hits, total, in_win, no_ts = scan(files, needles, boot, now + 1)
    _line(f"[boot 后清单] 窗=[boot,now] 扫描总行={total} 窗内行={in_win} 无时间戳行={no_ts} "
          f"⇒ 以下命中只可能是窗内的")
    for n in needles:
        _line(f"  [{n}] 窗内命中={len(hits[n])}")
        for fn, ln in hits[n][:4]:
            _line(f"      {fn}: {ln}")
    if total == 0 or in_win == 0:
        _line("  !! 分母为 0 ⇒ 本清单判词作废（空谓词，#303 家族）")

    # ---- 2. 裸奔窗 ----
    pause_line = hits["已消费干预信号 global_pause"]
    _line("[裸奔窗]")
    _line(f"  boot={boot_hms}")
    _line(f"  signal_file_now_exists={os.path.exists(os.path.join(DATA, 'intervention_signal.json'))}"
          f"（消费后由引擎自行删除）")
    consumed_ts = None
    if pause_line:
        fn, ln = pause_line[-1]
        consumed_ts = line_epoch(ln)
        _line(f"  消费行: {ln[:240]}")
        _line(f"  消费时刻={datetime.fromtimestamp(consumed_ts).strftime('%H:%M:%S.%f')[:-3]} "
              f"boot→消费={round(consumed_ts - boot, 3)}s")
    else:
        _line("  !! 未见消费行 ⇒ 暂停未落地（资金面告警）")
    for gate in hits["OrderPatrolService started"]:
        ts = line_epoch(gate[1])
        if ts and consumed_ts:
            _line(f"  可开新仓(巡检启动)→消费 = {round(consumed_ts - ts, 3)}s   :: {gate[1][:120]}")

    # 窗内动单取样：真下单出口的字面量
    bwin = (boot, consumed_ts) if consumed_ts else (boot, now)
    oneedles = ["ORD", "signal_type=", "_submit_order", "place_order", "下单", "开仓"]
    ohits, ototal, oin, ono = scan(files, oneedles, bwin[0], bwin[1])
    _line(f"  窗[{datetime.fromtimestamp(bwin[0]).strftime('%H:%M:%S')}"
          f"→{datetime.fromtimestamp(bwin[1]).strftime('%H:%M:%S.%f')[:-3]}] "
          f"行={oin}（总行={ototal}）")
    for n in oneedles:
        _line(f"    [{n}] 命中={len(ohits[n])}")
        for fn, ln in ohits[n][:5]:
            _line(f"        {fn}: {ln}")

    # ---- 3. orders.db 窗内 ----
    _line("[窗内订单] orders.db（mode=ro）")
    try:
        con = sqlite3.connect("file:" + os.path.join(DATA, "orders.db").replace("\\", "/") + "?mode=ro", uri=True)
        cur = con.cursor()
        cur.execute("select count(*) from orders where create_time >= ?", (boot,))
        _line(f"  create_time>=boot 行数={cur.fetchone()[0]}")
        cur.execute("select count(*) from orders where create_time >= ? and create_time <= ?",
                    (bwin[0], bwin[1]))
        _line(f"  裸奔窗内行数={cur.fetchone()[0]}")
        cur.execute("select count(*) from orders where status in ('init','pending','live','LIVE')")
        _line(f"  全表 init/pending/live={cur.fetchone()[0]}")
        con.close()
    except Exception as e:
        _line(f"  !! {type(e).__name__}: {e}")

    # ---- 4. 装载后判据（磁盘侧）----
    _line("[risk_status.json]")
    rs = json.load(open(os.path.join(DATA, "risk_status.json"), encoding="utf-8"))
    for k in ("is_paused", "pause_reason", "writer", "current_drawdown", "effective_peak",
              "peak_equity", "initial_capital", "last_update"):
        if k in rs:
            _line(f"  {k}={json.dumps(rs[k], ensure_ascii=False)[:200]}")
    _line(f"  drawdown_basis={json.dumps(rs.get('drawdown_basis'), ensure_ascii=False)[:500]}")

    ks = os.path.join(DATA, "kill_switch_state.json")
    if os.path.exists(ks):
        kd = json.load(open(ks, encoding="utf-8"))
        _line(f"[KillSwitch] enabled={kd.get('enabled')} "
              f"mtime={datetime.fromtimestamp(os.path.getmtime(ks)).strftime('%m-%d %H:%M:%S')}")

    _line("[B1 config 文件]（读磁盘）")
    try:
        import sys
        sys.path.insert(0, ROOT)
        from configs.settings import config_yaml_path, config_versions_dir
        cp, vd = config_yaml_path(), config_versions_dir()
        _line(f"  config_yaml_path={cp} exists={os.path.exists(cp)} "
              f"is_absolute={os.path.isabs(cp)} "
              f"mtime={datetime.fromtimestamp(os.path.getmtime(cp)).strftime('%m-%d %H:%M:%S')}")
        _line(f"  config_versions_dir={vd} exists={os.path.isdir(vd)} "
              f"entries={len(os.listdir(vd)) if os.path.isdir(vd) else -1}")
        cwd_copy = os.path.join(os.getcwd(), "config.yaml")
        _line(f"  CWD 件={cwd_copy} 与权威件同一路径="
              f"{os.path.realpath(cwd_copy) == os.path.realpath(cp)}")
    except Exception as e:
        _line(f"  !! {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
