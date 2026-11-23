# -*- coding: utf-8 -*-
"""第68轮只读探针：自适应「下发面」与「阈值放松拒绝快照」的可审计性（#252）。

不写任何文件、不发任何外部请求、不碰交易所接口。

口径（#238/#245）：日志同时扫明文与 .zip 分片，每个计数都附「扫描行数」；
行首先剥 ANSI 转义，否则按行锚定的谓词会静默漏读。

用法：
    ./.venv/Scripts/python.exe -X utf8 scripts/ops/_r68_dispatch_probe.py [--cut=YYYY-MM-DD HH:MM:SS]
    位置参数＝要扫的日期（默认 2026-11-22 与 2026-11-23）。
"""

from __future__ import annotations

import collections
import glob
import json
import os
import re
import sys
import zipfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
LOGS = os.path.join(ROOT, "logs")

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_APPLIED = re.compile(
    r"Adaptive strategy parameter applied: strategy=(\S+) .*?"
    r"config_changed=(\S+) runtime_changed=(\S+)(?: dispatch=(\S+))?"
    r"(?: runtime_before=(\S+) runtime_after=(\S+))?(?: reason=(\S+))?"
)
_SKIPPED = re.compile(
    r"Signal-threshold relaxation skipped: strategy=(\S+) reason=(\S+)"
)


def _args(argv):
    cut, days = None, []
    for item in argv:
        if item.startswith("--cut="):
            cut = item[6:].strip() or None
        else:
            days.append(item)
    return cut, (days or ["2026-11-22", "2026-11-23"])


def _read_day(day: str):
    """明文 + 同名 .zip 一起读（#238）。返回 (剥过 ANSI 的行, 来源明细)。"""
    lines, src = [], []
    for path in sorted(glob.glob(os.path.join(LOGS, f"trading_{day}*"))):
        base = os.path.basename(path)
        try:
            if base.endswith(".zip"):
                with zipfile.ZipFile(path) as zf:
                    text = zf.read(zf.namelist()[0]).decode("utf-8", "ignore")
            else:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
        except Exception as exc:  # 读不到必须显式报错，不能当「没有」
            src.append(f"{base}=读取失败:{exc}")
            continue
        got = _ANSI.sub("", text).splitlines()
        lines.extend(got)
        src.append(f"{base}={len(got)}")
    return lines, src


def _stamp(line: str) -> str:
    match = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
    return match.group(1) if match else ""


