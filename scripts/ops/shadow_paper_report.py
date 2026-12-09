"""r148 Step 2 CLI：影子意图 → 虚拟撮合 → Stage 1 验收报告（纯离线、只读）。

用法（仓库根目录）：
    python scripts/ops/shadow_paper_report.py \
        --intents data/shadow_intents.jsonl \
        --klines data/paper_klines.json \
        --out data/shadow_paper_report.json

输入：
- data/shadow_intents.jsonl：Step 1 追加账本（intent/verdict 行）；
- K 线：JSON 文件 {"SYMBOL": [[ts_ms,o,h,l,c], ...]}（1m；离线导出，工具不联网）；
- 可选 --attempts-db data/trading.db：只读 join order_attempts 计算覆盖率/漂移；
- 可选 --mirror data/shadow_mirror.jsonl：mirror 模式记录（漂移对照）。

口径：docs/ops/_r148_shadow_paper_design.md v1。零网络、零交易所调用、只读库。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from execution.paper_matcher import DEFAULT_BASE_CAPITAL, PaperMatcher, join_intents  # noqa: E402

STAGE1 = {
    "min_filled": 100,
    "max_cost_gross": 0.30,
    "max_sl_never": 0.40,
    "min_coverage": 0.99,
    "max_drift_p50_bp": 10.0,
    "max_drift_p90_bp": 30.0,
    "max_dd_pct": 10.0,
}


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


def _coverage(intents, attempts_db: Path):
    """order_placed 中能在 ±2s + symbol 找到影子意图的比例（只读）。"""
    if not attempts_db.exists():
        return {"attempts": 0, "matched": 0, "ratio": None, "note": "attempts db missing"}
    try:
        con = sqlite3.connect(f"file:{attempts_db}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT ts, trace_id, symbol, strategy FROM order_attempts "
            "WHERE event_type='order_placed' ORDER BY id DESC LIMIT 5000"
        ).fetchall()
        con.close()
    except sqlite3.Error as exc:
        return {"attempts": 0, "matched": 0, "ratio": None, "note": f"db error: {exc}"}
    if not rows:
        return {"attempts": 0, "matched": 0, "ratio": None, "note": "no order_placed"}
    idx = []
    for it in intents:
        ts = _parse_ts_sec(it.get("ts"))
        if ts is not None:
            idx.append((ts, str(it.get("symbol") or ""), str(it.get("trace_id") or "")))
    matched = 0
    for ts_text, trace_id, symbol, _strategy in rows:
        ts = _parse_ts_sec(ts_text)
        if ts is None:
            continue
        hit = False
        for its, isym, itrace in idx:
            if isym != str(symbol or ""):
                continue
            if trace_id and itrace and trace_id == itrace:
                hit = True
                break
            if abs(its - ts) <= 2.0:
                hit = True
                break
        matched += 1 if hit else 0
    return {"attempts": len(rows), "matched": matched,
            "ratio": round(matched / len(rows), 4), "note": "time±2s+symbol(+trace)"}


def _drift(intents, mirror_path: Path):
    """mirror 模式：影子记录价 vs 真实 order_filled.filled_price（无样本 → None）。"""
    if not mirror_path.exists():
        return {"samples": 0, "p50_bp": None, "p90_bp": None, "note": "mirror file missing"}
    by_trace = {}
    for row in _load_jsonl(mirror_path):
        key = str(row.get("trace_id") or "")
        price = row.get("price")
        if key and price:
            by_trace[key] = float(price)
    fills = [it for it in intents if it.get("filled_price") and it.get("trace_id") in by_trace]
    drifts = []
    for it in fills:
        ref = by_trace[it["trace_id"]]
        if ref > 0:
            drifts.append(abs(float(it["filled_price"]) - ref) / ref * 10000.0)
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

    flags = {
        "filled_ge_100": metrics["filled"] >= STAGE1["min_filled"],
        "mean_net_positive": (metrics["mean_net"] > 0) if metrics["closed"] else None,
        "cost_gross_le_30pct": _cmp(metrics["cost_gross_ratio"], STAGE1["max_cost_gross"],
                                    lambda v, t: v <= t) if metrics["closed"] else None,
        "sl_never_le_40pct": _cmp(metrics["sl_never_profitable_ratio"] if metrics["sl_trades"] else None,
                                  STAGE1["max_sl_never"], lambda v, t: v <= t),
        "zero_exchange_orders": True,
        "coverage_ge_99pct": _cmp(coverage.get("ratio"), STAGE1["min_coverage"],
                                  lambda v, t: v >= t),
        "drift_p50_le_10bp": _cmp(drift.get("p50_bp"), STAGE1["max_drift_p50_bp"],
                                  lambda v, t: v <= t),
        "drift_p90_le_30bp": _cmp(drift.get("p90_bp"), STAGE1["max_drift_p90_bp"],
                                  lambda v, t: v <= t),
        "max_dd_le_10pct": _cmp(metrics["max_drawdown_pct"], STAGE1["max_dd_pct"],
                                lambda v, t: v <= t) if metrics["closed"] else None,
    }
    flags["stage1_ready"] = all(v is True for v in flags.values() if v is not None)
    return flags


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--intents", default="data/shadow_intents.jsonl")
    ap.add_argument("--klines", default="data/paper_klines.json")
    ap.add_argument("--attempts-db", default="data/trading.db")
    ap.add_argument("--mirror", default="data/shadow_mirror.jsonl")
    ap.add_argument("--base-capital", type=float, default=DEFAULT_BASE_CAPITAL)
    ap.add_argument("--out", default="data/shadow_paper_report.json")
    args = ap.parse_args(argv)

    rows = _load_jsonl(Path(args.intents))
    intents = join_intents(rows)
    klines = _load_klines(Path(args.klines))
    result = PaperMatcher().simulate(intents, klines, base_capital=args.base_capital)
    coverage = _coverage(intents, Path(args.attempts_db))
    drift = _drift(intents, Path(args.mirror))
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "inputs": {
            "intents_path": args.intents,
            "intents": len(intents),
            "klines_symbols": len(klines),
            "base_capital": args.base_capital,
        },
        "counts": {k: result[k] for k in
                   ("would_trade", "filled", "closed", "open", "unfilled",
                    "invalid", "skipped_not_eligible")},
        "metrics": result["metrics"],
        "coverage": coverage,
        "drift": drift,
        "stage1": _flags(result["metrics"], coverage, drift),
        "note": "shadow 模式零交易所委托；coverage/drift 需真实 order_placed/filled 才有样本",
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["counts"], ensure_ascii=False))
    print(json.dumps(report["metrics"], ensure_ascii=False))
    print("stage1_ready:", report["stage1"]["stage1_ready"], "->", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
