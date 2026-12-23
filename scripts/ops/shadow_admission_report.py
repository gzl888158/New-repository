"""r219：被拒开仓候选的离线反事实报告（只读JSONL+OKX公共K线，零下单/零鉴权）。

仅研究：按信号价计算不同horizon方向收益与MFE/MAE，扣统一成本bps；不是实盘收益或下单指令。
"""
from __future__ import annotations
import argparse, json, math, statistics, sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# r222: 直接 `python scripts/ops/...py` 时sys.path[0]是scripts/ops，补repo root以导入scripts.*。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_rows(path):
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except (ValueError, TypeError):
                continue
            if row.get("schema") == "shadow_admission.v1":
                rows.append(row)
    return rows


def _ts_ms(row):
    return int(datetime.fromisoformat(row["ts"]).timestamp() * 1000)


def dedupe_episodes(rows, gap_seconds):
    """同一(策略,标的,方向,拒绝原因)相邻信号间隔<=gap视为同一episode，仅保留首条。"""
    if not gap_seconds or gap_seconds <= 0:
        return list(rows)
    groups = defaultdict(list)
    for row in rows:
        groups[(row.get("strategy"), row.get("symbol"), row.get("direction"),
                row.get("reject_reason"))].append(row)
    kept = []
    for items in groups.values():
        items.sort(key=_ts_ms)
        last = None
        for row in items:
            stamp = _ts_ms(row)
            if last is None or stamp - last > gap_seconds * 1000:
                kept.append(row)
                last = stamp
    kept.sort(key=_ts_ms)
    return kept


def outcome(row, candles, horizon_min, cost_bps, max_deviation_bps=None):
    """固定signal价参考、1m high/low测MFE/MAE、horizon末close算费后方向收益(bps)。"""
    if row.get("direction") not in ("long", "short"):
        return None
    ref = float(row.get("price") or 0)
    start = _ts_ms(row)
    end = start + horizon_min * 60_000
    # 只使用在horizon内已收盘的1m bar，未成熟信号不计ready，防止短窗/后视偏差。
    window = [c for c in candles if start < int(c[0]) and int(c[0]) + 60_000 <= end]
    if ref <= 0 or not window or int(window[-1][0]) < end - 120_000:
        return {"ready": False, "horizon_min": horizon_min}
    deviation_bps = None
    if max_deviation_bps is not None:
        # r223：报价须与信号发生时1m开盘价同一可交易水平；陈旧网格锚点不得进反事实。
        bar = next((c for c in candles if int(c[0]) <= start < int(c[0]) + 60_000), None)
        if bar is None or float(bar[1]) <= 0:
            return {"ready": False, "horizon_min": horizon_min}
        deviation_bps = abs(ref / float(bar[1]) - 1.0) * 10000.0
        if deviation_bps > max_deviation_bps:
            return {"ready": False, "horizon_min": horizon_min}
    sign = 1.0 if row["direction"] == "long" else -1.0
    highs = [float(c[2]) for c in window]
    lows = [float(c[3]) for c in window]
    close = float(window[-1][4])
    gross_bps = sign * (close / ref - 1.0) * 10000.0
    mfe_bps = (max(highs) / ref - 1.0) * 10000.0 if sign > 0 else (ref / min(lows) - 1.0) * 10000.0
    mae_bps = (min(lows) / ref - 1.0) * 10000.0 if sign > 0 else (ref / max(highs) - 1.0) * 10000.0
    net = gross_bps - float(cost_bps)
    return {"ready": True, "horizon_min": horizon_min, "gross_bps": gross_bps,
            "net_bps": net, "mfe_bps": mfe_bps, "mae_bps": mae_bps, "net_win": net > 0,
            "signal_deviation_bps": deviation_bps}


def summarize(outcomes):
    groups = defaultdict(list)
    for row, out in outcomes:
        for key in (("strategy_reason", row.get("strategy"), row.get("reject_reason")),
                    ("strategy_symbol", row.get("strategy"), row.get("symbol"))):
            groups[key].append(out)
    report = {}
    for (kind, a, b), vals in groups.items():
        ready = [v for v in vals if v.get("ready")]
        if not ready:
            report[f"{kind}|{a}|{b}"] = {"n": len(vals), "ready": 0}
            continue
        nets = [v["net_bps"] for v in ready]
        report[f"{kind}|{a}|{b}"] = {
            "n": len(vals), "ready": len(ready), "net_mean_bps": statistics.mean(nets),
            "net_median_bps": statistics.median(nets), "net_win_rate": sum(n > 0 for n in nets) / len(nets),
            "mfe_mean_bps": statistics.mean(v["mfe_bps"] for v in ready),
            "mae_mean_bps": statistics.mean(v["mae_bps"] for v in ready),
            "horizon_min": ready[0]["horizon_min"],
        }
    return report


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=str(ROOT / "data" / "shadow_admission.jsonl"))
    ap.add_argument("--out", default=str(ROOT / "data" / "shadow_admission_report.json"))
    ap.add_argument("--horizon", type=int, default=30)
    ap.add_argument("--cost-bps", type=float, default=20.0)
    ap.add_argument("--dedupe-gap-min", type=float, default=0.0,
                    help="r223：同键重复信号<=该分钟数合并为episode仅首条；0关闭")
    ap.add_argument("--max-signal-deviation-bps", type=float, default=None,
                    help="r223：信号价相对信号分钟开盘价偏差上限；超限陈旧报价不计ready")
    ap.add_argument("--klines-json", help="离线测试：{symbol:[[ts,o,h,l,c],...]}")
    args = ap.parse_args(argv)
    rows = load_rows(args.input)
    if not rows:
        print("no shadow admission rows"); return 0
    input_rows = len(rows)
    rows = dedupe_episodes(rows, args.dedupe_gap_min * 60.0)
    if args.klines_json:
        klines = json.loads(Path(args.klines_json).read_text(encoding="utf-8"))
    else:
        from scripts.ops.shadow_paper_report_v2 import _fetch_klines
        stamps = [_ts_ms(r) for r in rows]
        klines = _fetch_klines(sorted({r["symbol"] for r in rows}), min(stamps) - 60_000,
                               max(stamps) + (args.horizon + 2) * 60_000)
    outcomes = []
    for row in rows:
        out = outcome(row, klines.get(row.get("symbol"), []), args.horizon, args.cost_bps,
                      args.max_signal_deviation_bps)
        if out is not None:
            outcomes.append((row, out))
    report = {"schema": "shadow_admission_report.v1", "input_rows": input_rows,
              "dedupe_gap_min": args.dedupe_gap_min, "rows": len(rows), "evaluated": len(outcomes),
              "max_signal_deviation_bps": args.max_signal_deviation_bps,
              "horizon_min": args.horizon, "cost_bps": args.cost_bps,
              "research_only": True, "groups": summarize(outcomes)}
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"rows={len(rows)} evaluated={len(outcomes)} out={args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
