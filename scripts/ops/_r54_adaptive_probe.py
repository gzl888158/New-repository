# -*- coding: utf-8 -*-
"""第54轮只读探针：自适应策略层的可证伪性盘点（不写任何文件、不发任何外部请求）。

要回答的问题只有一个：**自适应环路是否真的改变了实盘行为，以及它的自我评价能否为假。**
判据全部取自实盘产物（append-only 账本 + 权威日志明文与 .zip 分片 + 状态快照），
不采信任何「配置里开了」或「单测里通过」的间接证据。

分节：
  A 调参落地性：adaptive_controller 前向调参是否到达策略实例/config.yaml
  B 闭环可证伪性：[CLOSED-LOOP] Confirm 用的新成交样本数能否为 0
  C 唯一真能改实盘的路径：_apply_adaptive_signal_quality 的 config/runtime 两态
  D 资金侧自适应动作：idle-cash position_boost 的实际取值分布
  E 空转环路：状态快照里恒空/恒中性的自适应字段

#238/#245 口径：日志同时读明文与 .zip，每个数字都带「扫描行数」与窗口截止时刻。
"""

from __future__ import annotations

import collections
import glob
import json
import os
import re
import sqlite3
import sys
import zipfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
LOGS = os.path.join(ROOT, "logs")

DAYS = sys.argv[1:] or ["2026-11-22", "2026-11-23"]
NOW = datetime.now()


def _read_day(day: str):
    """读某一天的权威日志（明文 + 同名 .zip 都要读，#238）。返回 (行列表, 来源明细)。"""
    lines, seen, src = [], set(), []
    # 一个 glob 同时覆盖明文与 .zip（#238：只扫明文会静默漏掉整段）
    for path in sorted(glob.glob(os.path.join(LOGS, f"trading_{day}*"))):
        base = os.path.basename(path)
        if base in seen:
            continue
        seen.add(base)
        if base.endswith(".zip"):
            try:
                with zipfile.ZipFile(path) as zf:
                    text = zf.read(zf.namelist()[0]).decode("utf-8", "ignore")
            except Exception as exc:  # 读不到就必须显式报错，不能当「没有」
                src.append(f"{base}=读取失败:{exc}")
                continue
        else:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        got = text.splitlines()
        lines.extend(got)
        src.append(f"{base}={len(got)}")
    return lines, src


def _scan(lines, pattern):
    """返回 (命中行, 扫描行数)——每个窗内数字都必须带扫描量（#245）。"""
    rx = re.compile(pattern)
    return [l for l in lines if rx.search(l)], len(lines)


