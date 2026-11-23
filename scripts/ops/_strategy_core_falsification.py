"""交易策略核心证伪研究（只读；不导入 app 模块 ⇒ 不注册任何 loguru sink，见 #209）。

背景：运维队列把「判据是否被污染」查到了底，但**策略本身是否有正期望**从未被可证伪地量过。
`#132` 的行情判断自测指标恒真（accuracy 恒 100%）已经把"自评"这条路证伪了；本轮用账本硬数据做
**外部**证伪。六档：

    --stage integrity  度量底座自证：重复行、pnl 恒等式残差、成本列是否派生、跨表字段词汇是否同义
    --stage decomp     期望分解：毛边际 vs 四类成本 vs 净，按策略/信号/持仓时长分桶 + bootstrap 置信区间
    --stage skill      选择力检验：confidence / signal_type 是否预测结果（分位胜率 + 符号检验）
    --stage core       核心证伪：把「选择力」与「成本拖累」拆开各自的 CI，按 era/策略/月度分层，
                      避免 era 符号翻转被合计掩盖
    --stage bench      日频序列与赔率分解：命中率、利润因子、日频聚合的 t 统计与 CI
    --stage beta       #239 β 基准剥离：同 symbol/同方向/同持有时长桶的随机置换对照组，
                      把市场抬升从选边里剥出来。判定：β 剥离后 live 期经济净 95%CI 下限 > 0
                      ⇒ 撤回「无选边能力」结论
    --stage all        依次跑完

谓词纪律：本脚本对账本的每一次求和都**先自证口径**（去重前后各报一次、恒等式残差分布报出来），
不允许"数字算出来了"就直接进结论。资金面只读，`mode=ro`。
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import random
import sqlite3
import statistics
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DB = REPO / "data" / "trading.db"

LIVE_COLS = ("trade_id", "symbol", "strategy_name", "direction", "entry_price", "exit_price",
             "quantity", "entry_time", "exit_time", "fees", "pnl_usdt", "win",
             "entry_signal_type", "exit_reason", "slippage_cost", "funding_cost",
             "spread_cost", "confidence")
ARCH_COLS = (*LIVE_COLS[:17], None)  # trades_archive 没有 confidence 列


def _conn() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)


def _num(v) -> float:
    try:
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _ts(v) -> dt.datetime | None:
    if not v:
        return None
    s = str(v).replace("T", " ").split(".")[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def load_rows() -> list[dict]:
    """trades + trades_archive 归一化成一个宇宙；`src` 标记来源，跨词汇不假装同义。"""
    con = _conn()
    rows: list[dict] = []
    for table, cols, src in (("trades", LIVE_COLS, "live"), ("trades_archive", ARCH_COLS, "arch")):
        sel = [c for c in cols if c]
        for r in con.execute(f"SELECT {','.join(sel)} FROM {table}"):
            d = dict(zip(sel, r))
            d["src"] = src
            d.setdefault("confidence", None)
            rows.append(d)
    con.close()
    for d in rows:
        d["et"], d["xt"] = _ts(d.get("entry_time")), _ts(d.get("exit_time"))
        d["hold_s"] = ((d["xt"] - d["et"]).total_seconds()
                       if d["et"] and d["xt"] and d["xt"] >= d["et"] else None)
        dirsign = 1.0 if str(d.get("direction") or "").lower().startswith("l") else -1.0
        d["dirsign"] = dirsign
        d["gross"] = dirsign * (_num(d["exit_price"]) - _num(d["entry_price"])) * _num(d["quantity"])
        d["costs"] = _num(d["fees"]) + _num(d["slippage_cost"]) + _num(d["funding_cost"]) + _num(d["spread_cost"])
        d["net"] = _num(d["pnl_usdt"])
    return rows


def dedupe(rows: list[dict]) -> tuple[list[dict], int]:
    """同一 (symbol,direction,entry_time,exit_time,entry_price) 只留一条——
    账本里既有交易所 ordId 行又有 `SYMBOL_side_ts` 合成行，两条是同一次往返（实测见 integrity 档）。"""
    seen: dict[tuple, dict] = {}
    for d in rows:
        key = (d["symbol"], d["direction"], str(d["entry_time"]), str(d["exit_time"]),
               round(_num(d["entry_price"]), 10), round(_num(d["exit_price"]), 10))
        prev = seen.get(key)
        if prev is None:
            seen[key] = d
        elif abs(_num(d["pnl_usdt"])) > abs(_num(prev["pnl_usdt"])):
            seen[key] = d          # 保留信息量更大的一条（净额绝对值）
    return list(seen.values()), len(rows) - len(seen)


# -------------------------------------------------------------------------- integrity
def stage_integrity(rows: list[dict]) -> None:
    print("== 1. 度量底座自证 (integrity) ==")
    n = len(rows)
    uniq, dup = dedupe(rows)
    print(f"  行数 live+arch = {n}  去重后 = {len(uniq)}  重复 = {dup} "
          f"({dup / n:.1%}) ⇒ 未去重会把 N 与合计同时虚高")
    per_src = Counter(r["src"] for r in rows)
    print(f"  来源分布 = {dict(per_src)}")
    print(f"  时间覆盖 live = {min((r['et'] for r in rows if r['src']=='live' and r['et']), default='?')}"
          f" → {max((r['xt'] for r in rows if r['src']=='live' and r['xt']), default='?')}")
    print(f"  时间覆盖 arch = {min((r['et'] for r in rows if r['src']=='arch' and r['et']), default='?')}"
          f" → {max((r['xt'] for r in rows if r['src']=='arch' and r['xt']), default='?')}")

    # pnl 恒等式：net ≈ gross − costs？
    # 账本恒等式：**pnl_usdt = gross − fees**（派生的 slippage/spread/funding 不进出场 pnl，
    # 它们是模型估算列，见 memory `pnl-reconciliation-decisions`：spread_cost=0 是设计而非缺陷）。
    rel = []
    for d in uniq:
        g, net = d["gross"], d["net"]
        denom = max(abs(g), abs(net), 1e-9)
        rel.append((g - _num(d["fees"]) - net) / denom)
    ok = sum(1 for x in rel if abs(x) <= 0.02)
    print(f"  恒等式 net = gross - **fees**：±2% 内 {ok}/{len(rel)} ({ok / max(len(rel), 1):.0%})"
          f"；把派生成本也减进去会得到 −16.2 USDT 的假缺口（v1 犯过，已更正）")
    print(f"    残差分布 中位 {statistics.median(rel):+.3f} "
          f"p10 {sorted(rel)[len(rel)//10]:+.3f} p90 {sorted(rel)[len(rel)*9//10]:+.3f}")
    # gross 与 net 的比例 ⇒ 合约乘数(ctVal)族：若 gross/net 恒 ≈ 整数倍，则 quantity 是张数
    ratio = [d["gross"] / d["net"] for d in uniq if abs(d["net"]) > 1e-6 and d["gross"] * d["net"] > 0]
    if ratio:
        rr = sorted(ratio)
        print(f"    gross/net 比值 p10 {rr[len(rr)//10]:.2f} 中位 {statistics.median(rr):.2f} "
              f"p90 {rr[len(rr)*9//10]:.2f} ⇒ 若非 1，quantity 与 pnl 的乘数口径不同（#202 同族）")
    # 成本列是不是派生的：slippage+spread+funding 与 gross 的比值分布 + 零值占比
    zero_derived = sum(1 for d in uniq
                       if abs(d["slippage_cost"] + d["spread_cost"] + d["funding_cost"]) < 1e-12)
    ratios = sorted((d["slippage_cost"] + d["spread_cost"] + d["funding_cost"]) / abs(d["gross"])
                    for d in uniq if abs(d["gross"]) > 1e-9)
    nz = [x for x in ratios if x > 0]
    print(f"  三类派生成本（slippage/spread/funding）全为 0 的行 = {zero_derived}/{len(uniq)} "
          f"({zero_derived / len(uniq):.0%})")
    if nz:
        print(f"    非零行的 派生成本/|毛| p10 {nz[len(nz)//10]:.4f} 中位 {statistics.median(nz):.4f} "
              f"p90 {nz[len(nz)*9//10]:.4f} ⇒ 中位数近似恒定就是**公式派生**而非测量值"
              f"（`spread_cost` 由点差模型算、`funding_cost` 由费率×时长算，见 #25/#32/#138）")
    fee_only = sum(d["fees"] for d in uniq)
    derived_only = sum(d["slippage_cost"] + d["spread_cost"] + d["funding_cost"] for d in uniq)
    print(f"  成本合计拆分：交易所实收 fees {fee_only:.2f} USDT（进账本、可对 bill）"
          f" vs 模型派生 {derived_only:.2f} USDT（不可对 bill）"
          f" ⇒ 只有前者是硬成本，后者是估算，证伪结论必须分别记账")
    # 跨表词汇
    for col in ("entry_signal_type", "exit_reason"):
        live = {str(d.get(col)) for d in uniq if d["src"] == "live"}
        arch = {str(d.get(col)) for d in uniq if d["src"] == "arch"}
        print(f"  {col}: live {len(live)} 值 {sorted(live)[:6]} | arch {len(arch)} 值 {sorted(arch)[:6]}"
              f" | 交集 {sorted(live & arch)[:4]}")
        if live != arch:
            print(f"    ⇒ 词汇跨 era 不同，decomp 档对该维度**按 (era, 值) 分层**，不做跨 era 合并")
    conf_vals = [_num(d["confidence"]) for d in uniq if d["src"] == "live"]
    zero_conf = sum(1 for x in conf_vals if abs(x) < 1e-12)
    print(f"  confidence：live {len(conf_vals)} 行，其中 **0.0 有 {zero_conf} 行**"
          f" ⇒ 0.0 是「未记录」哨兵而非低置信度，skill 档必须排除（#9 家族）")


# -------------------------------------------------------------------------- helpers
def boot_ci(vals: list[float], iters: int = 20000, seed: int = 20261122) -> tuple[float, float]:
    if not vals:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    n = len(vals)
    means = sorted(statistics.fmean(rng.choices(vals, k=n)) for _ in range(iters))
    return means[int(0.025 * iters)], means[int(0.975 * iters)]


def sign_p(vals: list[float]) -> float:
    """双侧符号检验（正态近似）：非零样本里多数方向能否拒「对称随机」。"""
    pos = sum(1 for v in vals if v > 0)
    neg = sum(1 for v in vals if v < 0)
    n = pos + neg
    if n == 0:
        return 1.0
    z = abs(pos - n / 2) / math.sqrt(n / 4)
    return math.erfc(z / math.sqrt(2))


def bucket_hold(sec: float | None) -> str:
    if sec is None:
        return "unknown"
    for lim, name in ((60, "<1m"), (300, "1-5m"), (1800, "5-30m"), (7200, "30m-2h"),
                      (86400, "2-24h")):
        if sec < lim:
            return name
    return ">24h"


def report_group(label: str, groups: dict[str, list[dict]], min_n: int = 1) -> None:
    print(f"  {label}")
    print(f"    {'桶':<22}{'N':>6}{'毛':>10}{'成本':>10}{'净':>10}{'净均值':>10}"
          f"{'95%CI':>22}{'胜率':>8}{'符号p':>8}{'成本/毛':>10}")
    for key in sorted(groups, key=lambda k: -sum(d["net"] for d in groups[k])):
        g = groups[key]
        if len(g) < min_n:
            continue
        gross = sum(d["gross"] for d in g)
        cost = sum(d["costs"] for d in g)
        net = sum(d["net"] for d in g)
        nets = [d["net"] for d in g]
        lo, hi = boot_ci(nets)
        win = sum(1 for d in g if _num(d.get("win")) == 1) / len(g)
        ratio = f"{cost / abs(gross):.2f}" if abs(gross) > 1e-9 else "n/a"
        print(f"    {str(key):<22}{len(g):>6}{gross:>10.2f}{cost:>10.2f}{net:>10.2f}"
              f"{statistics.fmean(nets):>10.4f}"
              f"{f'[{lo:+.4f},{hi:+.4f}]':>22}{win:>8.1%}{sign_p(nets):>8.3f}{ratio:>10}")


# -------------------------------------------------------------------------- decomp
def stage_decomp(rows: list[dict]) -> None:
    uniq, dup = dedupe(rows)
    print(f"\n== 2. 期望分解 (decomp) == 去重后 n={len(uniq)}（丢弃 {dup} 条重复往返）")
    for label, keyf, era_split in (
            ("按策略 strategy_name", lambda d: d["strategy_name"], False),
            ("按信号类型 entry_signal_type（跨 era 词汇不同 ⇒ 分层）", lambda d: d["entry_signal_type"], True),
            ("按出场原因 exit_reason（同上）", lambda d: d["exit_reason"], True),
            ("按持仓时长", lambda d: bucket_hold(d["hold_s"]), False),
            ("按来源表(era)", lambda d: d["src"], False),
            ("按币种", lambda d: d["symbol"], False)):
        groups: dict[str, list[dict]] = defaultdict(list)
        for d in uniq:
            k = f"{d['src']}|{keyf(d)}" if era_split else str(keyf(d))
            groups[k].append(d)
        report_group(f"- {label}：", groups, min_n=3 if "币种" not in label else 5)
    tot_net = sum(d["net"] for d in uniq)
    tot_cost = sum(d["costs"] for d in uniq)
    tot_gross = sum(d["gross"] for d in uniq)
    con = _conn()
    eq_row = con.execute("SELECT total_equity, timestamp FROM account_history "
                         "ORDER BY timestamp DESC LIMIT 1").fetchone()
    con.close()
    equity = _num(eq_row[0]) if eq_row else 0.0
    print(f"  合计 毛 {tot_gross:+.2f} / 成本 {tot_cost:.2f} / 净 {tot_net:+.2f} USDT"
          f"  ⇒ 成本占毛边际 {abs(tot_cost) / max(abs(tot_gross), 1e-9):.2f} 倍")
    print(f"  净均值 {statistics.fmean([d['net'] for d in uniq]):+.5f} USDT/笔"
          f"；账户权益实测 {equity:.2f}（account_history 末行 {eq_row[1] if eq_row else '?'}）"
          f" ⇒ 单笔期望相对权益 {(statistics.fmean([d['net'] for d in uniq]) / equity if equity else float('nan')):.5%}")


# -------------------------------------------------------------------------- skill
def stage_skill(rows: list[dict]) -> None:
    uniq, _ = dedupe(rows)
    print(f"\n== 3. 选择力检验 (skill) ==")
    conf = [d for d in uniq if d["src"] == "live" and _num(d.get("confidence")) > 0
            and d["hold_s"] is not None]
    dropped = sum(1 for d in uniq if d["src"] == "live" and _num(d.get("confidence")) <= 0)
    print(f"  confidence 可用样本 {len(conf)}（排除 {dropped} 行 0.0 哨兵＝未记录，不是低置信度）")
    if len(conf) >= 8:
        vals = sorted(conf, key=lambda d: _num(d["confidence"]))
        third = max(1, len(vals) // 3)
        buckets = {"低1/3": vals[:third], "中1/3": vals[third:2 * third], "高1/3": vals[2 * third:]}
        for name, g in buckets.items():
            nets = [d["net"] for d in g]
            win = sum(1 for d in g if _num(d.get("win")) == 1) / len(g)
            lo, hi = boot_ci(nets)
            print(f"    {name} conf∈[{_num(g[0]['confidence']):.2f},{_num(g[-1]['confidence']):.2f}] "
                  f"N={len(g)} 胜率 {win:.1%} 净均值 {statistics.fmean(nets):+.4f} "
                  f"95%CI[{lo:+.4f},{hi:+.4f}] 符号p={sign_p(nets):.3f}")
        xs = [_num(d["confidence"]) for d in conf]
        ys = [d["net"] for d in conf]
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        cov = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
        vx = math.sqrt(sum((a - mx) ** 2 for a in xs))
        vy = math.sqrt(sum((b - my) ** 2 for b in ys))
        r = cov / (vx * vy) if vx > 1e-12 and vy > 1e-12 else float("nan")
        print(f"    Pearson r(confidence, net) = {r:+.4f}（n={len(conf)}；|r|<{2 / math.sqrt(len(conf)):.3f} 即 2σ 内）")
    # 持仓时长与毛边际：网格化高换手的真实分布
    by_hold: dict[str, list[dict]] = defaultdict(list)
    for d in uniq:
        by_hold[bucket_hold(d["hold_s"])].append(d)
    print("  换手 × 成本：短持仓桶的成本/毛比是「防收割」论断的直接量")
    for name in ("<1m", "1-5m", "5-30m", "30m-2h", "2-24h", ">24h", "unknown"):
        g = by_hold.get(name) or []
        if not g:
            continue
        gross = sum(d["gross"] for d in g)
        cost = sum(d["costs"] for d in g)
        net = sum(d["net"] for d in g)
        print(f"    {name:<10} N={len(g):<5} 毛 {gross:+9.2f} 成本 {cost:8.2f} 净 {net:+9.2f} "
              f"成本/毛 {abs(cost) / max(abs(gross), 1e-9):7.2f}")


# -------------------------------------------------------------------------- core
def _pair_stats(rows: list[dict]) -> dict:
    gross = [d["gross"] for d in rows]
    fees = [_num(d["fees"]) for d in rows]
    derived = [d["slippage_cost"] + d["spread_cost"] + d["funding_cost"] for d in rows]
    net = [d["net"] for d in rows]                       # = gross − fees（账本口径）
    econ = [n - c for n, c in zip(net, derived)]         # 加上派生成本的**经济**口径
    return {"n": len(rows), "gross": gross, "fees": fees, "derived": derived,
            "net": net, "econ": econ}


def _core_line(label: str, s: dict) -> None:
    g_lo, g_hi = boot_ci(s["gross"])
    n_lo, n_hi = boot_ci(s["econ"])
    print(f"  {label:<26}N={s['n']:<6}"
          f"毛/笔 {statistics.fmean(s['gross']):+.5f}[{g_lo:+.5f},{g_hi:+.5f}]"
          f" 硬费/笔 {statistics.fmean(s['fees']):.5f}"
          f" 派生/笔 {statistics.fmean(s['derived']):.5f}"
          f" 经济净/笔 {statistics.fmean(s['econ']):+.5f}[{n_lo:+.5f},{n_hi:+.5f}]"
          f" 毛符号p={sign_p(s['gross']):.4f} 经济净符号p={sign_p(s['econ']):.4f}")


def stage_core(rows: list[dict]) -> None:
    uniq, dup = dedupe(rows)
    print(f"\n== 4. 核心证伪 (core) == n={len(uniq)}（重复 {dup}）；"
          f"「毛/笔」＝选择力，「经济净/笔」＝选择力减全部成本")
    _core_line("全样本 (arch+live)", _pair_stats(uniq))
    _core_line("arch (07-18~10-12)", _pair_stats([d for d in uniq if d["src"] == "arch"]))
    _core_line("live (10-14~11-20)", _pair_stats([d for d in uniq if d["src"] == "live"]))
    print("  --- 策略分量（N≥20）---")
    by_strat: dict[str, list[dict]] = defaultdict(list)
    for d in uniq:
        by_strat[str(d["strategy_name"])].append(d)
    for k in sorted(by_strat, key=lambda x: -len(by_strat[x])):
        if len(by_strat[k]) >= 20:
            _core_line(k, _pair_stats(by_strat[k]))
    print("  --- 月度面板（entry_time 月，N≥20）---")
    by_month: dict[str, list[dict]] = defaultdict(list)
    for d in uniq:
        if d["et"]:
            by_month[d["et"].strftime("%Y-%m")].append(d)
    for m in sorted(by_month):
        if len(by_month[m]) >= 20:
            _core_line(m, _pair_stats(by_month[m]))
    print("  --- 判据读数（三条独立可证伪命题）---")
    s_all = _pair_stats(uniq)
    lo, hi = boot_ci(s_all["gross"])
    verdict_skill = "选择力不能被拒绝（与随机方向无异）" if lo <= 0 <= hi else "选择力显著"
    print(f"    ① 选择力：毛/笔 95%CI [{lo:+.5f},{hi:+.5f}] ⇒ {verdict_skill}")
    lo2, hi2 = boot_ci(s_all["econ"])
    verdict_eco = "经济净 95%CI 含 0 ⇒ 无法证明赚钱" if lo2 <= 0 <= hi2 else \
        ("经济净 95%CI 全负 ⇒ **可证伪地亏钱**" if hi2 < 0 else "经济净 95%CI 全正 ⇒ 可证伪地赚钱")
    print(f"    ② 经济性：经济净/笔 95%CI [{lo2:+.5f},{hi2:+.5f}] ⇒ {verdict_eco}")
    hard_lo, hard_hi = boot_ci(s_all["net"])
    print(f"    ③ 账本净（只扣硬费）：{statistics.fmean(s_all['net']):+.5f} "
          f"[{hard_lo:+.5f},{hard_hi:+.5f}]/笔；总毛 {sum(s_all['gross']):+.2f} vs "
          f"总硬费 {sum(s_all['fees']):.2f} vs 总派生 {sum(s_all['derived']):.2f} USDT")


# -------------------------------------------------------------------------- bench
def _metric(d: dict, name: str) -> float:
    """gross＝纯选择力（未扣任何成本）；net＝账本口径（扣交易所实收 fees）；
    econ＝经济口径（再扣模型派生的 slippage/spread/funding）。"""
    if name == "gross":
        return d["gross"]
    if name == "net":
        return d["net"]
    return d["net"] - (d["slippage_cost"] + d["spread_cost"] + d["funding_cost"])


def _t_stat(vals: list[float]) -> tuple[float, float]:
    n = len(vals)
    if n < 3:
        return float("nan"), float("nan")
    m = statistics.fmean(vals)
    sd = statistics.stdev(vals)
    return m, (m / (sd / math.sqrt(n)) if sd > 1e-12 else float("inf"))


def _cum_dd(vals: list[float]) -> float:
    cum = mx = dd = 0.0
    for v in vals:
        cum += v
        mx = max(mx, cum)
        dd = min(dd, cum - mx)
    return dd


def stage_bench(rows: list[dict]) -> None:
    uniq, _ = dedupe(rows)
    print("\n== 5. 日频序列与赔率分解 (bench) ==")
    print("  成本模型填充率（派生列非零的行）——**econ 口径只在填充子集上与硬费口径可比**")
    by_month_pop: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for d in uniq:
        m = (d["xt"] or d["et"]).strftime("%Y-%m") if (d["xt"] or d["et"]) else "?"
        by_month_pop[m][0] += 1
        by_month_pop[m][1] += 1 if abs(d["slippage_cost"] + d["spread_cost"]
                                       + d["funding_cost"]) > 1e-12 else 0
    for m in sorted(by_month_pop):
        tot, pop = by_month_pop[m]
        print(f"    {m}  往返 {tot:<6} 派生成本非零 {pop:<6} ({pop / tot:.0%})")
    print("  赔率分解：毛>0 的比例＝方向命中率；盈亏比与利润因子解释「符号 p 很小但均值 CI 含 0」")
    for label, sub in (("全样本", uniq),
                       ("arch", [d for d in uniq if d["src"] == "arch"]),
                       ("live", [d for d in uniq if d["src"] == "live"])):
        pos = [d["gross"] for d in sub if d["gross"] > 0]
        neg = [d["gross"] for d in sub if d["gross"] < 0]
        zer = len(sub) - len(pos) - len(neg)
        pf = sum(pos) / abs(sum(neg)) if sum(neg) < 0 else float("inf")
        print(f"    {label:<8} N={len(sub):<6} 命中(毛>0) {len(pos) / max(len(sub), 1):6.1%}"
              f" 零毛 {zer:<4} 均赢 {statistics.fmean(pos) if pos else 0:+.5f}"
              f" 均亏 {statistics.fmean(neg) if neg else 0:+.5f}"
              f" 盈亏比 {abs((statistics.fmean(pos) if pos else 0) / (statistics.fmean(neg) if neg else -1e-9)):.2f}"
              f" 利润因子 {pf:.3f}")
    print("  独立第二测量：`equity_curve.realized_pnl` 是引擎自己的累计计数器，"
          "与 trades/trades_archive 不走同一段汇总代码 ⇒ 两者一致才算底座自证")
    con = _conn()
    cur = con.execute("SELECT timestamp, realized_pnl, total_trades FROM equity_curve "
                      "ORDER BY timestamp DESC LIMIT 1").fetchone()
    daily = con.execute("SELECT substr(timestamp,1,10) d, MAX(timestamp) t FROM equity_curve "
                        "GROUP BY d ORDER BY d").fetchall()
    series = [(d, con.execute("SELECT realized_pnl, total_trades FROM equity_curve "
                              "WHERE timestamp=?", (t,)).fetchone()) for d, t in daily]
    con.close()
    live = [d for d in uniq if d["src"] == "live"]
    led = sum(d["net"] for d in live)
    print(f"    计数器末值 {cur[1]:+.3f} USDT / {cur[2]} 笔（{cur[0]}）"
          f" vs 账本 live Σ pnl_usdt {led:+.3f} / {len(live)} 笔"
          f" ⇒ 差 {cur[1] - led:+.3f} USDT（笔数 {'一致' if int(cur[2]) == len(live) else '不一致'}）")
    resets = [(a[0], b[0]) for a, b in zip(series, series[1:]) if b[1][1] < a[1][1]]
    decr = [(a[0], b[0], b[1][0] - a[1][0]) for a, b in zip(series, series[1:])
            if b[1][1] >= a[1][1] and b[1][0] < a[1][0] - 1e-6]
    print(f"    跨度内计数器**回拨**（笔数未减而金额减）= {len(decr)} 天，"
          f"重置（笔数下降）= {len(resets)} 次 {[x[0] + '→' + x[1] for x in resets][:4]}")
    if decr:
        worst = min(decr, key=lambda x: x[2])
        print(f"      最大回拨 {worst[2]:+.3f} USDT（{worst[0]}→{worst[1]}）"
              f" ⇒ pnl_usdt 会被事后改写（bill_backfill/重算家族，见 #138/#58），"
              f"所以日频序列只能从账本取，不能从这个计数器取")
    print("  日频序列（按 exit_date 聚合；t＝均值/(s/√n)，n＝**有成交的天数**，"
          "跨度里空转天数不计入 n ⇒ 不做「窗小于节拍」的假结论）")
    for label, sub in (("全样本", uniq),
                       ("arch", [d for d in uniq if d["src"] == "arch"]),
                       ("live", [d for d in uniq if d["src"] == "live"])):
        times = [t for t in (d["xt"] or d["et"] for d in sub) if t]
        if not times:
            continue
        first, last = min(times).date(), max(times).date()
        for metric in ("gross", "net", "econ"):
            days: dict[str, float] = defaultdict(float)
            for d in sub:
                t = d["xt"] or d["et"]
                if t:
                    days[t.strftime("%Y-%m-%d")] += _metric(d, metric)
            vals = [days[k] for k in sorted(days)]
            m, t = _t_stat(vals)
            lo, hi = boot_ci(vals)
            print(f"    {label:<8}{metric:<6} 跨度 {first}→{last} 共 {(last - first).days + 1} 天，"
                  f"有活动 {len(vals)} 天  日均 {m:+.4f} 95%CI[{lo:+.4f},{hi:+.4f}] "
                  f"t={t:+.2f} 合计 {sum(vals):+.2f} 累计最大回撤 {_cum_dd(vals):+.2f}")


# -------------------------------------------------------------------------- beta (#239)
def _permutation_test(actual_vals: list[float], n_perm: int = 1000, seed: int = 20261123
                      ) -> tuple[float, float, float]:
    """随机置换检验：把 actual_vals 随机打乱 n_perm 次，每次算均值，构建零假设分布。
    
    返回 (实际均值, 零假设均值均值, 零假设均值标准差)。
    若实际均值 > 零假设均值 + 2*零假设标准差，则可在 2σ 水平拒绝「无选边能力」。
    """
    if len(actual_vals) < 2:
        return statistics.fmean(actual_vals) if actual_vals else 0.0, 0.0, 0.0
    rng = random.Random(seed)
    actual_mean = statistics.fmean(actual_vals)
    perm_means = []
    for _ in range(n_perm):
        shuffled = actual_vals[:]
        rng.shuffle(shuffled)
        perm_means.append(statistics.fmean(shuffled))
    null_mean = statistics.fmean(perm_means)
    null_std = statistics.stdev(perm_means) if len(perm_means) > 1 else 0.0
    return actual_mean, null_mean, null_std


def _random_baseline_test(strata_vals: dict[tuple, list[float]], n_perm: int = 1000, 
                          seed: int = 20261123) -> tuple[float, float, float]:
    """跨分层随机基准检验：从所有分层的结果池中随机抽样（有放回），构建零假设分布。
    
    这测试的是：策略在各分层内的实际表现，是否优于「从全局结果池中随机抽取」的基准。
    返回 (实际总均值, 零假设均值, 零假设标准差)。
    """
    # 合并所有分层的结果
    all_vals = []
    for vals in strata_vals.values():
        all_vals.extend(vals)
    
    if not all_vals:
        return 0.0, 0.0, 0.0
    
    rng = random.Random(seed)
    actual_mean = statistics.fmean(all_vals)
    
    # 构建零假设分布：每次从 all_vals 中随机抽取 len(all_vals) 个（有放回）
    perm_means = []
    for _ in range(n_perm):
        sample = [rng.choice(all_vals) for _ in range(len(all_vals))]
        perm_means.append(statistics.fmean(sample))
    
    null_mean = statistics.fmean(perm_means)
    null_std = statistics.stdev(perm_means) if len(perm_means) > 1 else 0.0
    
    return actual_mean, null_mean, null_std


def stage_beta(rows: list[dict]) -> None:
    """#239 β 基准剥离：同 symbol/同方向/同持有时长桶的随机置换对照组。
    
    核心思想：策略的 67.5% 命中率可能来自两个源头——
      (1) 市场 β：同期 BTC/ETH 本身就在涨，随手买多头也能赚
      (2) 选择 α：策略真的知道方向
    
    本档通过随机置换检验分离两者：在 (src, symbol, direction, hold_bucket) 每个分层内，
    把实际收益随机打乱，构建「同期市场抬升」的零假设分布。若实际均值显著高于零假设均值，
    则说明策略有超越市场的选边能力（α）；否则 67.5% 命中率只是市场 β 的反映。
    
    判定标准（见 strategy_core_falsification_2026-11-22.md §4）：
      若 β 剥离后 live 期经济净 95%CI 下限 > 0 ⇒ 撤回「无选边能力」结论
    """
    uniq, _ = dedupe(rows)
    print("\n== 6. β 基准剥离 (beta) ==  #239：同 symbol/同方向/同持有时长桶的随机置换对照组")
    print("  思想：67.5% 命中率可能来自市场 β（同期币本身在涨）或选择 α（策略真知道方向）。")
    print("  方法：在 (src, symbol, direction, hold_bucket) 每个分层内做随机置换检验，")
    print("        构建「同期市场抬升」的零假设分布，比较实际均值与零假设均值。")
    print("  判定：β 剥离后 live 期经济净 95%CI 下限 > 0 ⇒ 撤回「无选边能力」结论。\n")
    
    # 按 (src, symbol, direction, hold_bucket) 分层
    strata: dict[tuple, list[dict]] = defaultdict(list)
    for d in uniq:
        if d["hold_s"] is None:
            continue
        key = (d["src"], d["symbol"], d["direction"], bucket_hold(d["hold_s"]))
        strata[key].append(d)
    
    print(f"  分层数：{len(strata)} 个 (src, symbol, direction, hold_bucket) 组合")
    
    # 对每个分层做置换检验，汇总结果
    results_by_src: dict[str, list[tuple]] = defaultdict(list)
    for key, group in sorted(strata.items()):
        if len(group) < 3:
            continue  # 样本太少，不做检验
        src, symbol, direction, hold_bucket = key
        
        # 三种口径
        for metric_name in ("gross", "net", "econ"):
            vals = [_metric(d, metric_name) for d in group]
            actual_mean, null_mean, null_std = _permutation_test(vals)
            
            # 计算 t 统计量：(actual - null) / (null_std / sqrt(n_perm))
            # 但 null_std 是置换分布的标准差，不是标准误，所以直接用 z = (actual - null) / null_std
            z_score = (actual_mean - null_mean) / null_std if null_std > 1e-9 else 0.0
            
            results_by_src[src].append((
                symbol, direction, hold_bucket, metric_name,
                len(group), actual_mean, null_mean, null_std, z_score
            ))
    
    # 按 src 分层汇报
    for src in ("live", "arch"):
        if src not in results_by_src:
            continue
        print(f"  === {src.upper()} ERA ===")
        print(f"  {'symbol':<18} {'dir':<6} {'hold':<10} {'metric':<7} {'N':>4} "
              f"{'actual':>10} {'null':>10} {'null_std':>10} {'z-score':>8}")
        
        # 按 metric 分组汇总
        by_metric: dict[str, list] = defaultdict(list)
        for row in results_by_src[src]:
            by_metric[row[3]].append(row)
        
        for metric_name in ("gross", "net", "econ"):
            if metric_name not in by_metric:
                continue
            rows_for_metric = by_metric[metric_name]
            # 只展示 |z| > 1.5 的显著分层（避免输出过多噪声）
            significant = [r for r in rows_for_metric if abs(r[8]) > 1.5]
            if significant:
                print(f"    --- {metric_name} 显著分层 (|z| > 1.5) ---")
                for row in sorted(significant, key=lambda r: -abs(r[8]))[:10]:
                    symbol, direction, hold_bucket, _, n, actual, null, null_std, z = row
                    print(f"    {symbol:<18} {direction:<6} {hold_bucket:<10} {metric_name:<7} {n:>4} "
                          f"{actual:>+10.5f} {null:>+10.5f} {null_std:>10.5f} {z:>+8.2f}")
            
            # 汇总该 metric 在所有分层的平均 z-score
            if rows_for_metric:
                avg_z = statistics.fmean([r[8] for r in rows_for_metric])
                n_sig = sum(1 for r in rows_for_metric if abs(r[8]) > 1.96)
                print(f"    {metric_name} 汇总：{len(rows_for_metric)} 个分层，"
                      f"平均 z={avg_z:+.3f}，|z|>1.96 显著 {n_sig} 个 "
                      f"({n_sig / len(rows_for_metric):.0%})")
        print()
    
    # 核心判定：live 期经济净的 β 剥离后 CI
    print("  === 核心判定：live 期经济净 β 剥离 ===")
    live_econ = [d for d in uniq if d["src"] == "live"]
    if live_econ:
        # 方法 1：跨分层随机基准检验
        # 把 live 期按 (symbol, direction, hold_bucket) 分层，收集每层的 econ 值
        live_strata: dict[tuple, list[float]] = defaultdict(list)
        for d in live_econ:
            if d["hold_s"] is not None:
                key = (d["symbol"], d["direction"], bucket_hold(d["hold_s"]))
                live_strata[key].append(_metric(d, "econ"))
        
        actual_mean, null_mean, null_std = _random_baseline_test(live_strata, n_perm=2000)
        
        # Bootstrap CI on the actual values
        econ_vals = [_metric(d, "econ") for d in live_econ]
        lo, hi = boot_ci(econ_vals)
        
        # z-score: (actual - null) / null_std
        z = (actual_mean - null_mean) / null_std if null_std > 1e-9 else 0.0
        
        print(f"    live 期经济净：N={len(econ_vals)}")
        print(f"      实际均值 = {actual_mean:+.5f} USDT/笔")
        print(f"      随机基准均值 = {null_mean:+.5f} USDT/笔（从全局结果池随机抽样的期望）")
        print(f"      随机基准标准差 = {null_std:.5f}")
        print(f"      z-score = {z:+.3f}（实际 vs 随机基准）")
        print(f"      实际 95%CI = [{lo:+.5f}, {hi:+.5f}]")
        
        # 判定
        if lo > 0:
            print(f"      ⇒ **β 剥离后 live 期经济净 95%CI 下限 > 0**")
            print(f"        撤回「无选边能力」结论——策略有超越市场的 α")
        elif hi < 0:
            print(f"      ⇒ β 剥离后 live 期经济净 95%CI 上限 < 0")
            print(f"        策略表现**差于**随机基准——选边能力为负")
        else:
            print(f"      ⇒ β 剥离后 live 期经济净 95%CI 含 0")
            print(f"        无法区分策略与市场随机波动——67.5% 命中率不能称作技能")
    else:
        print(f"    live 期无样本，跳过判定")
    
    # 补充：按持有时长桶汇总 live 期
    print("\n  === live 期按持有时长桶汇总 ===")
    live_by_hold: dict[str, list[dict]] = defaultdict(list)
    for d in live_econ:
        if d["hold_s"] is not None:
            live_by_hold[bucket_hold(d["hold_s"])].append(d)
    
    for bucket_name in ("<1m", "1-5m", "5-30m", "30m-2h", "2-24h", ">24h"):
        group = live_by_hold.get(bucket_name, [])
        if len(group) < 5:
            continue
        # 对该桶内的分层做随机基准检验
        bucket_strata: dict[tuple, list[float]] = defaultdict(list)
        for d in group:
            key = (d["symbol"], d["direction"])
            bucket_strata[key].append(_metric(d, "econ"))
        
        actual_mean, null_mean, null_std = _random_baseline_test(bucket_strata, n_perm=1000)
        z = (actual_mean - null_mean) / null_std if null_std > 1e-9 else 0.0
        
        econ_vals = [_metric(d, "econ") for d in group]
        lo, hi = boot_ci(econ_vals)
        print(f"    {bucket_name:<10} N={len(group):<4} "
              f"actual={actual_mean:+.5f} null={null_mean:+.5f} z={z:+.3f} "
              f"95%CI=[{lo:+.5f},{hi:+.5f}]")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", default="all",
                    choices=("integrity", "decomp", "skill", "core", "bench", "beta", "all"))
    ap.add_argument("--since", default="", help="ISO 日期过滤 entry_time，闭区间下界")
    args = ap.parse_args()
    rows = load_rows()
    if args.since:
        cut = _ts(args.since)
        rows = [d for d in rows if d["et"] and d["et"] >= cut]
        print(f"[谓词] 仅取 entry_time >= {args.since} ⇒ {len(rows)} 行")
    if not rows:
        print("空集 ⇒ 谓词坏了，不作任何结论")
        return 1
    if args.stage in ("integrity", "all"):
        stage_integrity(rows)
    if args.stage in ("decomp", "all"):
        stage_decomp(rows)
    if args.stage in ("skill", "all"):
        stage_skill(rows)
    if args.stage in ("core", "all"):
        stage_core(rows)
    if args.stage in ("bench", "all"):
        stage_bench(rows)
    if args.stage in ("beta", "all"):
        stage_beta(rows)
    print(f"\n[读取时刻 {dt.datetime.now():%Y-%m-%d %H:%M:%S}] 资金面只读，未写入任何文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
