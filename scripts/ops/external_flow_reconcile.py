"""r139（E4）外部流日对账：ledger 净流 vs（权益差 − 交易净盈亏）。

口径（r135 §2 E4 / r133 §2）：
  residual = ledger_net − (equity_delta − trading_pnl)
  SLA      = max(1 USDT, 0.5% × 当日末权益)；|residual| ≤ SLA 为达标日；
  连续 3 个覆盖日破约 → EXTERNAL_FLOW_GAP（critical，落 alarms.jsonl，exit 1）。

数据源（全部只读）：
  · `data/external_flows/external_flows_YYYYMM.jsonl`（r139 ledger，130/131 净流）
  · `data/trading.db`：
      account_history(total_equity, timestamp)   —— 权益差
      trades(exit_time, pnl_usdt|pnl)            —— 交易净盈亏（pnl_usdt 含费用口径）

边界：
  · 今日（未完成日）不计入；窗口 = 截至昨日的最近 N 个自然日；
  · ledger 起始日之前的日期标 `uncovered`，不计入连续破约（避免装载前历史缺口
    制造假 EXTERNAL_FLOW_GAP）；
  · 仅写 `data/external_flows/reconcile_state.json` 与 `alarms.jsonl`，不改任何
    交易面文件；不调交易所 API。

退出码：0=无 GAP；1=EXTERNAL_FLOW_GAP 生效；2=数据不可读（DB 失败）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kernel.external_flow import (  # noqa: E402
    append_flow_alarm,
    load_ledger_rows,
    net_flow_between,
)

DEFAULT_FLOW_DIR = ROOT / "data" / "external_flows"
DEFAULT_DB = ROOT / "data" / "trading.db"
SLA_FLOOR_USDT = 1.0
SLA_EQUITY_PCT = 0.005
GAP_STREAK_DAYS = 3
RECONCILE_SCHEMA = "external_flow_reconcile.v1"


def _parse_ts(value: Any) -> Optional[datetime]:
    """兼容 `YYYY-MM-DD HH:MM:SS(.f)` 与 `YYYY-MM-DDTHH:MM:SS(.f)` 两种历史格式。"""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if out == out and abs(out) != float("inf") else default
    except (TypeError, ValueError):
        return default


def build_daily_table(days: Sequence[str],
                      equity_rows: Sequence[Tuple[Any, Any]],
                      trade_rows: Sequence[Tuple[Any, Any]],
                      ledger_rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按自然日构建对账表。

    equity_rows: [(timestamp, total_equity)]（无需预排序）
    trade_rows : [(exit_time, net_pnl)]（pnl_usdt 口径）
    ledger_rows: load_ledger_rows(flow_dir) 输出
    """
    pts: List[Tuple[datetime, float]] = []
    for ts, eq in equity_rows:
        dt = _parse_ts(ts)
        if dt is not None:
            pts.append((dt, _f(eq)))
    pts.sort(key=lambda p: p[0])

    pnl_by_day: Dict[str, float] = {}
    for row in trade_rows:
        dt = _parse_ts(row[0])
        if dt is None:
            continue
        key = dt.strftime("%Y-%m-%d")
        pnl_by_day[key] = pnl_by_day.get(key, 0.0) + _f(row[1])

    ledger_start_ms = 0
    for row in ledger_rows:
        ts = int(_f(row.get("ts")))
        if ts > 0 and (ledger_start_ms == 0 or ts < ledger_start_ms):
            ledger_start_ms = ts
    covered_from_day = (datetime.fromtimestamp(ledger_start_ms / 1000.0)
                        .strftime("%Y-%m-%d") if ledger_start_ms else None)

    table: List[Dict[str, Any]] = []
    for day in days:
        d0 = datetime.strptime(day, "%Y-%m-%d")
        d1 = d0 + timedelta(days=1)
        row: Dict[str, Any] = {
            "date": day, "status": "ok",
            "equity_start": None, "equity_end": None,
            "equity_delta": 0.0, "trading_pnl": round(pnl_by_day.get(day, 0.0), 6),
            "ledger_net": 0.0, "residual": 0.0, "sla": SLA_FLOOR_USDT,
            "pass": None,
        }
        if covered_from_day is None or day < covered_from_day:
            row["status"] = "uncovered"
        in_day = [(t, v) for t, v in pts if d0 <= t < d1]
        before = [(t, v) for t, v in pts if t < d0]
        if not in_day or (not before and not in_day):
            if row["status"] == "ok":
                row["status"] = "no_equity"
            table.append(row)
            continue
        base = before[-1][1] if before else in_day[0][1]
        end = in_day[-1][1]
        row["equity_start"] = round(base, 6)
        row["equity_end"] = round(end, 6)
        row["equity_delta"] = round(end - base, 6)
        t0_ms = int(d0.timestamp() * 1000) - 1
        t1_ms = int(d1.timestamp() * 1000) - 1
        row["ledger_net"] = round(net_flow_between(ledger_rows, t0_ms, t1_ms), 6)
        residual = row["ledger_net"] - (row["equity_delta"] - row["trading_pnl"])
        row["residual"] = round(residual, 6)
        row["sla"] = round(max(SLA_FLOOR_USDT, SLA_EQUITY_PCT * max(end, 0.0)), 6)
        if row["status"] == "ok":
            row["pass"] = abs(row["residual"]) <= row["sla"]
        table.append(row)
    return table


