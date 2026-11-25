"""第 52 轮观察窗核验（只读，不导入 app 模块 ⇒ 不注册任何 loguru sink，见 #209）。

用法：
    python scripts/ops/_verify_r52_window.py                     # 默认第 52 轮 boot/cutoff
    python scripts/ops/_verify_r52_window.py --boot 2026-11-21T23:59:01 --cutoff 2026-11-22T00:30:00

**谓词口径**（历轮踩过的坑写死在这里，防倒写）：
1. 日志时间戳用 `T` 分隔；写成空格谓词恒真（`line[:19] >= '2026-11-21 23:59'` 永真）。
2. **闭区间** [boot, cutoff]；开放式 `>= boot` 会把排序高于字符串的非时间戳行（续行/Traceback）
   当成窗内行——第 51 轮因此虚报过 184 条「续行」。
3. 续行（无 ` | ` 的行）约占 4–12%，按级别计数前必须跳过。
4. **日志按日轮转**：轮转任务在每日 ≈00:23 把前一日 `system_YYYY-MM-DD.log` 压成 `.log.zip`
   并开当天新文件（实测 11-20/11-21/11-22 的 zip mtime = 00:23:44/46/47）。
   ⇒ 只扫 `system_*.log` 的谓词在**跨轮转的窗**上会静默漏掉整段（第 52 轮 23:59→00:23:46
   那 24 分钟全在被压进 zip 的文件里，明文只剩当天 00:23 之后），必须明文＋zip 一起读。
   另注：zip 内的行会**超出其文件名日期**（11-21 的日志一直写到 11-22 00:23），
   所以日期筛选按「名字日期 ≥ 窗首日」取，区间过滤交给时间戳谓词。
5. `orders.create_time` 是 **REAL epoch 秒**；`trade_records.create_time` 是 **TEXT ISO（空格分隔）**；
   两者不能共用一个阈值常量，类型不匹配的谓词在 SQLite 里恒假（＝"看似干净"）。
6. **平簿窗口里「0 条 DISPOSITION」只说明本轮没有处置发生，不等于 1:1 对齐已验证**。
   因此本脚本把「承诺行数」单独数出来：0 承诺 + 0 回执 只能表述为「窗内无事」，
   不能表述为「每条承诺都有回执」。
7. 读数时刻必须晚于窗尾 ≥60 s，且复读至两次一致（第 51 轮同区间三次读数 4659/4775/4841）。
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import re
import sqlite3
import zipfile
from pathlib import Path

DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")

REPO = Path(__file__).resolve().parents[2]
BOOT_DEFAULT = "2026-11-21T23:59:01"
CUTOFF_DEFAULT = "2026-11-22T00:30:00"

# 承诺面：必须是**带主语的完整短语**，只写 "exceeds threshold" 会把
# `Alert [SYSTEM_HIGH_CPU]: CPU usage …% exceeds threshold 80%` 全数计入（实测虚增 192 行）。
ANNOUNCE = {
    "ann_threshold": "exceeds threshold for",
    "ann_full_close": "exceeds full close threshold for",
    "ann_margin_critical": "Margin ratio critical for",
    "ann_liq_reduce": ", reducing 50%",
    "ann_symbol_limit": "due to single symbol limit",
    "ann_inner_full": "Full close threshold reached for",
    "ann_inner_reduce": "Reducing position by 50% for",
    "ann_liq_imminent": "force closing",
}
SIGS = {
    "disposition_all": "DISPOSITION[",
    "disposition_submitted": "verdict=submitted:",
    "disposition_skipped": "verdict=skipped:",
    "disposition_rejected": "verdict=rejected:",
    "disposition_failed": "verdict=failed:",
    **ANNOUNCE,
    "arm_suppressed_229": "框架外名义未冻结开仓",
    "mitigation_not_executed": "Mitigation NOT executed",
    "recon_failed_233": "Capital utilization reconciliation failed",
    "capital_ban": "禁止进攻性资金调配",
    "no_delivery_channel_148": "告警无投递通道",
    "regime_critical_232": "EMERGENCY REGIME DETECTED",
    "no_current_event_loop_218": "no current event loop",
    "exemption_release": "本次豁免发布摘除",
    "liveness_receipt": "liveness 回执",
}
STATE_FILES = ["data/kill_switch_state.json", "data/risk_events.jsonl",
               "data/notification_log.jsonl", "data/manual_override_positions.json",
               "data/risk_status.json", "data/position_state.json"]


def _iter_lines(f: Path):
    if f.suffix == ".zip":
        with zipfile.ZipFile(f) as z:
            for name in z.namelist():
                with z.open(name) as fh:
                    for raw in fh:
                        yield raw.decode("utf-8", "replace")
    else:
        with f.open(encoding="utf-8", errors="replace") as fh:
            yield from fh


def read_window(lo: str, hi: str) -> tuple[list[str], dict[str, int]]:
    """明文 + zip 一起扫；`per_source` 记录每个文件贡献了多少窗内行，
    轮转把窗切成两半这件事必须在输出里可见（否则漏读看起来像「无事发生」）。"""
    want = lo[:10]
    out: list[str] = []
    per_source: dict[str, int] = {}
    for f in sorted(REPO.glob("data/logs/system_*.log*"), key=lambda p: p.name):
        m = DATE_RE.search(f.name)
        if not m or m.group(1) < want:   # 早于窗首日的文件不含窗内行
            continue
        n = 0
        for line in _iter_lines(f):
            ts = line[:19]
            if lo <= ts <= hi:
                out.append(line)
                n += 1
        per_source[f.name] = n
    return out, per_source


def ro_count(db: str, sql: str, args=()) -> int:
    con = sqlite3.connect(f"file:{(REPO / db).as_posix()}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchone()[0]
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--boot", default=BOOT_DEFAULT)
    ap.add_argument("--cutoff", default=CUTOFF_DEFAULT)
    args = ap.parse_args()
    start = datetime.datetime.fromisoformat(args.boot)
    end = datetime.datetime.fromisoformat(args.cutoff)
    lo, hi = args.boot[:19], args.cutoff[:19]

    lines, per_source = read_window(lo, hi)
    sig = collections.Counter()
    lvl = collections.Counter()
    cont = 0
    parsed = []
    for line in lines:
        parts = line.split(" | ")
        if len(parts) < 3:
            cont += 1
            continue
        lvl[parts[1].strip()] += 1
        parsed.append(line)
        for key, needle in SIGS.items():
            if needle in line:
                sig[key] += 1

    announced = {k: sig.get(k, 0) for k in ANNOUNCE}
    n_announce = sum(announced.values())
    n_receipt = sig.get("disposition_all", 0)
    span = (end - start).total_seconds() / 60.0
    print(f"窗口 [{lo}] → [{hi}]（{span:.1f} min）  读取时刻 {datetime.datetime.now():%H:%M:%S}")
    print(f"  来源分片 {per_source}  ⇒ 跨轮转的窗由明文+zip 拼起来；"
          "若 zip 计数为 0 而窗跨过了轮转时刻，就是漏读而不是无事")
    print(f"  行数 {len(lines)}（续行/非时间戳 {cont} = {cont / max(len(lines), 1) * 100:.0f}%）  "
          f"级别 {dict(lvl)}")
    print("  签名计数")
    for k in SIGS:
        print(f"    {k:26s} {sig.get(k, 0)}")
    print(f"  承诺行合计={n_announce}  回执行合计={n_receipt}")
    if n_announce == 0:
        print("    ⇒ 窗内没有任何处置承诺 ⇒ 「每条承诺都有回执」这条性质本轮**未被实盘检验**，"
              "只有单测背书（test_close_announcement_and_receipt_are_one_to_one）")
    else:
        print(f"    ⇒ 承诺 {n_announce} 行 / 回执 {n_receipt} 行；"
              "逐条对齐须用 symbol+时间窗比对，不能只比总数（一次动作可被外层与内层各承诺一次）")
    print("  状态文件（mtime 是否只由实盘写主推进）")
    for rel in STATE_FILES:
        p = REPO / rel
        if not p.exists():
            print(f"    {rel:44s} MISSING")
            continue
        print(f"    {rel:44s} {p.stat().st_size:>9d}B "
              f"{datetime.datetime.fromtimestamp(p.stat().st_mtime):%m-%d %H:%M:%S}")
    ks = json.loads((REPO / "data/kill_switch_state.json").read_text(encoding="utf-8"))
    print(f"  kill_switch: enabled={ks.get('enabled')} enabled_by={ks.get('enabled_by')}")
    print("  资金面（谓词按各列自身类型）")
    print("    orders since boot        =", ro_count(
        "data/orders.db", "SELECT COUNT(*) FROM orders WHERE create_time >= ?",
        (start.timestamp(),)))
    print("    trade_records since boot =", ro_count(
        "data/trading.db", "SELECT COUNT(*) FROM trade_records WHERE create_time >= ?",
        (start.strftime("%Y-%m-%d %H:%M:%S"),)))
    print("    trade_records open       =", ro_count(
        "data/trading.db", "SELECT COUNT(*) FROM trade_records WHERE status='open'"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
