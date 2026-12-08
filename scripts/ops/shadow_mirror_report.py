"""r133 纸面镜像验收报告：影子账本 vs 真实订单/成交（只读）。

验收口径（B2-④）：
- shadow 模式：交易所零委托率 = 影子行对应的 orders.db 行均为 rejected/shadow_mode；
- mirror 模式：记录覆盖率 = 有影子行的 trace 中，orders.db 存在 placed/filled 行的比例；
- 执行漂移：影子价 vs fill_quality.filled_price 的 bp 漂移（p50/p90），衡量门禁链末端价格时效。

用法：
  python scripts/ops/shadow_mirror_report.py                    # 默认近 7 天
  python scripts/ops/shadow_mirror_report.py --since-hours 24
"""
import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _pct(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    k = (len(v) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default=str(ROOT / "data" / "shadow_mirror.jsonl"))
    ap.add_argument("--orders-db", default=str(ROOT / "data" / "orders.db"))
    ap.add_argument("--trading-db", default=str(ROOT / "data" / "trading.db"))
    ap.add_argument("--since-hours", type=float, default=7 * 24)
    args = ap.parse_args()

    cutoff = datetime.now() - timedelta(hours=args.since_hours)
    rows = []
    p = Path(args.path)
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            try:
                if datetime.fromisoformat(r.get("ts", "")) >= cutoff:
                    rows.append(r)
            except Exception:
                continue

    by_mode = {}
    for r in rows:
        by_mode.setdefault(r.get("mode", "?"), []).append(r)
    print(f"shadow_mirror rows (last {args.since_hours:.0f}h): {len(rows)} modes={ {k: len(v) for k, v in by_mode.items()} }")

    oconn = sqlite3.connect(f"file:{args.orders_db}?mode=ro", uri=True)
    oconn.row_factory = sqlite3.Row
    tconn = sqlite3.connect(f"file:{args.trading_db}?mode=ro", uri=True)

    shadow = by_mode.get("shadow", [])
    if shadow:
        suppressed = 0
        still_live = []
        for r in shadow:
            row = oconn.execute(
                "SELECT status, reject_reason, exchange_order_id FROM orders WHERE trace_id=?",
                (r.get("trace_id", ""),),
            ).fetchone()
            if row and row["status"] == "rejected" and (row["reject_reason"] or "") == "shadow_mode":
                suppressed += 1
            else:
                still_live.append(r.get("trace_id"))
        print(f"[shadow] zero-exchange check: {suppressed}/{len(shadow)} "
              f"= {suppressed / len(shadow):.1%} suppressed (target 100%)")
        if still_live:
            print(f"  !! not suppressed: {still_live[:5]}")

    mirror = by_mode.get("mirror", [])
    if mirror:
        matched = 0
        drifts = []
        missing = []
        for r in mirror:
            row = oconn.execute(
                "SELECT status, exchange_order_id FROM orders WHERE trace_id=?",
                (r.get("trace_id", ""),),
            ).fetchone()
            if not row or row["status"] in ("init", "rejected"):
                missing.append(r.get("trace_id"))
                continue
            matched += 1
            ex_id = row["exchange_order_id"] or ""
            if ex_id:
                fq = tconn.execute(
                    "SELECT filled_price FROM fill_quality WHERE order_id=? ORDER BY id DESC LIMIT 1",
                    (ex_id,),
                ).fetchone()
                px = float(r.get("price") or 0)
                if fq and fq[0] and px > 0:
                    drifts.append(abs(float(fq[0]) - px) / px * 10000.0)
        print(f"[mirror] placed-coverage: {matched}/{len(mirror)} = {matched / len(mirror):.1%} "
              f"(missing={len(missing)})")
        if drifts:
            print(f"[mirror] price drift vs fill: n={len(drifts)} p50={_pct(drifts, 50):.1f}bp "
                  f"p90={_pct(drifts, 90):.1f}bp max={max(drifts):.1f}bp")
        else:
            print("[mirror] price drift: no matched fills yet")
    if not rows:
        print("(empty ledger — mirror MVP is installed but was never enabled; acceptance run pending)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
