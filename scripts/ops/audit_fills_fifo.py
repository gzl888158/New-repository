"""r206 只读通用诊断：按OKX实际fills做账户net-mode FIFO，核对本地trades覆盖与偏差。

不写数据库、不用于自动回填。用途：r205只修正了人工核验十笔；本工具量化其余历史
（包括策略归属不明/外部手动/跨策略同symbol FIFO）与交易所实际净PnL的剩余差异。
只有fully_closed的entry order参与；无对应开仓lot的平仓、或窗口开始前遗留仓会显式
报告为unmatched/orphan，不伪造归属。净盈亏=OKX fillPnl+fee，计入开仓fee的FIFO分摊。
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List


ROOT = Path(__file__).resolve().parents[2]


def _num(value: Any) -> float:
    return float(value or 0.0)


def fifo_truth(fills: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """输出按开仓ordId聚合的FIFO真值；输入乱序会先按ts排序。"""
    ordered = sorted(fills, key=lambda f: int(f["ts"]))
    position = collections.defaultdict(float)
    lots = collections.defaultdict(collections.deque)
    truth: Dict[str, Dict[str, Any]] = {}
    orphan: List[Dict[str, Any]] = []
    for fill in ordered:
        inst = str(fill["instId"])
        side = 1 if fill["side"] == "buy" else -1
        size = _num(fill.get("fillSz"))
        if size <= 0:
            raise ValueError("fill size must be positive")
        fee = _num(fill.get("fee"))
        pnl = _num(fill.get("fillPnl"))
        ts = int(fill["ts"])
        order = str(fill.get("ordId") or "")
        if not order:
            raise ValueError("fill missing ordId")
        signed = position[inst]
        closing = min(size, abs(signed)) if signed * side < 0 else 0.0
        opening = size - closing
        remaining_close = closing
        while remaining_close > 1e-12 and lots[inst]:
            lot = lots[inst][0]
            take = min(remaining_close, lot["rem"])
            frac = take / size
            item = truth.setdefault(lot["ord"], {
                "inst": inst, "entry_ts": lot["ts"], "entry_ord": lot["ord"],
                "entry_side": lot["side"], "contracts": 0.0, "closed": 0.0,
                "entry_fee_signed": 0.0, "gross": 0.0, "exit_fee_signed": 0.0,
                "exit_ts": 0, "exit_orders": set(), "exit_fills": 0,
                "open_rem": 0.0,
            })
            item["gross"] += pnl * frac
            item["exit_fee_signed"] += fee * frac
            item["closed"] += take
            item["exit_ts"] = max(item["exit_ts"], ts)
            item["exit_orders"].add(order)
            item["exit_fills"] += 1
            lot["rem"] -= take
            remaining_close -= take
            if lot["rem"] <= 1e-12:
                lots[inst].popleft()
        if remaining_close > 1e-12:
            orphan.append({"inst": inst, "ts": ts, "ordId": order,
                           "contracts_without_entry_lot": remaining_close})
        if opening > 1e-12:
            open_fee = fee * (opening / size)
            lots[inst].append({"ord": order, "rem": opening, "ts": ts, "side": fill["side"]})
            item = truth.setdefault(order, {
                "inst": inst, "entry_ts": ts, "entry_ord": order,
                "entry_side": fill["side"], "contracts": 0.0, "closed": 0.0,
                "entry_fee_signed": 0.0, "gross": 0.0, "exit_fee_signed": 0.0,
                "exit_ts": 0, "exit_orders": set(), "exit_fills": 0,
                "open_rem": 0.0,
            })
            item["contracts"] += opening
            item["entry_fee_signed"] += open_fee
        position[inst] += side * size
    for queue in lots.values():
        for lot in queue:
            item = truth.get(lot["ord"])
            if item is not None:
                item["open_rem"] += lot["rem"]
    for item in truth.values():
        item["net"] = item["gross"] + item["entry_fee_signed"] + item["exit_fee_signed"]
        item["fee_cost"] = abs(item["entry_fee_signed"] + item["exit_fee_signed"])
        item["fully_closed"] = item["closed"] > 0 and abs(item["open_rem"]) < 1e-9
        item["exit_orders"] = sorted(item["exit_orders"])
    return {"truth": truth, "orphan": orphan,
            "remaining": {k: v for k, v in position.items() if abs(v) > 1e-9}}


def compare_local(truth: Dict[str, Any], local_rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    local = {str(r["trade_id"]): r for r in local_rows}
    closed = [t for t in truth.values() if t["fully_closed"]]
    matched = [(t, local[t["entry_ord"]]) for t in closed if t["entry_ord"] in local]
    mismatches = [(t, r) for t, r in matched if abs(t["net"] - _num(r.get("pnl_usdt"))) > 5e-7]
    matched_ids = {r["trade_id"] for _, r in matched}
    return {"closed": len(closed), "matched": matched, "mismatches": mismatches,
            "unlocal": [t for t in closed if t["entry_ord"] not in local],
            "local_not_in_window": [r for tid, r in local.items() if tid not in matched_ids]}


def load_fills(path: str | os.PathLike[str]) -> List[Dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        data = data["data"]
    if not isinstance(data, list) or not data:
        raise ValueError("fills-json must be non-empty list or OKX response with data[]")
    return data


def _dt(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fills-json", required=True)
    parser.add_argument("--db", default=str(ROOT / "data" / "trading.db"))
    parser.add_argument("--json-out", help="可选：写出按entry order的只读真值供复核，不写DB")
    args = parser.parse_args()
    result = fifo_truth(load_fills(args.fills_json))
    truth = result["truth"]
    con = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        comparison = compare_local(truth, (dict(r) for r in con.execute("SELECT * FROM trades")))
    finally:
        con.close()
    closed = [t for t in truth.values() if t["fully_closed"]]
    matched = comparison["matched"]
    mismatch = comparison["mismatches"]
    print("READ_ONLY_FIFO_AUDIT entry_orders=" + str(len(result["truth"])) + " closed_entries=" + str(len(closed)))
    print("orphan_closings=" + str(len(result["orphan"])) + " remaining_open=" + json.dumps(result["remaining"]))
    print("fully_closed_actual_net=" + format(sum(t["net"] for t in closed), "+.8f")
          + " gross=" + format(sum(t["gross"] for t in closed), "+.8f")
          + " fee_cost=" + format(sum(t["fee_cost"] for t in closed), ".8f"))
    print("local_matched=" + str(len(matched))
          + " reconciled_equal=" + str(len(matched) - len(mismatch))
          + " mismatches_gt_5e_7=" + str(len(mismatch))
          + " unlocal_closed=" + str(len(comparison["unlocal"])))
    print("matched_actual_net=" + format(sum(t["net"] for t, r in matched), "+.8f")
          + " local_pnl_usdt=" + format(sum(_num(r.get("pnl_usdt")) for t, r in matched), "+.8f")
          + " local_minus_actual=" + format(sum(_num(r.get("pnl_usdt")) - t["net"] for t, r in matched), "+.8f"))
    print("\nMISMATCHES (true FIFO net vs local trades.pnl_usdt):")
    for item, row in sorted(mismatch, key=lambda pair: pair[0]["entry_ts"]):
        print(f"{_dt(item['entry_ts'])} -> {_dt(item['exit_ts'])} {item['inst']} {item['entry_ord']} "
              f"{row.get('strategy_name')} {row.get('direction')} contracts={item['closed']:.8g} "
              f"actual_net={item['net']:+.8f} local={_num(row.get('pnl_usdt')):+.8f} "
              f"local_minus_actual={_num(row.get('pnl_usdt'))-item['net']:+.8f} {row.get('exit_reason')}")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\nTRUTH_JSON_WRITTEN=" + str(Path(args.json_out)))
    print("\nNO_DATABASE_CHANGES: read-only diagnostic; uncertain/unlocal entries are not auto-attributed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
