"""第 52 轮重启后的健康检查（只读；不导入 app 模块 ⇒ 不注册 sink，见 #209）。

用法：python scripts/ops/_r52_health.py [--boot 2026-11-21T23:59:01]

判据来自 `[[okx-quant-live-ops]]` 的 post-boot checklist：
启动同步 → 交易闸门开 → 巡检服务起 → orders.db 无 init/pending 残留 →
心跳在推进 → 资金面零动单 → KillSwitch 仍是操作者那条解除（`enabled_by=ops`）。
"""
from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import re
import sqlite3
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
KEYS = ("startup sync", "trading gate", "OrderPatrolService started",
        "RealTimeRiskMonitor initialized", "manual_override", "豁免",
        "DISPOSITION[", "Event loop blocked")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--boot", default="2026-11-21T23:59:01")
    args = ap.parse_args()
    boot = datetime.datetime.fromisoformat(args.boot)
    boot_epoch = boot.timestamp()

    # 只看 boot 之后的行。**轮转（每日 ≈00:23）会把前一日压成 .zip** ⇒ 跨轮转的窗必须
    # 明文＋zip 一起读，否则整段静默漏读（#238：第 52 轮修正前窗内读到 0 行，修正后 6539 行）
    cutoff_str = boot.strftime("%Y-%m-%dT%H:%M:%S")
    tail = []
    for f in sorted(REPO.glob("data/logs/system_*.log*")):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", f.name)
        if not m or m.group(1) < boot.strftime("%Y-%m-%d"):
            continue
        if f.suffix == ".zip":
            with zipfile.ZipFile(f) as z:
                for name in z.namelist():
                    with z.open(name) as fh:
                        lines = [raw.decode("utf-8", "replace") for raw in fh]
        else:
            with f.open(encoding="utf-8", errors="replace") as fh:
                lines = list(fh)
        tail.extend(l.rstrip() for l in lines if cutoff_str <= l[:19])
    print(f"boot={args.boot}  窗内行数={len(tail)}  读取={datetime.datetime.now():%H:%M:%S}")
    for key in KEYS:
        hits = [l for l in tail if key in l]
        last = hits[-1][:130] if hits else ""
        print(f"  {key:32s} {len(hits):4d}  {last}")

    hb = REPO / "data" / "heartbeat.json"
    age = datetime.datetime.now().timestamp() - hb.stat().st_mtime
    print(f"  heartbeat age={age:.0f}s pid={json.loads(hb.read_text(encoding='utf-8')).get('pid')}")

    con = sqlite3.connect(f"file:{(REPO / 'data/orders.db').as_posix()}?mode=ro", uri=True)
    stale = con.execute("SELECT COUNT(*) FROM orders WHERE status IN ('init','pending')").fetchone()[0]
    since = con.execute("SELECT COUNT(*) FROM orders WHERE create_time >= ?", (boot_epoch,)).fetchone()[0]
    con.close()
    con2 = sqlite3.connect(f"file:{(REPO / 'data/trading.db').as_posix()}?mode=ro", uri=True)
    tr = con2.execute("SELECT COUNT(*) FROM trade_records WHERE create_time >= ?",
                      (boot.strftime("%Y-%m-%d %H:%M:%S"),)).fetchone()[0]
    op = con2.execute("SELECT COUNT(*) FROM trade_records WHERE status='open'").fetchone()[0]
    con2.close()
    print(f"  orders.db init/pending={stale}  orders since boot={since}  "
          f"trade_records since boot={tr}  open={op}")

    errs = [(p, os.path.getsize(p)) for p in sorted(glob.glob(str(REPO / "logs" / "error_*.log")))]
    print("  logs/error_* :", errs[-1] if errs else "none")

    ks = json.loads((REPO / "data/kill_switch_state.json").read_text(encoding="utf-8"))
    print(f"  kill_switch enabled={ks.get('enabled')} enabled_by={ks.get('enabled_by')} "
          f"mtime={datetime.datetime.fromtimestamp((REPO / 'data/kill_switch_state.json').stat().st_mtime):%m-%d %H:%M:%S}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
