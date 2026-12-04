"""纸面运行总结：FIFO 回合、成本比、bootstrap CI 与晋级判据。

晋级判据（与用户既定口径一致）：
- 样本量 >= min_round_trips（默认 100），否则 INSUFFICIENT；
- 每回合净利均值 95% bootstrap CI 下界 > 0（CI 不跨 0）；
- 净利/成本比 > 1（net_total / fees_total > 1，成本=fees）；
- 另附 max drawdown 与最终权益，供人工复核 1–2 周窗口。
"""
from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

from .state import iter_jsonl


@dataclass
class _Lot:
    qty: float          # 带符号
    px: float
    fee_per_unit: float
    ts: float
    strategy: str = ""


@dataclass
class Trip:
    symbol: str
    strategy: str
    direction: int
    qty: float
    gross: float
    fees: float
    net: float
    open_ts: float
    close_ts: float


@dataclass
class Report:
    fills: int
    round_trips: int
    gross_total: float
    fees_total: float
    net_total: float
    mean_net: float
    ci_low: float
    ci_high: float
    win_rate: float
    gross_to_cost: float
    net_to_cost: float
    final_equity: float
    start_equity: float
    max_drawdown: float
    per_strategy: Dict[str, Dict[str, float]] = field(default_factory=dict)
    verdict: str = "INSUFFICIENT"
    notes: List[str] = field(default_factory=list)


def _collect_fills(journal_path: Path) -> Tuple[List[dict], List[dict]]:
    fills: List[dict] = []
    ticks: List[dict] = []
    for rec in iter_jsonl(journal_path):
        if rec.get("type") == "fill" and isinstance(rec.get("fill"), dict):
            fills.append(rec["fill"])
        elif rec.get("type") == "tick":
            ticks.append(rec)
    fills.sort(key=lambda f: f.get("ts", 0))
    return fills, ticks


def _round_trips(fills: List[dict]) -> List[Trip]:
    """按标的（而非按策略）做 FIFO，与 broker 的净额账一致。

    回合归因给「开仓腿」的策略；停机强平（qbot_l0）只作为平仓腿，
    因此停机窗的损失同样进入回合统计，不会被漏掉。
    """
    lots: Dict[str, Deque[_Lot]] = {}
    trips: List[Trip] = []
    for f in fills:
        symbol = str(f.get("symbol"))
        strategy = str(f.get("strategy"))
        qty = abs(float(f.get("qty", 0.0)))
        px = float(f.get("px", 0.0))
        fee = float(f.get("fee", 0.0))
        ts = float(f.get("ts", 0.0))
        if qty <= 0 or px <= 0:
            continue
        signed = qty if f.get("side") == "buy" else -qty
        fee_per_unit = fee / qty if qty else 0.0
        book = lots.setdefault(symbol, deque())
        remaining = signed
        while remaining and book and (book[0].qty > 0) != (remaining > 0):
            lot = book[0]
            matched = min(abs(lot.qty), abs(remaining))
            direction = 1 if lot.qty > 0 else -1
            gross = (px - lot.px) * matched * direction
            fees = matched * (lot.fee_per_unit + fee_per_unit)
            trips.append(Trip(symbol, lot.strategy, direction, matched, gross, fees,
                              gross - fees, lot.ts, ts))
            if abs(lot.qty) <= matched + 1e-12:
                book.popleft()
            else:
                lot.qty -= matched * direction
            remaining += matched * direction
        if abs(remaining) > 1e-12:
            book.append(_Lot(qty=remaining, px=px, fee_per_unit=fee_per_unit,
                             ts=ts, strategy=strategy))
    return trips


