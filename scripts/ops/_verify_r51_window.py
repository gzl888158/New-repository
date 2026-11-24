"""第 51 轮观察窗核验（只读，不导入 app 模块 ⇒ 不注册任何 loguru sink，见 #209）。

用法：
    python scripts/ops/_verify_r51_window.py                 # 默认窗起 2026-11-21T22:55:06
    python scripts/ops/_verify_r51_window.py --cutoff 23:17  # 显式窗尾，便于复现口径

**谓词口径**（本轮踩过的坑全写在这里，防倒写）：
- 日志时间戳用 `T` 分隔（`line[:19] >= '2026-11-21T22:55:06'`）；写成空格谓词恒真。
- 续行（无 ` | ` 的行）约占 6–12%，按级别计数时必须先跳过，否则级别和为 0。
- `orders.create_time` 是 **REAL epoch 秒**；`trade_records.create_time` 是 **TEXT ISO（空格分隔）**。
  两者不能共用一个阈值常量。
- 平簿窗口里「0 条某签名」只说明该路径本轮未被触发，不等于修复生效（窗口短于触发周期时更甚）。
- **读数时刻必须晚于窗尾**：本轮同一闭区间在 cutoff 前后取到 4659 / 4775 / 4841，cutoff 之后 ≥60 s
  的两次读数完全一致（4841）。日志按时间严格有序（全 11-21 文件乱序行 0），所以差值来自
  「窗口尚未写完」，不是乱序补写；窗尾定稿须复读一次、两次相等才算数。
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import sqlite3
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOG = REPO / "data" / "logs" / "system_2026-11-21.log"
BOOT_LOG_TS = "2026-11-21T22:55:06"
BOOT_EPOCH = 1795272906          # 引擎 PID 21008/44532 create_time
BOOT_TEXT = "2026-11-21 22:55:06"

SIGS = {
    "regime_critical": "EMERGENCY REGIME DETECTED",
    "liveness_release": "#129 正解A",
    "mitigation_not_executed": "Mitigation NOT executed",
    "arm_suppressed": "框架外名义未冻结开仓",
    "recon_failed": "Capital utilization reconciliation failed",
    "capital_ban": "禁止进攻性资金调配",
    "no_delivery_channel": "告警无投递通道",
    "no_current_event_loop": "no current event loop",
    "recovery_circuit": "Recovery circuit",
    "recovery_recovered": "recovered",
    "utilization_cycle": "Capital utilization:",
    "riskgate_blocked": "RiskGate BLOCKED",
    "kill_switch_change": "KillSwitch",
    "foreign_only": "skipped:foreign_only_exposure",
}
STATE_FILES = ["data/kill_switch_state.json", "data/risk_events.jsonl",
               "data/notification_log.jsonl", "data/manual_override_positions.json",
               "data/position_state.json"]


def ro_count(db: str, sql: str):
    con = sqlite3.connect(f"file:{(REPO / db).as_posix()}?mode=ro", uri=True)
    try:
        return con.execute(sql).fetchone()[0]
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cutoff", default=None, help="窗尾 HH:MM（默认＝现在）")
    args = ap.parse_args()
    now = datetime.datetime.now()
    if args.cutoff:
        h, m = args.cutoff.split(":")
        end = now.replace(hour=int(h), minute=int(m), second=59, microsecond=0)
    else:
        end = now
    cut_end = end.strftime("%Y-%m-%dT%H:%M:%S")

    sig = collections.Counter()
    lvl = collections.Counter()
    crit = collections.Counter()
    err = collections.Counter()
    total = cont = 0
    with LOG.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            ts = line[:19]
            if ts < BOOT_LOG_TS or ts > cut_end:
                continue
            total += 1
            parts = line.split(" | ")
            if len(parts) < 3:
                cont += 1
                continue
            lvl[parts[1].strip()] += 1
            for key, needle in SIGS.items():
                if needle in line:
                    sig[key] += 1
            if parts[1].strip() == "CRITICAL":
                crit[parts[2].strip()[:40]] += 1
            elif parts[1].strip() == "ERROR":
                err[parts[2].strip()[:60]] += 1

    span = (end - datetime.datetime.strptime(BOOT_LOG_TS, "%Y-%m-%dT%H:%M:%S")).total_seconds() / 60.0
    print(f"窗口 {BOOT_LOG_TS[11:19]} → {cut_end[11:19]}（{span:.1f} min）")
    print(f"  行数 {total}（续行 {cont} = {cont / max(total,1) * 100:.0f}%）  级别 {dict(lvl)}")
    print("  签名计数")
    for k in SIGS:
        print(f"    {k:24s} {sig.get(k, 0)}")
    print("  CRITICAL 前 5 类:", crit.most_common(5))
    print("  ERROR 前 5 类:", err.most_common(5))
    print("  状态文件")
    for rel in STATE_FILES:
        p = REPO / rel
        if not p.exists():
            print(f"    {rel:44s} MISSING")
            continue
        print(f"    {rel:44s} {p.stat().st_size:>8d}B "
              f"{datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime('%m-%d %H:%M:%S')}")
    ks = json.loads((REPO / "data/kill_switch_state.json").read_text(encoding="utf-8"))
    print(f"  kill_switch: enabled={ks.get('enabled')} enabled_by={ks.get('enabled_by')}")
    print("  资金面")
    sql_orders = "SELECT COUNT(*) FROM orders WHERE create_time >= %d" % BOOT_EPOCH
    sql_tr_since = ("SELECT COUNT(*) FROM trade_records "
                    "WHERE create_time >= '%s'") % BOOT_TEXT
    sql_tr_open = "SELECT COUNT(*) FROM trade_records WHERE status='open'"
    print("    orders since boot          =", ro_count("data/orders.db", sql_orders))
    print("    trade_records since boot   =", ro_count("data/trading.db", sql_tr_since))
    print("    trade_records open         =", ro_count("data/trading.db", sql_tr_open))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