def evaluate_sla(table: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """连续破约只数「覆盖日」且以最近覆盖日收口。"""
    covered = [r for r in table
               if r.get("status") == "ok" and r.get("pass") is not None]
    breach = 0
    for row in reversed(covered):
        if row["pass"]:
            break
        breach += 1
    days_pass = sum(1 for r in covered if r["pass"])
    return {
        "covered_days": len(covered),
        "pass_days": days_pass,
        "pass_rate": round(days_pass / len(covered), 4) if covered else None,
        "breach_streak": breach,
        "gap_active": breach >= GAP_STREAK_DAYS,
    }


def run_once(days: int = 7, db_path: Path = DEFAULT_DB,
             flow_dir: Path = DEFAULT_FLOW_DIR,
             now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now()
    db_path = Path(db_path)
    flow_dir = Path(flow_dir)
    ledger_rows = load_ledger_rows(str(flow_dir))
    equity_rows: List[Tuple[Any, Any]] = []
    trade_rows: List[Tuple[Any, Any]] = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        cutoff = (now - timedelta(days=days + 1)).strftime("%Y-%m-%d")
        cur.execute(
            "SELECT timestamp, total_equity FROM account_history "
            "WHERE timestamp >= ? ORDER BY timestamp", (cutoff,))
        equity_rows = [(r[0], r[1]) for r in cur.fetchall()]
        cur.execute(
            "SELECT exit_time, COALESCE(pnl_usdt, pnl, 0.0) FROM trades "
            "WHERE exit_time >= ?", (cutoff,))
        trade_rows = [(r[0], r[1]) for r in cur.fetchall()]
        conn.close()
    except sqlite3.Error as e:
        return {"rc": 2, "error": f"db read failed: {e}", "table": [],
                "breach_streak": 0, "gap_active": False}

    end_day = now.date() - timedelta(days=1)
    day_list = [(end_day - timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(days - 1, -1, -1)]
    table = build_daily_table(day_list, equity_rows, trade_rows, ledger_rows)
    summary = evaluate_sla(table)

    state_path = flow_dir / "reconcile_state.json"
    prev: Dict[str, Any] = {}
    try:
        prev = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prev = {}
    if summary["gap_active"] and not prev.get("gap_active"):
        append_flow_alarm(
            str(flow_dir), "EXTERNAL_FLOW_GAP", "critical",
            f"连续 {summary['breach_streak']} 日 |residual| 超 SLA "
            f"(max(1 USDT, 0.5%×equity))",
            reason="daily_reconcile", source="external_flow_reconcile")

    payload: Dict[str, Any] = {
        "schema": RECONCILE_SCHEMA,
        "generated_at": now.isoformat(timespec="seconds"),
        "days": days,
        **summary,
        "table": table,
    }
    try:
        flow_dir.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    except OSError as e:
        payload["state_write_error"] = str(e)
    payload["rc"] = 1 if summary["gap_active"] else 0
    return payload


def _print_text(report: Dict[str, Any]) -> None:
    if report.get("error"):
        print(f"ERROR: {report['error']}")
        return
    print(f"[external-flow reconcile] days={report['days']} "
          f"covered={report['covered_days']} pass={report['pass_days']} "
          f"rate={report['pass_rate']} streak={report['breach_streak']} "
          f"gap={report['gap_active']}")
    for r in report["table"]:
        if r.get("pass") is None:
            print(f"  {r['date']}  {r['status']:<9} "
                  f"eq_start={r['equity_start']} eq_end={r['equity_end']}")
        else:
            flag = "OK " if r["pass"] else "BREACH"
            print(f"  {r['date']}  {flag} Δeq={r['equity_delta']:+.4f} "
                  f"pnl={r['trading_pnl']:+.4f} flow={r['ledger_net']:+.4f} "
                  f"residual={r['residual']:+.4f} sla={r['sla']:.4f}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="外部流日对账（只读；SLA=max(1 USDT,0.5%%×equity)）")
    ap.add_argument("--days", type=int, default=7, help="对账窗口（截至昨日）")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="trading.db 路径")
    ap.add_argument("--flow-dir", default=str(DEFAULT_FLOW_DIR),
                    help="external_flows 目录")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args(argv)
    report = run_once(args.days, Path(args.db), Path(args.flow_dir))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        _print_text(report)
    return int(report.get("rc", 2))


if __name__ == "__main__":
    sys.exit(main())
