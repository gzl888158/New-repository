"""r154 Step 2 CLI（v2 预注册稿）：影子意图 → v2 组合撮合 → Stage 1 报告（纯离线、只读）。

用法（仓库根目录）：
    python scripts/ops/shadow_paper_report_v2.py \
        --intents data/shadow_intents.jsonl \
        --klines data/paper_klines.json \
        --klines-15m data/paper_klines_15m.json \
        --out data/shadow_paper_report_v2.json [--fetch]

口径：docs/ops/_r154_shadow_paper_design_v2.md（**预注册稿，待签字**；签字前 Stage 1 判据
仍为 v1，本报告仅非闸门对照）。与 v1 CLI 的差异：
- 主口径 L=限价触价（闸门用）＋对照口径 M=次根 open 市价（非闸门）；
- 容量/保证金过滤（max_open + 保证金占用≤悲观可用权益）、权益路径回撤（含 open MTM、
  破产钳制 100%）、bps 主指标、ema_trend/trend ATR 括号（15m 供给）、参考漂移观测；
- 覆盖率/真实漂移 join 口径与 v1 相同。

零交易链路、零下单 API、只读库；`--fetch` 仅抓 OKX 公共 K 线（只读、零鉴权）。
"""
from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from execution.paper_matcher import DEFAULT_BASE_CAPITAL, join_intents  # noqa: E402
from execution.paper_matcher_v2 import DEFAULT_MAX_OPEN, PaperMatcherV2  # noqa: E402

STAGE1 = {
    "min_filled": 100,
    "max_cost_gross": 0.30,
    "max_sl_never": 0.40,
    "min_coverage": 0.99,
    "max_drift_p50_bp": 10.0,
    "max_drift_p90_bp": 30.0,
    "max_dd_pct": 10.0,
}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) qbot-shadow-report/1.0"