def _clean(line: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", line)


def section_a_tuning_ledger() -> None:
    print("\n== A. 自适应调参是否落地 ==")
    path = os.path.join(DATA, "adaptive_tuning_ledger.json")
    if not os.path.exists(path):
        print("  账本不存在（说明该闭环从未落盘）")
        return
    d = json.loads(open(path, encoding="utf-8").read().replace("\x00", ""))
    led = d.get("ledger") or []
    print(f"  {os.path.basename(path)} rows={len(led)} "
          f"mtime={datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec='seconds')}")
    print("  按 (source,status):", dict(collections.Counter(
        f"{x.get('source')}/{x.get('status')}" for x in led)))
    print("  按 reason:", dict(collections.Counter(str(x.get("reason")) for x in led)))

    # 收紧（new>old）与放宽（new<old）各自的账本条数
    tight = loos = flat = 0
    for x in led:
        if x.get("param") != "min_signal_quality":
            continue
        try:
            old, new = float(x["old"]), float(x["new"])
        except (TypeError, ValueError, KeyError):
            continue
        if new > old:
            tight += 1
        elif new < old:
            loos += 1
        else:
            flat += 1
    print(f"  账本方向：收紧={tight} 放宽={loos} 持平={flat}（放宽若为 0 而日志有放宽事件 ⇒ 放宽无回执）")

    traj = collections.defaultdict(list)
    for x in led:
        if x.get("param") == "min_signal_quality":
            traj[x.get("strategy")].append((x.get("ts"), x.get("old"), x.get("new")))
    for s, rows in traj.items():
        rows.sort()
        print(f"  轨迹 {s}: " + " → ".join(f"{n}" for _, _, n in rows[-12:]))

    # config.yaml 里的静态基准：证明调参从不持久化
    cfg = os.path.join(ROOT, "config.yaml")
    text = open(cfg, encoding="utf-8", errors="ignore").read()
    print("  config.yaml 各策略 min_signal_quality（重启即回到这里）：")
    cur = None
    for ln in text.splitlines():
        m = re.match(r"^  ([a-z_][a-z0-9_]*):\s*$", ln)
        if m:
            cur = m.group(1)
        m2 = re.match(r"^\s+min_signal_quality:\s*([0-9.]+)\s*$", ln)
        if m2 and cur:
            print(f"    {cur} = {m2.group(1)}")
    print("  代码事实（不随本探针变化，供归因）：前向调参只写 config 字典 "
          "risk/adaptive_controller.py:1104，策略实例在 init 时快照 "
          "strategies/grid_strategy/_grid_strategy.py:249 / strategies/scalping/_config.py:142 "
          "/ strategies/trend/_config.py:63；只有回滚路径热下发 "
          "risk/_adaptive_tuning_closed_loop.py:235。")


def section_b_closed_loop(day_lines) -> None:
    print("\n== B. 闭环自我评价能否为假 ==")
    for day, (lines, src) in day_lines.items():
        conf, _ = _scan(lines, r"\[CLOSED-LOOP\] Confirm")
        roll, _ = _scan(lines, r"\[CLOSED-LOOP\] Rollback")
        ns = [int(m.group(1)) for l in conf
              for m in [re.search(r"over (\d+) new trades", _clean(l))] if m]
        same = sum(1 for l in conf
                   if (m := re.search(r"win_rate ([\d.]+%) -> ([\d.]+%)", _clean(l)))
                   and m.group(1) == m.group(2))
        print(f"  {day} 扫描行数={len(lines)} 来源={src}")
        print(f"    Confirm={len(conf)} Rollback={len(roll)} "
              f"Confirm 的新成交样本数分布={dict(collections.Counter(ns))} "
              f"（调参前后胜率相同={same}/{len(conf)}）")
        for l in conf[:3]:
            print("    e.g.", _clean(l)[:170])
        # 前向调参日志的方向分布（收紧 vs 放宽）
        info, _ = _scan(lines, r"Auto-tune \w+: min_signal_quality [\d.]+ -> [\d.]+")
        up = dn = 0
        reasons = collections.Counter()
        for l in info:
            c = _clean(l)
            m = re.search(r"min_signal_quality ([\d.eE+-]+) -> ([\d.eE+-]+)", c)
            r = re.search(r"\(([^)]+)\)", c)
            if m:
                if float(m.group(2)) > float(m.group(1)):
                    up += 1
                else:
                    dn += 1
            if r:
                reasons[r.group(1)] += 1
        print(f"    Auto-tune 事件：收紧={up} 放宽={dn} 原因={dict(reasons)}")
        block, _ = _scan(lines, r"pending observation window")
        print(f"    被「未结算观察窗」挡住的调参尝试={len(block)} 条（同一账本内的观察窗阻塞态）")


def section_c_live_path(day_lines) -> None:
    print("\n== C. 唯一真正下发到实例的自适应路径 ==")
    for day, (lines, src) in day_lines.items():
        applied, scanned = _scan(lines, r"Adaptive strategy parameter applied")
        skipped, _ = _scan(lines, r"Signal-threshold relaxation skipped")
        rows = collections.Counter()
        for l in applied:
            c = _clean(l)
            g = lambda p, d="-": (re.search(p, c).group(1) if re.search(p, c) else d)
            rows[(g(r"strategy=(\S+)"), g(r"value=([\d.]+)"),
                  g(r"config_changed=(\S+)"), g(r"runtime_changed=(\S+)"),
                  g(r"reason=(\S+)"))] += 1
        reasons = collections.Counter(
            (re.search(r"reason=(\S+)", _clean(l)).group(1)
             if re.search(r"reason=(\S+)", _clean(l)) else "-") for l in skipped)
        print(f"  {day} 扫描行数={scanned}（来源={src}）")
        print(f"    已下发={len(applied)} 条 / 主动跳过放松={len(skipped)} 条 "
              f"跳过原因={dict(reasons)}")
        for k, v in rows.most_common(12):
            print(f"      x{v} strategy={k[0]} value={k[1]} config_changed={k[2]} "
                  f"runtime_changed={k[3]} reason={k[4]}")


def section_d_boost(day_lines) -> None:
    print("\n== D. 资金侧自适应动作（idle-cash boost 是否进下单量） ==")
    for day, (lines, src) in day_lines.items():
        sizing, scanned = _scan(lines, r"Unified sizing OK")
        vals = collections.Counter()
        for l in sizing:
            m = re.search(r"boost=([\d.]+)", _clean(l))
            if m:
                vals[m.group(1)] += 1
        pb, _ = _scan(lines, r"Position size boost")
        rst, _ = _scan(lines, r"Resetting idle cash")
        print(f"  {day} 扫描行数={scanned}（来源={src}）")
        print(f"    Unified sizing OK={len(sizing)} 条，boost 取值分布={dict(vals.most_common(8))}")
        print(f"    「Position size boost」日志={len(pb)} 条，「Resetting idle cash」={len(rst)} 条")
        for l in sizing[-2:]:
            print("      e.g.", _clean(l)[:180])
    snap = os.path.join(DATA, "capital_utilization_state.json")
    if os.path.exists(snap):
        s = json.loads(open(snap, encoding="utf-8").read().replace("\x00", ""))
        print("  快照 capital_utilization_state.json：",
              {k: s.get(k) for k in ("utilization_rate", "position_boost", "recommended_action",
                                     "equity_position_multiplier", "volatility_regime", "status")},
              f"signal_threshold_adaptation 条数={len(s.get('signal_threshold_adaptation') or {})}",
              f"mtime={datetime.fromtimestamp(os.path.getmtime(snap)).isoformat(timespec='seconds')}")


def section_e_noop_loops() -> None:
    print("\n== E. 恒空/恒中性的自适应字段（快照自证） ==")

    def peek(name, keys):
        p = os.path.join(DATA, name)
        if not os.path.exists(p):
            print(f"  {name}: 不存在（该环路从未产生落盘状态）")
            return
        try:
            d = json.loads(open(p, encoding="utf-8").read().replace("\x00", ""))
        except Exception as exc:
            print(f"  {name}: 解析失败 {exc}")
            return
        out = {}
        for k in keys:
            v = d.get(k, "<无此键>")
            out[k] = f"len={len(v)}" if isinstance(v, (dict, list)) else v
        print(f"  {name} {out} "
              f"mtime={datetime.fromtimestamp(os.path.getmtime(p)).isoformat(timespec='seconds')}")

    peek("grid_adaptive_state.json", ["position_multipliers", "frozen", "reduce_count", "symbols"])
    peek("adaptive_tp_sl_state.json", ["smoothed", "protection_state"])
    peek("capital_utilization_state.json", ["signal_threshold_adaptation"])

    p = os.path.join(DATA, "intelligent_agent_state.json")
    if os.path.exists(p):
        d = json.loads(open(p, encoding="utf-8").read().replace("\x00", ""))
        lp = d.get("learned_params") or {}
        # 只有 *_min_confidence_threshold 在生产有读回点（core/_agent_signal_checks.py:413）
        read_back = {k: v for k, v in lp.items() if k.endswith("min_confidence_threshold")}
        no_read = {k: v for k, v in lp.items() if k not in read_back}
        print(f"  learned_params 总数={len(lp)} 有读回点={len(read_back)} "
              f"无读回点（只写不读）={len(no_read)}")
        print(f"    有读回：{read_back}")
        print(f"    无读回：{no_read}")
        print(f"    last_learning_time={d.get('last_learning_time')} "
              f"learning_epoch={d.get('learning_epoch')} "
              f"high_risk_hours={d.get('high_risk_hours')}")
    hb = os.path.join(DATA, "heartbeat.json")
    if os.path.exists(hb):
        h = json.loads(open(hb, encoding="utf-8").read().replace("\x00", ""))
        print(f"  引擎心跳 pid={h.get('pid')} start={h.get('start_time')} "
              f"uptime={h.get('uptime_seconds')}")


def section_money() -> None:
    print("\n== 钱面对照（自适应作用的下游是否存在） ==")
    day = DAYS[-1]
    start_epoch = datetime.strptime(day, "%Y-%m-%d").timestamp()
    for name, q, args in (
        ("orders.db", "SELECT status,COUNT(*) FROM orders WHERE create_time>=? GROUP BY status",
         (start_epoch,)),
        ("trading.db trade_records",
         "SELECT COUNT(*) FROM trade_records WHERE substr(create_time,1,10)=?", (day,)),
    ):
        p = os.path.join(DATA, name.split()[0])
        if not os.path.exists(p):
            print(f"  {name}: 文件不存在")
            continue
        try:
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            rows = con.execute(q, args).fetchall()
            con.close()
            print(f"  {name} {day}: {rows}")
        except Exception as exc:
            print(f"  {name} 读取失败：{exc}")


def main() -> int:
    print(f"[自适应证伪探针] 读取时刻 {NOW.isoformat(timespec='seconds')}；"
          f"窗口日={DAYS}（最后一天为未闭合窗口，截止即本次读取时刻）")
    section_a_tuning_ledger()
    day_lines = {day: _read_day(day) for day in DAYS}
    section_b_closed_loop(day_lines)
    section_c_live_path(day_lines)
    section_d_boost(day_lines)
    section_e_noop_loops()
    section_money()
    print("\n[读取完毕] 只读探针：未写入任何文件、未发起任何外部请求、未调用交易所接口")
    return 0


if __name__ == "__main__":
    sys.exit(main())
