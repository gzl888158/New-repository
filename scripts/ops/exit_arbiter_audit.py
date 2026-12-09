"""r141（B3-P1）单一出场仲裁器验收审计：只读 trading.db 的出场族分布与 60s 重复减仓。

口径对齐 r134 §2.1（30d n=117：保本 30＋分批 13＋移动 11＝54/117＝46.2%）：
- 保本族 = profit_lock_breakeven ∪ dynamic_tp1_breakeven_stop（动态止损上移保本后的触发）
- 分批族 = profit_lock_partial；移动族 = profit_lock_trailing
- 保护性提前退出占比 = (保本＋分批＋移动) / 全部出场行
- dup60 = 同 symbol 相邻两笔出场相隔 <60s 且后一笔为「本地保护性出场」的对数
  （后一笔 exit_reason ∈ tp_tp1/tp_tp2/tp_tp3/profit_lock_*；交易所条件单成交 take_profit
   属仲裁器不可及，不计违规——仲裁器只能通过冷却锚抑制本地后续动作）

用法：
  python scripts/ops/exit_arbiter_audit.py baseline --days 30 [--db data/trading.db] [--out data/_exit_arbiter_baseline.json]
  python scripts/ops/exit_arbiter_audit.py verify   --days 30 [--db data/trading.db] [--baseline ...] [--target-share 0.25] [--tolerance 0.0]
  # r142（B3-P2）TP 口径：tp_trigger_share≥0.35 且 tp_family_share≥0.45
  python scripts/ops/exit_arbiter_audit.py tp-baseline --days 30 [--out data/_tp_ladder_baseline.json]
  python scripts/ops/exit_arbiter_audit.py tp-verify   --days 30 [--target-trigger 0.35] [--target-family 0.45]
  # r143（B3-P3）保本/移动分层验收：MFE 捕获 p50≥0.40 且保本族占比≤0.15
  python scripts/ops/exit_arbiter_audit.py capture-baseline --days 30 [--out data/_mfe_capture_baseline.json]
  python scripts/ops/exit_arbiter_audit.py capture-verify   --days 30 [--target-capture 0.40] [--target-be 0.15]
  # r144（B3-P4）成本前置期望门槛验收：成本/毛利≤0.30 且 SL 从未先盈利占比≤0.40
  python scripts/ops/exit_arbiter_audit.py ev-baseline --days 30 [--out data/_ev_gate_baseline.json]
  python scripts/ops/exit_arbiter_audit.py ev-verify   --days 30 [--target-cost-share 0.30] [--target-never 0.40]

rc：0=达标；1=未达标/与基线口径不符；2=数据/基线缺失（fail-honest，绝不静默当空）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

BASELINE_SCHEMA = "exit_arbiter_baseline.v1"
TP_BASELINE_SCHEMA = "tp_ladder_baseline.v1"
CAPTURE_BASELINE_SCHEMA = "mfe_capture_baseline.v1"
EV_BASELINE_SCHEMA = "ev_gate_baseline.v1"

FAMILY_BREAKEVEN = "breakeven"
FAMILY_PARTIAL = "partial"
FAMILY_TRAILING = "trailing"
FAMILY_TP_DIRECT = "tp_direct"
FAMILY_STOP_LOSS = "stop_loss"
FAMILY_GRID = "grid"
FAMILY_RISK = "risk"
FAMILY_OTHER = "other"

PROTECTIVE_FAMILIES = (FAMILY_BREAKEVEN, FAMILY_PARTIAL, FAMILY_TRAILING)
# r142（B3-P2）验收：TP 族 = 直接触发 ∪ 分批 ∪ 移动（r134 总验收表口径）
TP_FAMILY = (FAMILY_TP_DIRECT, FAMILY_PARTIAL, FAMILY_TRAILING)

# 仲裁器可抑制的「本地保护性出场」（dup60 违规判定的后一笔口径）
LOCAL_PROFIT_EXIT_REASONS = frozenset({
    "tp_tp1", "tp_tp2", "tp_tp3",
    "profit_lock_breakeven", "profit_lock_partial", "profit_lock_trailing",
})

_EXACT_FAMILY = {
    "profit_lock_breakeven": FAMILY_BREAKEVEN,
    "dynamic_tp1_breakeven_stop": FAMILY_BREAKEVEN,
    "dynamic_breakeven_stop": FAMILY_BREAKEVEN,
    "dynamic_partial_breakeven_stop": FAMILY_BREAKEVEN,
    "profit_lock_partial": FAMILY_PARTIAL,
    "profit_lock_trailing": FAMILY_TRAILING,
    "dynamic_trailing_stop": FAMILY_TRAILING,
    "trailing_stop": FAMILY_TRAILING,   # r143：trend 策略层移动止损退出原因
    "tp_tp1": FAMILY_TP_DIRECT,
    "tp_tp2": FAMILY_TP_DIRECT,
    "tp_tp3": FAMILY_TP_DIRECT,
    "take_profit": FAMILY_TP_DIRECT,
    "stop_loss": FAMILY_STOP_LOSS,
    "grid_layer_exit": FAMILY_GRID,
    "risk_reduce": FAMILY_RISK,
}


def classify_family(exit_reason: Any) -> str:
    """把 exit_reason 归入 r134 §2.1 的七族＋other（未知不猜）。"""
    er = str(exit_reason or "").strip().lower()
    if er in _EXACT_FAMILY:
        return _EXACT_FAMILY[er]
    if er.startswith("tp_"):
        return FAMILY_TP_DIRECT
    if "stop_loss" in er:
        return FAMILY_STOP_LOSS
    return FAMILY_OTHER


def _parse_time(text: str) -> Optional[datetime]:
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).strip())
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(text).strip(), fmt)
        except ValueError:
            continue
    return None


def count_dup60(rows: Iterable[Tuple[str, str, Any]], window_seconds: float = 60.0) -> int:
    """同 symbol 相邻出场 <60s 且后一笔为本地保护性出场 → 违规对数。"""
    by_symbol: Dict[str, List[Tuple[datetime, str]]] = defaultdict(list)
    for symbol, exit_time, exit_reason in rows:
        ts = _parse_time(exit_time)
        if ts is None:
            continue
        by_symbol[str(symbol or "")].append((ts, str(exit_reason or "").strip().lower()))
    count = 0
    for items in by_symbol.values():
        items.sort(key=lambda x: x[0])
        for prev, cur in zip(items, items[1:]):
            if (cur[0] - prev[0]).total_seconds() < window_seconds and cur[1] in LOCAL_PROFIT_EXIT_REASONS:
                count += 1
    return count


def summarize(rows: Iterable[Tuple[str, str, Any]]) -> Dict[str, Any]:
    """rows=(symbol, exit_time, exit_reason)。返回族计数、保护性占比与 dup60。"""
    rows = list(rows)
    families: Dict[str, int] = {f: 0 for f in (
        FAMILY_BREAKEVEN, FAMILY_PARTIAL, FAMILY_TRAILING, FAMILY_TP_DIRECT,
        FAMILY_STOP_LOSS, FAMILY_GRID, FAMILY_RISK, FAMILY_OTHER)}
    for _symbol, _t, reason in rows:
        families[classify_family(reason)] += 1
    total = len(rows)
    protective = sum(families[f] for f in PROTECTIVE_FAMILIES)
    return {
        "total": total,
        "families": families,
        "protective": protective,
        "protective_share": round(protective / total, 4) if total else 0.0,
        "dup60": count_dup60(rows),
    }


def tp_summary(rows: Iterable[Tuple[str, str, Any]]) -> Dict[str, Any]:
    """r142（B3-P2）：TP 直接触发占比与 TP 族（直接＋分批＋移动）合计占比。"""
    base = summarize(rows)
    total = int(base.get("total", 0) or 0)
    families = base.get("families", {})
    tp_direct = int(families.get(FAMILY_TP_DIRECT, 0))
    tp_family = sum(int(families.get(f, 0)) for f in TP_FAMILY)
    return {
        "total": total,
        "families": families,
        "tp_direct": tp_direct,
        "tp_family": tp_family,
        "tp_trigger_share": round(tp_direct / total, 4) if total else 0.0,
        "tp_family_share": round(tp_family / total, 4) if total else 0.0,
        "dup60": base.get("dup60", 0),
    }


def load_rows(db_path: str, days: int) -> Optional[List[Tuple[str, str, str]]]:
    """只读窗口查询；库/表缺失返回 None（fail-honest）。"""
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return conn.execute(
                "SELECT symbol, exit_time, exit_reason FROM trades "
                "WHERE exit_time IS NOT NULL AND exit_time != '' "
                "AND exit_time >= datetime('now', ?)",
                (f"-{int(days)} days",),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def load_baseline(path) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(str(path)):
        return None
    try:
        with open(str(path), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("schema") == BASELINE_SCHEMA else None
    except (OSError, json.JSONDecodeError):
        return None


_MISSING = object()


def verify_rc(summary: Dict[str, Any], baseline: Any = _MISSING,
              target_share: float = 0.25, tolerance: float = 0.0) -> int:
    """rc：2=基线缺失(fail-honest)；1=占比/dup60 未达标；0=达标。"""
    if baseline is None:
        return 2
    if summary.get("protective_share", 1.0) > target_share + tolerance:
        return 1
    if int(summary.get("dup60", 0)) > 0:
        return 1
    return 0


def tp_verify_rc(summary: Dict[str, Any], baseline: Any = _MISSING,
                 target_trigger: float = 0.35, target_family: float = 0.45,
                 tolerance: float = 0.0) -> int:
    """r142（B3-P2）rc：2=基线缺失(fail-honest)；1=触发率或 TP 族低于目标−容差；0=达标（≥ 语义）。"""
    if baseline is None:
        return 2
    trigger = float(summary.get("tp_trigger_share", 0.0) or 0.0)
    family = float(summary.get("tp_family_share", 0.0) or 0.0)
    if trigger < target_trigger - tolerance or family < target_family - tolerance:
        return 1
    return 0


def capture_summary(rows: Iterable[Tuple[str, str, Any, Any, Any]]) -> Dict[str, Any]:
    """r143（B3-P3）：MFE 捕获 p50 与保本族占比。

    rows=(symbol, exit_time, exit_reason, pnl_usdt, mfe_usdt)。
    - 捕获口径：仅 mfe_usdt>0 的行进入分母（MFE=0 表示持仓期从未盈利，无捕获可谈）；
      单笔捕获 = pnl_usdt / mfe_usdt（可为负：落袋亏损而 MFE 曾为正）。
    - 保本族口径与 summarize 一致（classify_family == FAMILY_BREAKEVEN）。
    """
    rows = list(rows)
    total = len(rows)
    be_family = 0
    captures: List[float] = []
    for _symbol, _t, reason, pnl, mfe in rows:
        if classify_family(reason) == FAMILY_BREAKEVEN:
            be_family += 1
        try:
            mfe_f = float(mfe) if mfe is not None else 0.0
            pnl_f = float(pnl) if pnl is not None else None
        except (TypeError, ValueError):
            continue
        if mfe_f > 0 and pnl_f is not None:
            captures.append(pnl_f / mfe_f)
    return {
        "total": total,
        "be_family": be_family,
        "be_share": round(be_family / total, 4) if total else 0.0,
        "capture_n": len(captures),
        "capture_p50": round(statistics.median(captures), 4) if captures else 0.0,
    }


def capture_verify_rc(summary: Dict[str, Any], baseline: Any = _MISSING,
                      target_capture: float = 0.40, target_be: float = 0.15,
                      tolerance: float = 0.0) -> int:
    """r143（B3-P3）rc：2=基线缺失(fail-honest)；1=捕获 p50 < 目标−容差 或 保本族 > 目标+容差；0=达标。"""
    if baseline is None:
        return 2
    capture = float(summary.get("capture_p50", 0.0) or 0.0)
    be_share = float(summary.get("be_share", 1.0) or 0.0)
    if capture < target_capture - tolerance or be_share > target_be + tolerance:
        return 1
    return 0


def load_tp_baseline(path) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(str(path)):
        return None
    try:
        with open(str(path), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("schema") == TP_BASELINE_SCHEMA else None
    except (OSError, json.JSONDecodeError):
        return None


def load_capture_rows(db_path: str, days: int) -> Optional[List[Tuple[str, str, str, Any, Any]]]:
    """r143：只读窗口查询（含 pnl/mfe 列）；库/表缺失返回 None（fail-honest）。"""
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return conn.execute(
                "SELECT symbol, exit_time, exit_reason, pnl_usdt, mfe_usdt FROM trades "
                "WHERE exit_time IS NOT NULL AND exit_time != '' "
                "AND exit_time >= datetime('now', ?)",
                (f"-{int(days)} days",),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def load_capture_baseline(path) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(str(path)):
        return None
    try:
        with open(str(path), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("schema") == CAPTURE_BASELINE_SCHEMA else None
    except (OSError, json.JSONDecodeError):
        return None


def load_ev_rows(db_path: str, days: int) -> Optional[List[Tuple[Any, ...]]]:
    """r144（B3-P4）：只读窗口查询（成本四件套 + pnl/mfe）；库/表缺失返回 None（fail-honest）。"""
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return conn.execute(
                "SELECT exit_reason, pnl_usdt, mfe_usdt, fees, slippage_cost, spread_cost, funding_cost "
                "FROM trades WHERE exit_time IS NOT NULL AND exit_time != '' "
                "AND exit_time >= datetime('now', ?)",
                (f"-{int(days)} days",),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def ev_summary(rows: Iterable[Tuple[Any, ...]]) -> Dict[str, Any]:
    """r144（B3-P4）：成本/毛利占比 与 SL 族「从未先盈利」占比。

    rows=(exit_reason, pnl_usdt, mfe_usdt, fees, slippage_cost, spread_cost, funding_cost)。
    - 成本 = fees+slippage+spread+funding；毛利 = pnl_usdt + 成本（行级恒等式）；
      cost_share = Σ成本 / Σ毛利（r134 口径：30d=0.8828、全期=0.4411）。
    - 「从未先盈利」= exit 族为 stop_loss 且 mfe_usdt ≤ 0（持仓期从未浮盈）。
    """
    total = 0
    cost_sum = 0.0
    gross_sum = 0.0
    sl_family = 0
    sl_never = 0
    for reason, pnl, mfe, fees, slip, spread, funding in rows:
        total += 1
        cost = _num(fees) + _num(slip) + _num(spread) + _num(funding)
        pnl_f = _num(pnl)
        cost_sum += cost
        gross_sum += pnl_f + cost
        if classify_family(reason) == FAMILY_STOP_LOSS:
            sl_family += 1
            if _num(mfe) <= 0:
                sl_never += 1
    return {
        "total": total,
        "cost_sum": round(cost_sum, 4),
        "gross_sum": round(gross_sum, 4),
        "cost_share": round(cost_sum / gross_sum, 4) if gross_sum > 0 else 0.0,
        "sl_family": sl_family,
        "sl_never_profit": sl_never,
        "sl_never_profit_share": round(sl_never / sl_family, 4) if sl_family else 0.0,
    }


def ev_verify_rc(summary: Dict[str, Any], baseline: Any = _MISSING,
                 target_cost_share: float = 0.30, target_never: float = 0.40,
                 tolerance: float = 0.0) -> int:
    """r144（B3-P4）rc：2=基线缺失(fail-honest)；1=成本占比或 SL 从未先盈利占比超目标；0=达标。"""
    if baseline is None:
        return 2
    if float(summary.get("cost_share", 1.0) or 0.0) > target_cost_share + tolerance:
        return 1
    if float(summary.get("sl_never_profit_share", 1.0) or 0.0) > target_never + tolerance:
        return 1
    return 0


def load_ev_baseline(path) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(str(path)):
        return None
    try:
        with open(str(path), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("schema") == EV_BASELINE_SCHEMA else None
    except (OSError, json.JSONDecodeError):
        return None


def cmd_baseline(args) -> int:
    rows = load_rows(args.db, args.days)
    if rows is None:
        print(f"[rc=2] trading.db 不存在或不可读: {args.db}")
        return 2
    summary = summarize(rows)
    payload = dict(summary, schema=BASELINE_SCHEMA, captured_at=datetime.now().isoformat(),
                   window_days=args.days, source=args.db)
    if args.out:
        parent = os.path.dirname(args.out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"[rc=0] baseline 已保存: {args.out}" if args.out else "[rc=0] baseline 完成")
    return 0


def cmd_verify(args) -> int:
    baseline = load_baseline(args.baseline)
    if baseline is None:
        print(f"[rc=2] 基线缺失或损坏: {args.baseline}（先跑 baseline 子命令）")
        return 2
    rows = load_rows(args.db, args.days)
    if rows is None:
        print(f"[rc=2] trading.db 不存在或不可读: {args.db}")
        return 2
    summary = summarize(rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    base_share = baseline.get("protective_share")
    print(f"基线(存放 {baseline.get('window_days')}d): protective_share={base_share} dup60={baseline.get('dup60')}")
    rc = verify_rc(summary, baseline=baseline, target_share=args.target_share,
                   tolerance=args.tolerance)
    if rc == 0:
        print(f"[rc=0] 达标：protective_share={summary['protective_share']} "
              f"(≤{args.target_share}+{args.tolerance}) dup60={summary['dup60']}")
    else:
        print(f"[rc=1] 未达标：protective_share={summary['protective_share']} "
              f"(目标≤{args.target_share}+{args.tolerance}) dup60={summary['dup60']}")
    return rc


def cmd_tp_baseline(args) -> int:
    rows = load_rows(args.db, args.days)
    if rows is None:
        print(f"[rc=2] trading.db 不存在或不可读: {args.db}")
        return 2
    summary = tp_summary(rows)
    payload = dict(summary, schema=TP_BASELINE_SCHEMA, captured_at=datetime.now().isoformat(),
                   window_days=args.days, source=args.db)
    if args.out:
        parent = os.path.dirname(args.out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"[rc=0] tp baseline 已保存: {args.out}" if args.out else "[rc=0] tp baseline 完成")
    return 0


def cmd_tp_verify(args) -> int:
    baseline = load_tp_baseline(args.baseline)
    if baseline is None:
        print(f"[rc=2] tp 基线缺失或损坏: {args.baseline}（先跑 tp-baseline 子命令）")
        return 2
    rows = load_rows(args.db, args.days)
    if rows is None:
        print(f"[rc=2] trading.db 不存在或不可读: {args.db}")
        return 2
    summary = tp_summary(rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"基线(存放 {baseline.get('window_days')}d): tp_trigger_share={baseline.get('tp_trigger_share')} "
          f"tp_family_share={baseline.get('tp_family_share')}")
    rc = tp_verify_rc(summary, baseline=baseline, target_trigger=args.target_trigger,
                      target_family=args.target_family, tolerance=args.tolerance)
    if rc == 0:
        print(f"[rc=0] 达标：tp_trigger_share={summary['tp_trigger_share']} "
              f"(>={args.target_trigger}-{args.tolerance}) "
              f"tp_family_share={summary['tp_family_share']} (>={args.target_family}-{args.tolerance})")
    else:
        print(f"[rc=1] 未达标：tp_trigger_share={summary['tp_trigger_share']} "
              f"(目标>={args.target_trigger}-{args.tolerance}) "
              f"tp_family_share={summary['tp_family_share']} (目标>={args.target_family}-{args.tolerance})")
    return rc


def cmd_capture_baseline(args) -> int:
    rows = load_capture_rows(args.db, args.days)
    if rows is None:
        print(f"[rc=2] trading.db 不存在或不可读: {args.db}")
        return 2
    summary = capture_summary(rows)
    payload = dict(summary, schema=CAPTURE_BASELINE_SCHEMA, captured_at=datetime.now().isoformat(),
                   window_days=args.days, source=args.db)
    if args.out:
        parent = os.path.dirname(args.out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"[rc=0] capture baseline 已保存: {args.out}" if args.out else "[rc=0] capture baseline 完成")
    return 0


def cmd_capture_verify(args) -> int:
    baseline = load_capture_baseline(args.baseline)
    if baseline is None:
        print(f"[rc=2] capture 基线缺失或损坏: {args.baseline}（先跑 capture-baseline 子命令）")
        return 2
    rows = load_capture_rows(args.db, args.days)
    if rows is None:
        print(f"[rc=2] trading.db 不存在或不可读: {args.db}")
        return 2
    summary = capture_summary(rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"基线(存放 {baseline.get('window_days')}d): capture_p50={baseline.get('capture_p50')} "
          f"be_share={baseline.get('be_share')}")
    rc = capture_verify_rc(summary, baseline=baseline, target_capture=args.target_capture,
                           target_be=args.target_be, tolerance=args.tolerance)
    if rc == 0:
        print(f"[rc=0] 达标：capture_p50={summary['capture_p50']} "
              f"(>={args.target_capture}-{args.tolerance}) "
              f"be_share={summary['be_share']} (<={args.target_be}+{args.tolerance})")
    else:
        print(f"[rc=1] 未达标：capture_p50={summary['capture_p50']} "
              f"(目标>={args.target_capture}-{args.tolerance}) "
              f"be_share={summary['be_share']} (目标<={args.target_be}+{args.tolerance})")
    return rc


def cmd_ev_baseline(args) -> int:
    rows = load_ev_rows(args.db, args.days)
    if rows is None:
        print(f"[rc=2] trading.db 不存在或不可读: {args.db}")
        return 2
    summary = ev_summary(rows)
    payload = dict(summary, schema=EV_BASELINE_SCHEMA, captured_at=datetime.now().isoformat(),
                   window_days=args.days, source=args.db)
    if args.out:
        parent = os.path.dirname(args.out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"[rc=0] ev baseline 已保存: {args.out}" if args.out else "[rc=0] ev baseline 完成")
    return 0


def cmd_ev_verify(args) -> int:
    baseline = load_ev_baseline(args.baseline)
    if baseline is None:
        print(f"[rc=2] ev 基线缺失或损坏: {args.baseline}（先跑 ev-baseline 子命令）")
        return 2
    rows = load_ev_rows(args.db, args.days)
    if rows is None:
        print(f"[rc=2] trading.db 不存在或不可读: {args.db}")
        return 2
    summary = ev_summary(rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"基线(存放 {baseline.get('window_days')}d): cost_share={baseline.get('cost_share')} "
          f"sl_never_profit_share={baseline.get('sl_never_profit_share')}")
    rc = ev_verify_rc(summary, baseline=baseline, target_cost_share=args.target_cost_share,
                      target_never=args.target_never, tolerance=args.tolerance)
    if rc == 0:
        print(f"[rc=0] 达标：cost_share={summary['cost_share']} "
              f"(<={args.target_cost_share}+{args.tolerance}) "
              f"sl_never={summary['sl_never_profit_share']} (<={args.target_never}+{args.tolerance})")
    else:
        print(f"[rc=1] 未达标：cost_share={summary['cost_share']} "
              f"(目标<={args.target_cost_share}+{args.tolerance}) "
              f"sl_never={summary['sl_never_profit_share']} (目标<={args.target_never}+{args.tolerance})")
    return rc


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="r141 B3-P1 出场仲裁器只读审计（r142 增 tp 口径；r143 增捕获口径；r144 增成本/期望口径）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("baseline", "verify", "tp-baseline", "tp-verify",
                 "capture-baseline", "capture-verify",
                 "ev-baseline", "ev-verify"):
        p = sub.add_parser(name)
        p.add_argument("--db", default="data/trading.db")
        p.add_argument("--days", type=int, default=30)
        if name.startswith("tp-"):
            p.add_argument("--baseline", default="data/_tp_ladder_baseline.json")
            p.add_argument("--target-trigger", type=float, default=0.35)
            p.add_argument("--target-family", type=float, default=0.45)
        elif name.startswith("capture-"):
            p.add_argument("--baseline", default="data/_mfe_capture_baseline.json")
            p.add_argument("--target-capture", type=float, default=0.40)
            p.add_argument("--target-be", type=float, default=0.15)
        elif name.startswith("ev-"):
            p.add_argument("--baseline", default="data/_ev_gate_baseline.json")
            p.add_argument("--target-cost-share", type=float, default=0.30)
            p.add_argument("--target-never", type=float, default=0.40)
        else:
            p.add_argument("--baseline", default="data/_exit_arbiter_baseline.json")
            p.add_argument("--target-share", type=float, default=0.25)
        p.add_argument("--tolerance", type=float, default=0.0)
        if name in ("baseline", "tp-baseline", "capture-baseline", "ev-baseline"):
            default_out = {
                "tp-baseline": "data/_tp_ladder_baseline.json",
                "capture-baseline": "data/_mfe_capture_baseline.json",
                "ev-baseline": "data/_ev_gate_baseline.json",
            }.get(name, "data/_exit_arbiter_baseline.json")
            p.add_argument("--out", default=default_out)
    args = parser.parse_args(argv)
    dispatch = {"baseline": cmd_baseline, "verify": cmd_verify,
                "tp-baseline": cmd_tp_baseline, "tp-verify": cmd_tp_verify,
                "capture-baseline": cmd_capture_baseline,
                "capture-verify": cmd_capture_verify,
                "ev-baseline": cmd_ev_baseline, "ev-verify": cmd_ev_verify}
    return dispatch[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