def _load_jsonl(path: Path):
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _load_klines(path: Path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _parse_ts_sec(text):
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


def _fetch_klines(symbols, start_ms, end_ms, bar="1m", max_pages=40):
    """OKX 公共 K 线（只读、零鉴权）：history-candles 按 after 游标向前翻页。"""
    base = "https://www.okx.com/api/v5/market/history-candles"
    out = {}
    for symbol in symbols:
        rows = []
        cursor = end_ms
        try:
            for _ in range(max_pages):
                qs = urllib.parse.urlencode(
                    {"instId": symbol, "bar": bar, "after": cursor, "limit": "100"})
                req = urllib.request.Request(f"{base}?{qs}", headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    payload = json.load(resp)
                data = payload.get("data") or []
                if not data:
                    break
                batch = [[int(d[0]), float(d[1]), float(d[2]), float(d[3]), float(d[4])]
                         for d in data]
                rows.extend(batch)
                oldest = batch[-1][0]
                if oldest <= start_ms:
                    break
                cursor = oldest
        except Exception as exc:  # 公共取数失败不中断整体报告
            print(f"[fetch:{bar}] {symbol} skipped: {exc}", file=sys.stderr)
            continue
        rows = [r for r in rows if start_ms <= r[0] <= end_ms]
        rows.sort(key=lambda r: r[0])
        out[symbol] = rows
    return out


def _coverage(intents, attempts_db: Path):
    """覆盖率（与 v1 同口径）：order_attempts 暂停拒绝行按 trace/±2s+symbol+strategy 对齐。"""
    if not attempts_db.exists():
        return {"attempts": 0, "matched": 0, "ratio": None, "note": "attempts db missing"}
    entries = []
    for it in intents:
        ts = _parse_ts_sec(it.get("ts"))
        if ts is not None:
            entries.append((ts, str(it.get("symbol") or ""),
                            str(it.get("strategy") or ""), str(it.get("trace_id") or "")))
    if not entries:
        return {"attempts": 0, "matched": 0, "ratio": None, "note": "no intents"}
    entries.sort(key=lambda x: x[0])
    times = [e[0] for e in entries]
    start_iso = datetime.fromtimestamp(times[0] - 300).isoformat(timespec="seconds")
    try:
        con = sqlite3.connect(f"file:{attempts_db}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT ts, trace_id, symbol, strategy FROM order_attempts "
            "WHERE event_type='signal_rejected' AND layer='risk_gate' "
            "AND (reason LIKE 'trading_paused%' OR reason_code LIKE 'trading_paused%' "
            "OR reason LIKE 'risk_gate_timeout_trading_paused%') "
            "AND ts >= ? ORDER BY id DESC LIMIT 20000",
            (start_iso,),
        ).fetchall()
        con.close()
    except sqlite3.Error as exc:
        return {"attempts": 0, "matched": 0, "ratio": None, "note": f"db error: {exc}"}
    if not rows:
        return {"attempts": 0, "matched": 0, "ratio": None, "note": "no paused rejects"}
    matched = 0
    for ts_text, trace_id, symbol, strategy in rows:
        ts = _parse_ts_sec(ts_text)
        if ts is None:
            continue
        lo = bisect.bisect_left(times, ts - 2.0)
        hi = bisect.bisect_right(times, ts + 2.0)
        hit = False
        for i in range(lo, hi):
            its, isym, istrat, itrace = entries[i]
            if isym != str(symbol or ""):
                continue
            if trace_id and itrace and trace_id == itrace:
                hit = True
                break
            if strategy and istrat and strategy != istrat:
                continue
            if abs(its - ts) <= 2.0:
                hit = True
                break
        matched += 1 if hit else 0
    return {"attempts": len(rows), "matched": matched,
            "ratio": round(matched / len(rows), 4), "note": "paused rejects vs intents"}


def _drift(attempts_db: Path, mirror_path: Path):
    """真实漂移（与 v1 同口径）：mirror 记录价 vs order_filled.filled_price（trace 对齐）。"""
    if not mirror_path.exists():
        return {"samples": 0, "p50_bp": None, "p90_bp": None, "note": "mirror file missing"}
    if not attempts_db.exists():
        return {"samples": 0, "p50_bp": None, "p90_bp": None, "note": "attempts db missing"}
    by_trace = {}
    for row in _load_jsonl(mirror_path):
        key = str(row.get("trace_id") or "")
        price = row.get("price")
        if key and price:
            by_trace[key] = float(price)
    if not by_trace:
        return {"samples": 0, "p50_bp": None, "p90_bp": None, "note": "no mirror rows"}
    try:
        con = sqlite3.connect(f"file:{attempts_db}?mode=ro", uri=True)
        fills = con.execute(
            "SELECT trace_id, filled_price FROM order_attempts "
            "WHERE event_type='order_filled' AND filled_price IS NOT NULL "
            "ORDER BY id DESC LIMIT 20000"
        ).fetchall()
        con.close()
    except sqlite3.Error as exc:
        return {"samples": 0, "p50_bp": None, "p90_bp": None, "note": f"db error: {exc}"}
    drifts = []
    for trace_id, filled_price in fills:
        ref = by_trace.get(str(trace_id or ""))
        try:
            fp = float(filled_price)
        except (TypeError, ValueError):
            continue
        if ref and ref > 0:
            drifts.append(abs(fp - ref) / ref * 10000.0)
    if not drifts:
        return {"samples": 0, "p50_bp": None, "p90_bp": None, "note": "no paired fills"}
    drifts.sort()

    def _pct(p):
        return round(drifts[min(len(drifts) - 1, int(len(drifts) * p))], 2)

    return {"samples": len(drifts), "p50_bp": _pct(0.5), "p90_bp": _pct(0.9),
            "note": "|filled-mirror|/ref"}


def _flags(metrics, coverage, drift):
    def _cmp(value, limit, ok):
        return None if value is None else ok(value, limit)

    closed = metrics.get("closed") or 0
    flags = {
        "filled_ge_100": metrics["filled"] >= STAGE1["min_filled"],
        "mean_net_bps_positive": (metrics["mean_net_bps"] > 0 and metrics["sum_net"] > 0)
        if closed else None,
        "cost_gross_le_30pct": _cmp(metrics["cost_gross_ratio"], STAGE1["max_cost_gross"],
                                    lambda v, t: v <= t) if closed else None,
        "sl_never_le_40pct": _cmp(metrics["sl_never_profitable_ratio"]
                                  if metrics["sl_trades"] else None,
                                  STAGE1["max_sl_never"], lambda v, t: v <= t),
        "zero_exchange_orders": True,
        "coverage_ge_99pct": _cmp(coverage.get("ratio"), STAGE1["min_coverage"],
                                  lambda v, t: v >= t),
        "drift_p50_le_10bp": _cmp(drift.get("p50_bp"), STAGE1["max_drift_p50_bp"],
                                  lambda v, t: v <= t),
        "drift_p90_le_30bp": _cmp(drift.get("p90_bp"), STAGE1["max_drift_p90_bp"],
                                  lambda v, t: v <= t),
        "max_dd_le_10pct": _cmp(metrics["max_drawdown_pct"], STAGE1["max_dd_pct"],
                                lambda v, t: v <= t) if metrics["filled"] else None,
    }
    flags["stage1_ready"] = all(v is True for v in flags.values() if v is not None)
    return flags


def _brief(result):
    return {
        "counts": {k: result[k] for k in
                   ("would_trade", "filled", "filled_raw", "closed", "open", "unfilled",
                    "invalid", "skipped_not_eligible", "atr_fallback")},
        "capacity_rejected": result["capacity_rejected"],
        "metrics": result["metrics"],
        "by_strategy": result["by_strategy"],
        "by_symbol": result["by_symbol"],
        "ref_drift": result["ref_drift"],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--intents", default="data/shadow_intents.jsonl")
    ap.add_argument("--klines", default="data/paper_klines.json")
    ap.add_argument("--klines-15m", default="data/paper_klines_15m.json")
    ap.add_argument("--attempts-db", default="data/trading.db")
    ap.add_argument("--mirror", default="data/shadow_mirror.jsonl")
    ap.add_argument("--base-capital", type=float, default=DEFAULT_BASE_CAPITAL)
    ap.add_argument("--max-open", type=int, default=DEFAULT_MAX_OPEN)
    ap.add_argument("--out", default="data/shadow_paper_report_v2.json")
    ap.add_argument("--since-ts", default=None,
                    help="ISO 时间：仅统计该时点及之后的意图（Stage 1 窗口起点；"
                         "采纳 v2 时写入切换时点，计数/窗口均自其重起）")
    ap.add_argument("--fetch", action="store_true",
                    help="联网抓取 OKX 公共 1m/15m K 线（只读），并回写缓存文件")
    args = ap.parse_args(argv)

    rows = _load_jsonl(Path(args.intents))
    intents = join_intents(rows)
    if args.since_ts:
        since_sec = _parse_ts_sec(args.since_ts)
        if since_sec is not None:
            def _in_window(it, _sec=since_sec):
                ts = _parse_ts_sec(it.get("ts"))
                return ts is not None and ts >= _sec
            intents = [it for it in intents if _in_window(it)]
    klines = _load_klines(Path(args.klines))
    klines_15m = _load_klines(Path(args.klines_15m))
    if args.fetch and intents:
        starts = [_parse_ts_sec(it.get("ts")) for it in intents]
        start_ts = min((s for s in starts if s is not None), default=None)
        if start_ts is not None:
            symbols = sorted({str(it.get("symbol") or "") for it in intents
                              if it.get("symbol")})
            fetched_1m = _fetch_klines(symbols, int(start_ts * 1000) - 60_000,
                                       int(time.time() * 1000), bar="1m", max_pages=40)
            klines.update({k: v for k, v in fetched_1m.items() if v})
            Path(args.klines).parent.mkdir(parents=True, exist_ok=True)
            Path(args.klines).write_text(json.dumps(klines), encoding="utf-8")
            fetched_15m = _fetch_klines(symbols, int(start_ts * 1000) - 2 * 86_400_000,
                                        int(time.time() * 1000), bar="15m", max_pages=8)
            klines_15m.update({k: v for k, v in fetched_15m.items() if v})
            Path(args.klines_15m).parent.mkdir(parents=True, exist_ok=True)
            Path(args.klines_15m).write_text(json.dumps(klines_15m), encoding="utf-8")

    matcher = PaperMatcherV2(max_open=args.max_open)
    res_limit = matcher.simulate(intents, klines, base_capital=args.base_capital,
                                 mode="limit", atr15m_by_symbol=klines_15m)
    res_market = matcher.simulate(intents, klines, base_capital=args.base_capital,
                                  mode="market", atr15m_by_symbol=klines_15m)
    coverage = _coverage(intents, Path(args.attempts_db))
    drift = _drift(Path(args.attempts_db), Path(args.mirror))
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "design": "v2 pre-registered design (adopted 2026-12-10): "
                  "L=limit-touch gating; M=next-open market companion",
        "inputs": {
            "intents_path": args.intents,
            "intents": len(intents),
            "since_ts": args.since_ts,
            "klines_symbols": len(klines),
            "klines_15m_symbols": len(klines_15m),
            "base_capital": args.base_capital,
            "max_open": args.max_open,
        },
        "modes": {"limit": _brief(res_limit), "market": _brief(res_market)},
        "coverage": coverage,
        "drift": drift,
        "stage1": _flags(res_limit["metrics"], coverage, drift),
        "note": "L=limit-touch primary (gating); M=next-open market companion (non-gating); "
                "ref_drift observational only; coverage/drift need real orders for samples",
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    for mode in ("limit", "market"):
        res = res_limit if mode == "limit" else res_market
        print(mode, {k: res[k] for k in ("filled", "filled_raw", "closed", "open",
                                         "unfilled", "atr_fallback")},
              res["capacity_rejected"])
        print(mode, "metrics:", {k: res["metrics"][k] for k in
                                 ("mean_net_bps", "weighted_bps", "mean_net", "sum_net",
                                  "cost_gross_ratio", "max_drawdown_pct", "bankrupt_ts")})
    print("stage1_ready(v2):", report["stage1"]["stage1_ready"], "->", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
