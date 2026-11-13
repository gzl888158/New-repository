"""账本重建：以交易所账单为准，找出本地缺失的已平仓记录并生成补录清单。

背景：11-13 发现订单被巡检误判为 rejected 后，真实成交未落库，导致本地已实现盈亏
高估（交易所 -12.78 / 本地 +6.29）。本脚本按 ordId 对比「交易所平仓账单」与
「trade_records」，列出缺失记录；`--apply` 会先备份数据库再补录，可重复执行（幂等）。

用法：
  python scripts/ops/pnl_rebuild.py --days 30           # 只核对，输出缺失清单
  python scripts/ops/pnl_rebuild.py --days 30 --apply    # 备份并补录缺失记录
"""
import argparse
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

DB = ROOT / "data" / "trading.db"
BACKUP_DIR = ROOT / "data" / "backups"

CLOSE_SUBTYPES = {"5", "6"}  # 5=平多 6=平空


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _load_missing(days: int) -> list:
    from configs.settings import load_config
    from core.okx_client import OKXClient

    client = OKXClient(load_config())
    cutoff = int((datetime.now() - timedelta(days=days)).timestamp() * 1000)
    bills = client.get_all_bills_paginated(bill_type="2", max_pages=30) or []

    grouped = {}
    for b in bills:
        if int(_f(b.get("ts"), 0)) < cutoff:
            continue
        if str(b.get("subType")) not in CLOSE_SUBTYPES and not b.get("pnl"):
            continue
        ord_id = b.get("ordId") or b.get("tradeId") or b.get("billId")
        if not ord_id:
            continue
        g = grouped.setdefault(ord_id, {
            "ord_id": ord_id, "tradeId": b.get("tradeId", ""), "symbol": b.get("instId", ""),
            "pnl": 0.0, "fee": 0.0, "qty": 0.0, "px": 0.0, "ts": b.get("ts", "0"),
            "sub_type": str(b.get("subType")),
        })
        g["pnl"] += _f(b.get("pnl"))
        g["fee"] += abs(_f(b.get("fee")))
        g["qty"] += abs(_f(b.get("sz")))
        g["px"] = _f(b.get("px")) or g["px"]

    conn = sqlite3.connect(str(DB))
    local_ids = {r[0] for r in conn.execute("SELECT id FROM trade_records")}
    # 二次去重：同标的、收盘时间 ±120s 内已有记录则视为已入账，避免不同 id 口径重复补录
    local_marks = [(r[0], int(_f(r[1], 0))) for r in conn.execute(
        "SELECT symbol, strftime('%s', close_time) FROM trade_records WHERE close_time IS NOT NULL")]
    conn.close()

    missing = []
    for k, v in grouped.items():
        if k in local_ids or (v.get("tradeId") and v["tradeId"] in local_ids):
            continue
        ts_sec = int(_f(v["ts"], 0)) // 1000
        if any(s == v["symbol"] and abs(t - ts_sec) <= 120 for s, t in local_marks):
            continue
        missing.append(v)
    missing.sort(key=lambda x: x["ts"])
    return missing


def _apply(rows: list) -> int:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup = BACKUP_DIR / f"trading_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    shutil.copy2(DB, backup)
    print(f"BACKUP {backup}")

    conn = sqlite3.connect(str(DB))
    inserted = 0
    for r in rows:
        close_dt = datetime.fromtimestamp(int(_f(r["ts"], 0)) / 1000.0)
        side = "long" if r["sub_type"] == "5" else "short"
        cur = conn.execute(
            "INSERT OR IGNORE INTO trade_records "
            "(id, symbol, strategy_name, side, order_type, quantity, price, filled_price, "
            " pnl, pnl_percent, status, create_time, close_time, exit_reason, fees, trace_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["ord_id"], r["symbol"], "bill_backfill", side, "market", r["qty"], r["px"], r["px"],
             r["pnl"], 0.0, "closed", close_dt, close_dt, "bill_backfill", r["fee"], "pnl_rebuild"),
        )
        inserted += cur.rowcount if cur.rowcount > 0 else 0
    conn.commit()
    conn.close()
    return inserted


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    rows = _load_missing(args.days)
    total_pnl = sum(r["pnl"] for r in rows)
    print(f"MISSING {len(rows)} rows, pnl_sum={total_pnl:.4f} (days={args.days})")
    for r in rows[:15]:
        ts = datetime.fromtimestamp(int(_f(r["ts"], 0)) / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
        print(f"  {ts} {r['symbol']:<18} pnl={r['pnl']:+.4f} fee={r['fee']:.4f} ord={r['ord_id']}")

    if not args.apply:
        print("DRY_RUN: 未写库；确认后用 --apply 补录")
        return 0
    if not rows:
        print("NOTHING_TO_APPLY")
        return 0
    print(f"APPLIED {_apply(rows)} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
