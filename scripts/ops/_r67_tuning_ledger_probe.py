# -*- coding: utf-8 -*-
"""第67轮只读探针：#251 调参账本闭合性盘点（不写任何文件、不发任何外部请求）。

要回答的问题：每一次 `min_signal_quality` 写入是否都留下一条可读回的回执，
以及「谁在什么时候把值改成什么」这条链能否被闭合地数出来。

判据全部取自实盘产物（`data/adaptive_tuning_ledger.json` + 权威日志明文与 .zip 分片），
不采信「单测里通过」这类间接证据。

分节：
  A 账本自身：行数、留存窗口、被裁行数、字段完备性（direction/pid 是本轮新增指纹）
  B 链条连续性：逐 (strategy, param) 走一遍 old vs 前一条 new，断裂计数
  C 写点↔回执对账：日志里的阈值写入事件 vs 账本里的行（改前应为「事件 ≫ 行数」）
  D 方向与来源分布：收紧/放宽/持平 × auto_tune/signal_relaxation/…（改前 放宽=0）
  E 落盘可信与告警：NUL 坏字节、`[TUNING-LEDGER]` 警告条数

`--cut=ISO` 给激活时刻：C/D 两节会分别给出「改前窗」与「改后窗」两组数，
改后窗才是本轮的生效证明（未给 cut 时只出全量与改前基线）。

#238/#245 口径：日志同时读明文与 .zip，每个数字都带「扫描行数」与窗口截止时刻。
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
LEDGER = os.path.join(DATA, "adaptive_tuning_ledger.json")

_args = [a for a in sys.argv[1:] if not a.startswith("--")]
CUT = None
for a in sys.argv[1:]:
    if a.startswith("--cut="):
        CUT = datetime.fromisoformat(a.split("=", 1)[1])
DAYS = _args or ["2026-11-22", "2026-11-23"]
NOW = datetime.now()


def _read_day(day: str):
    """读某一天的权威日志（明文 + 同名 .zip 都要读，#238）。返回 (行列表, 来源明细)。"""
    lines, seen, src = [], set(), []
    for path in sorted(glob.glob(os.path.join(LOGS, f"trading_{day}*"))):
        base = os.path.basename(path)
        if base in seen:
            continue
        seen.add(base)
        if base.endswith(".zip"):
            try:
                with zipfile.ZipFile(path) as zf:
                    text = zf.read(zf.namelist()[0]).decode("utf-8", "ignore")
            except Exception as exc:
                src.append(f"{base}=读取失败:{exc}")
                continue
        else:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        got = text.splitlines()
        lines.extend(got)
        src.append(f"{base}={len(got)}")
    return lines, src