def _bootstrap_ci(values: List[float], iters: int = 10000, seed: int = 42) -> Tuple[float, float]:
    if not values:
        return 0.0, 0.0
    rng = random.Random(seed)
    n = len(values)
    means: List[float] = []
    for _ in range(iters):
        total = 0.0
        for _ in range(n):
            total += values[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    lo = means[int(0.025 * (iters - 1))]
    hi = means[int(0.975 * (iters - 1))]
    return lo, hi


def _drawdown(ticks: List[dict]) -> Tuple[float, float, float]:
    if not ticks:
        return 0.0, 0.0, 0.0
    equities = [float(t.get("equity", 0.0)) for t in ticks if "equity" in t]
    if not equities:
        return 0.0, 0.0, 0.0
    start = equities[0]
    peak = equities[0]
    max_dd = 0.0
    for eq in equities:
        peak = max(peak, eq)
        if peak > 0:
            max_dd = max(max_dd, 1.0 - eq / peak)
    return start, equities[-1], max_dd


def build_report(journal_path: Path, min_round_trips: int = 100,
                 bootstrap_iters: int = 10000) -> Report:
    fills, ticks = _collect_fills(journal_path)
    trips = _round_trips(fills)
    nets = [t.net for t in trips]
    gross_total = sum(t.gross for t in trips)
    fees_total = sum(t.fees for t in trips)
    net_total = sum(nets)
    mean_net = (sum(nets) / len(nets)) if nets else 0.0
    ci_low, ci_high = _bootstrap_ci(nets, iters=bootstrap_iters)
    wins = sum(1 for n in nets if n > 0)
    start_eq, final_eq, max_dd = _drawdown(ticks)

    per_strategy: Dict[str, Dict[str, float]] = {}
    for trip in trips:
        row = per_strategy.setdefault(trip.strategy, {"n": 0.0, "gross": 0.0,
                                                      "fees": 0.0, "net": 0.0})
        row["n"] += 1
        row["gross"] += trip.gross
        row["fees"] += trip.fees
        row["net"] += trip.net

    report = Report(
        fills=len(fills), round_trips=len(trips),
        gross_total=gross_total, fees_total=fees_total, net_total=net_total,
        mean_net=mean_net, ci_low=ci_low, ci_high=ci_high,
        win_rate=(wins / len(nets) if nets else 0.0),
        gross_to_cost=(gross_total / fees_total if fees_total > 0 else float("inf")),
        net_to_cost=(net_total / fees_total if fees_total > 0 else 0.0),
        final_equity=final_eq, start_equity=start_eq, max_drawdown=max_dd,
        per_strategy=per_strategy,
    )
    if len(trips) < min_round_trips:
        report.verdict = "INSUFFICIENT"
        report.notes.append(f"回合数 {len(trips)} < 晋级最低样本 {min_round_trips}")
    elif ci_low > 0 and report.net_to_cost > 1.0 and gross_total > 0:
        report.verdict = "PROMOTE_ELIGIBLE"
        report.notes.append("CI 下界 > 0 且 净利/成本 > 1；仍需 1–2 周窗口与实盘签字")
    else:
        report.verdict = "REJECT"
        reasons = []
        if ci_low <= 0:
            reasons.append("每回合净利 CI 跨 0")
        if report.net_to_cost <= 1.0:
            reasons.append(f"净利/成本 {report.net_to_cost:.2f} <= 1")
        report.notes.append("；".join(reasons))
    return report


def render_markdown(report: Report, source: str) -> str:
    lines = [
        f"# Qbot 纸面高频报告 — {source}",
        "",
        f"- 判定：**{report.verdict}**（{'；'.join(report.notes) or '—'}）",
        f"- 成交笔数：{report.fills}；回合数：{report.round_trips}；胜率：{report.win_rate:.1%}",
        f"- 毛利（回合口径）：{report.gross_total:.4f} USDT；费用：{report.fees_total:.4f}；"
        f"净利：{report.net_total:.4f}",
        f"- 每回合净利：{report.mean_net:.6f}（95% CI {report.ci_low:.6f} … {report.ci_high:.6f}）",
        f"- 毛利/成本：{report.gross_to_cost:.2f}×；净利/成本：{report.net_to_cost:.2f}×",
        f"- 权益：{report.start_equity:.2f} → {report.final_equity:.2f}；"
        f"最大回撤（tick 权益）：{report.max_drawdown:.2%}",
        "",
        "| 策略 | 回合 | 毛利 | 费用 | 净利 |",
        "|---|---|---|---|---|",
    ]
    for name, row in sorted(report.per_strategy.items()):
        lines.append(f"| {name} | {int(row['n'])} | {row['gross']:.4f} | "
                     f"{row['fees']:.4f} | {row['net']:.4f} |")
    return "\n".join(lines) + "\n"