def main(argv=None) -> int:
    cut, days = _args(sys.argv[1:] if argv is None else argv)
    now = datetime.now()
    print(
        f"=== 第68轮 #252 下发面/拒绝快照探针  运行时刻={now:%Y-%m-%d %H:%M:%S}  "
        f"激活线 cut={cut or '（未给，只报全量/改前基线）'} ===\n"
    )

    applied_all: collections.Counter = collections.Counter()
    reason_all: collections.Counter = collections.Counter()
    dispatch_all: collections.Counter = collections.Counter()
    skipped_all: collections.Counter = collections.Counter()
    scanned = 0
    sources = []
    after = {"applied": collections.Counter(), "dispatch": collections.Counter(),
             "skipped": collections.Counter()}

    for day in days:
        lines, src = _read_day(day)
        scanned += len(lines)
        sources.extend(src)
        for line in lines:
            stamp = _stamp(line)
            in_window = bool(cut) and bool(stamp) and stamp < cut
            m = _APPLIED.search(line)
            if m:
                strategy, cfg, runtime, dispatch, _before, _after, reason = m.groups()
                key = (strategy, f"config_changed={cfg}", f"runtime_changed={runtime}")
                applied_all[key] += 1
                reason_all[reason or "<无>"] += 1
                if dispatch:
                    dispatch_all[(strategy, dispatch)] += 1
                if in_window:
                    after["applied"][key] += 1
                continue
            s = _SKIPPED.search(line)
            if s:
                strategy, reason = s.groups()
                skipped_all[reason] += 1
                if in_window:
                    after["skipped"][reason] += 1

    print("[A] 下发口（Adaptive strategy parameter applied）按 (策略, 两态) 分布")
    print(f"  A0 扫描行数={scanned}（{'; '.join(f'{d}:' + ','.join(x for x in sources if x.startswith(f'trading_{d}')) for d in days)}）")
    print(f"  A1 全量条数={sum(applied_all.values())}")
    for (strategy, cfg, runtime), count in sorted(applied_all.items()):
        print(f"      x{count:<6} {strategy:<20} {cfg:<22} {runtime}")
    print(
        "  A2 runtime_changed=False 条数/总条数="
        f"{sum(c for (s, cfg, rt), c in applied_all.items() if not rt.endswith('=True'))}"
        f"/{sum(applied_all.values())}"
    )
    print(f"  A4 下发口 reason 分布={dict(reason_all)}")
    print("  A3 改后新增的 dispatch= 字段（回执诚实化后才可能有值）：")
    if dispatch_all:
        for (strategy, outcome), count in sorted(dispatch_all.items()):
            print(f"      x{count:<6} {strategy:<20} dispatch={outcome}")
    else:
        print("      n/a（该窗口内没有任何一条带 dispatch= 的下发日志 ⇒ 改动未激活或尚未触发）")

    print("\n[B] 阈值放松拒绝口（Signal-threshold relaxation skipped）")
    print(f"  B1 全量条数={sum(skipped_all.values())} 按 reason={dict(skipped_all)}")
    if cut:
        print(
            f"  B2 cut 之后：下发={sum(after['applied'].values())} 拒绝="
            f"{sum(after['skipped'].values())}（把 B2 拒绝数与 C 节 stats.evaluated 对照，"
            f"相等才叫「快照不再恒空」）"
        )

    print("\n[C] 落盘快照自证（data/capital_utilization_state.json）")
    state_path = os.path.join(DATA, "capital_utilization_state.json")
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except Exception as exc:
        print(f"  C0 读取失败：{exc}")
        return 1
    snapshot = state.get("signal_threshold_adaptation")
    stats = state.get("signal_threshold_adaptation_stats")
    mtime = datetime.fromtimestamp(os.path.getmtime(state_path)).strftime("%Y-%m-%d %H:%M:%S")
    print(f"  C0 mtime={mtime} status={state.get('status')} action={state.get('recommended_action')}")
    print(
        f"  C1 signal_threshold_adaptation len={len(snapshot) if isinstance(snapshot, dict) else snapshot}"
        f" 内容前 300 字={json.dumps(snapshot, ensure_ascii=False)[:300]}"
    )
    print(
        f"  C2 signal_threshold_adaptation_stats={'<字段不存在（改前）>' if stats is None else json.dumps(stats, ensure_ascii=False)[:300]}"
    )
    print(
        "  C3 判据：改后 stats.evaluated 必须 ≈ B1（拒绝条数），且 C1 不得为空字典；"
        "若真未评估过，C1 必须显式给出 _state=never_evaluated 而不是空。"
    )

    print("\n[D] 调参账本联动（#251 的行现在应带 runtime 字段）")
    ledger_path = os.path.join(DATA, "adaptive_tuning_ledger.json")
    try:
        with open(ledger_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception as exc:
        print(f"  D0 读取失败：{exc}")
        return 1
    rows = payload.get("ledger", [])
    with_runtime = [r for r in rows if isinstance(r.get("runtime"), dict)]
    outcomes = collections.Counter(
        (r.get("strategy"), r["runtime"].get("outcome")) for r in with_runtime
    )
    print(f"  D1 账本行数={len(rows)} 带 runtime 回执的行={len(with_runtime)}")
    for (strategy, outcome), count in sorted(outcomes.items()):
        print(f"      x{count:<6} {strategy:<20} runtime={outcome}")

    print("\n探针结束：以上均为只读测量，未写入任何文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