def _clean(line: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", line)


def _ts_of(line: str):
    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") if m else None


def _row_ts(item):
    try:
        return datetime.fromisoformat(item.get("ts"))
    except (TypeError, ValueError):
        return None


def _bucket(rows):
    """按本轮新增字段统计：来源 × 方向 × 状态，并标出字段缺失的老行。"""
    src = collections.Counter(str(r.get("source", "<无>")) for r in rows)
    direction = collections.Counter(str(r.get("direction", "<旧行无>")) for r in rows)
    status = collections.Counter(str(r.get("status", "<无>")) for r in rows)
    no_pid = sum(1 for r in rows if r.get("pid") is None)
    return src, direction, status, no_pid


def main():
    print(f"=== 第67轮 #251 账本闭合性探针  运行时刻={NOW:%Y-%m-%d %H:%M:%S}"
          f"  激活线 cut={CUT or '（未给，只报全量/改前基线）'}  账本={LEDGER} ===")

    # ---------- A 账本自身 ----------
    raw = b""
    if os.path.exists(LEDGER):
        with open(LEDGER, "rb") as fh:
            raw = fh.read()
    print("\n[A] 账本文件")
    if not raw:
        print("  A1 文件不存在或为空 ⇒ 无账本可闭合（本轮改造无从验证）")
        state = {}
    else:
        nul = raw.count(b"\x00")
        text = raw.decode("utf-8", "ignore").replace("\x00", "")
        try:
            state = json.loads(text)
        except Exception as exc:
            print(f"  A1 解析失败: {exc}（size={len(raw)} NUL={nul}）")
            state = {}
        rows = state.get("ledger") if isinstance(state, dict) else None
        rows = rows if isinstance(rows, list) else []
        ts = [t for t in (_row_ts(r) for r in rows if isinstance(r, dict)) if t]
        src, direction, status, no_pid = _bucket([r for r in rows if isinstance(r, dict)])
        print(f"  A1 size={len(raw)} NUL坏字节={nul}（>0 即历史上那次非原子写留下的伤口）")
        print(f"  A2 行数={len(rows)} retention={state.get('retention', '<旧格式无>')} "
              f"dropped_rows={state.get('dropped_rows', '<旧格式无>')} "
              f"written_at={state.get('written_at', '<旧格式无>')}")
        if ts:
            print(f"  A3 轨迹跨度={min(ts):%Y-%m-%d %H:%M:%S} → {max(ts):%Y-%m-%d %H:%M:%S}"
                  f"（覆盖 {(max(ts)-min(ts)).total_seconds()/86400:.2f} 天）")
        print(f"  A4 来源分布={dict(src)}")
        print(f"  A5 方向分布={dict(direction)}")
        print(f"  A6 状态分布={dict(status)}")
        print(f"  A7 缺 pid 的行={no_pid}（本轮起每行必带写入者 PID；>0 均为改前存量）")

    all_rows = [r for r in (state.get("ledger") if isinstance(state, dict) else []) or []
                if isinstance(r, dict)]

    # ---------- B 链条连续性 ----------
    print("\n[B] 链条连续性（old vs 同 (strategy,param) 前一条 new）")
    chains = collections.defaultdict(list)
    for r in all_rows:
        chains[(r.get("strategy"), r.get("param"))].append(r)
    tot = gaps_total = explicit = 0
    for key in sorted(chains, key=str):
        links = breaks = 0
        prev = None
        for r in chains[key]:
            if r.get("chain_gap"):
                explicit += 1
            if prev is not None:
                a, b = _num(prev.get("new")), _num(r.get("old"))
                if a is not None and b is not None:
                    links += 1
                    if abs(b - a) > 1e-9:
                        breaks += 1
            prev = r
        tot += links
        gaps_total += breaks
        if links:
            print(f"  {key[0]}.{key[1]}: 可判连接 {links} 处，断裂 {breaks} 处"
                  f"（闭合率 {(links - breaks) / links:.1%}）")
    if tot:
        print(f"  B1 汇总：可判连接 {tot} 处，断裂 {gaps_total} 处，"
              f"闭合率 {(tot - gaps_total) / tot:.1%}（改前基线：14/19 行断裂）")
    else:
        print("  B1 无可判连接（账本为空或每策略仅 1 行）")
    print(f"  B2 账本内显式 chain_gap 行={explicit}（本轮新增字段；改后每处断裂都应在此可见）")

    # ---------- C 写点 ↔ 回执对账 ----------
    print("\n[C] 日志写入事件 vs 账本回执")
    total_scanned = 0
    ledger_warns = 0
    per_day_scanned = []
    apply_events = []
    tune_events = []
    for day in DAYS:
        lines, src = _read_day(day)
        per_day_scanned.append(f"{day}:{src or '无文件'}")
        for line in lines:
            clean = _clean(line)
            total_scanned += 1
            ts = _ts_of(clean)
            m = re.search(r"reason=(\S+)", clean)
            if "Adaptive strategy parameter applied" in clean and "parameter=min_signal_quality" in clean:
                apply_events.append((ts, m.group(1) if m else None))
            elif re.search(r"Auto-tune \S+: min_signal_quality [\d.]+ -> [\d.]+", clean):
                tune_events.append((ts, clean))
            elif "[TUNING-LEDGER]" in clean:
                ledger_warns += 1
    events = apply_events + tune_events
    print(f"  C0 扫描行数={total_scanned}（{' ; '.join(per_day_scanned)}）；"
          f"窗口=日 {'/'.join(DAYS)}，测量时刻={NOW:%H:%M:%S}")

    def _split_on_cut(items):
        if CUT is None:
            return len(items), "n/a", "n/a"
        post = sum(1 for it in items if it[0] is not None and it[0] >= CUT)
        return len(items), len(items) - post, post

    n_all, n_pre, n_post = _split_on_cut(apply_events)
    print(f"  C1 下发口 Adaptive strategy parameter applied: 合计={n_all} "
          f"改前={n_pre} 改后={n_post}")
    n_all, n_pre, n_post = _split_on_cut(tune_events)
    print(f"  C2 Auto-tune min_signal_quality: 合计={n_all} 改前={n_pre} 改后={n_post}")
    reasons = collections.Counter(r for ts, r in apply_events if _ts_ok(ts, DAYS))
    print(f"  C3 下发口按 reason={dict(reasons)}")
    tightened = sum(1 for ts, c in tune_events if _ts_ok(ts, DAYS) and _dir_of(c) == "tighten")
    loosened = sum(1 for ts, c in tune_events if _ts_ok(ts, DAYS) and _dir_of(c) == "loosen")
    print(f"  C4 Auto-tune 方向：收紧={tightened} 放宽={loosened}")
    ledger_rows = sum(1 for r in all_rows if r.get("param") == "min_signal_quality")
    print(f"  C5 账本内 min_signal_quality 行数={ledger_rows}"
          f"（改前该数 ≪ C1+C2 事件总数，即「写了没记账」的量）")
    if CUT:
        rows_after = [r for r in all_rows
                      if r.get("param") == "min_signal_quality"
                      and (_row_ts(r) or datetime.min) >= CUT]
        events_after = sum(1 for it in events if it[0] is not None and it[0] >= CUT)
        if events_after:
            print(f"  C6 改后窗：写入事件={events_after} 账本行={len(rows_after)} "
                  f"⇒ 回执覆盖率={len(rows_after) / events_after:.1%}（本轮目标=100%）")
        else:
            print("  C6 改后窗：暂无阈值写入事件（不可证伪，需继续观察）")
    print(f"  C7 [TUNING-LEDGER] 告警行（落盘失败/链条断裂）={ledger_warns}")

    print("\n探针结束：以上均为只读测量，未写入任何文件。")


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ts_ok(ts, days):
    return ts is not None and ts.strftime("%Y-%m-%d") in set(days)


def _dir_of(line):
    m = re.search(r"min_signal_quality ([\d.]+) -> ([\d.]+)", line)
    if not m:
        return None
    a, b = float(m.group(1)), float(m.group(2))
    return "tighten" if b > a else "loosen" if b < a else "flat"


if __name__ == "__main__":
    main()
