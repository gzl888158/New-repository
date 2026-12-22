"""r205：仅按已人工核验的OKX fills对账批次回填真实已实现PnL（默认只读）。

背景：r203以OKX /api/v5/trade/fills核对最近十笔真实自动开仓，发现本地
trades.pnl_usdt/trade_records.pnl/fees/win分别混入模型成本、单边费、毛/净混用。
本工具不猜价格、不拉行情、不重放任意策略：只在VERIFIED_ROUNDTRIPS显式列出的
开仓order、平仓orders上汇总交易所真实fillPnl与fee；任一order缺失或数量不守恒即
整批fail-closed，不写库。--apply必须提供尚不存在的独立备份路径，单事务只改白名单。

真实净盈亏 = 全部开平仓 fillPnl 之和 + 全部 fee 之和（OKX fee 负数=成本）。
适用批次均无资金费；真实成交价/手续费已包含执行滑点，故把原模型估算的
slippage_cost/funding_cost/spread_cost清零，避免二次计入。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List


ROOT = Path(__file__).resolve().parents[2]


VERIFIED_ROUNDTRIPS: Dict[str, Dict[str, Any]] = {
    # trade_id = 交易所开仓order id；exit_orders为实际成交的平仓order ids。
    "4205638834493042689": {
        "label": "T1 trend XRP short", "symbol": "XRP-USDT-SWAP", "contract_value": 100.0,
        "leverage": 2, "exit_orders": ["4205649777297960961", "4205652345654849543"]},
    "4205527015153709057": {
        "label": "H1 HLS SUI short", "symbol": "SUI-USDT-SWAP", "contract_value": 1.0,
        "leverage": 20, "exit_orders": ["4205581883092480008"]},
    "4205376196471140353": {
        "label": "H2 HLS SUI long", "symbol": "SUI-USDT-SWAP", "contract_value": 1.0,
        "leverage": 20, "exit_orders": ["4205473856175714308"]},
    "4205302724579536897": {
        "label": "H3 HLS SUI short", "symbol": "SUI-USDT-SWAP", "contract_value": 1.0,
        "leverage": 20, "exit_orders": ["4205368730375139329"]},
    "4205208775122726913": {
        "label": "H4 HLS SUI long", "symbol": "SUI-USDT-SWAP", "contract_value": 1.0,
        "leverage": 20, "exit_orders": ["4205209577509859329"]},
    "4205199901284085761": {
        "label": "H5 HLS ARB long", "symbol": "ARB-USDT-SWAP", "contract_value": 10.0,
        "leverage": 20, "exit_orders": ["4205200424766779393"]},
    "4205151603605090305": {
        "label": "H6 HLS ARB long", "symbol": "ARB-USDT-SWAP", "contract_value": 10.0,
        "leverage": 20, "exit_orders": ["4205151876201295873"]},
    "4205128581573750793": {
        "label": "T2 trend XRP short", "symbol": "XRP-USDT-SWAP", "contract_value": 100.0,
        "leverage": 2, "exit_orders": ["4205129488684265473"]},
    "4205090333782683649": {
        "label": "T3 trend XRP short", "symbol": "XRP-USDT-SWAP", "contract_value": 100.0,
        "leverage": 2, "exit_orders": ["4205094430074187777", "4205100551409217537"]},
    "4204607755418054657": {
        "label": "T4 trend XRP short", "symbol": "XRP-USDT-SWAP", "contract_value": 100.0,
        "leverage": 2, "exit_orders": ["4204608678903132161"]},
    # r215：r212实盘保存的OKX fills（2026-12-22）逐order核验的三笔，只扩白名单。
    "4207827395711578113": {
        "label": "r215 D1 trend XRP short", "symbol": "XRP-USDT-SWAP", "contract_value": 100.0,
        "leverage": 2, "exit_orders": ["4207828451803770881"]},
    "4208218871478071297": {
        "label": "r215 D2 trend SUI short", "symbol": "SUI-USDT-SWAP", "contract_value": 1.0,
        "leverage": 2, "exit_orders": ["4208220198589411329", "4208221469664849921"]},
    "4208490016219574273": {
        "label": "r215 D3 trend SUI short", "symbol": "SUI-USDT-SWAP", "contract_value": 1.0,
        "leverage": 2, "exit_orders": ["4208490611441643521"]},
    # r220：r217自然ARB趋势仓（部分TP+最终TP），OKX fills逐order核验的真实成交。
    "4208908299091554305": {
        "label": "r220 ARB trend short partial TP", "symbol": "ARB-USDT-SWAP", "contract_value": 10.0,
        "leverage": 2,
        "exit_orders": ["4208911851834814465", "4208941555526643713", "4209010298088828929"]},
}

# r205：这十笔的真实归因事件＝交易所开仓order在orders.db登记的trace（不是后续平仓事件）。
# 回填前T4 trades.trace_id误指向平仓事件evt-mxwhcsro-01107；统一以开仓事件为准。
ENTRY_TRACES: Dict[str, str] = {
    "4205638834493042689": "evt-mxwzmic9-00257",
    "4205527015153709057": "evt-mxwxmzaf-00221",
    "4205376196471140353": "evt-mxwuywyo-00147",
    "4205302724579536897": "evt-mxwto2iy-00066",
    "4205208775122726913": "evt-mxwrzz1q-00132",
    "4205199901284085761": "evt-mxwrujdo-00123",
    "4205151603605090305": "evt-mxwqzosz-00069",
    "4205128581573750793": "evt-mxwqktge-00047",
    "4205090333782683649": "evt-mxwpwda5-00007",
    "4204607755418054657": "evt-mxwhby8p-01106",
    "4207827395711578113": "evt-mxy2gjrf-00002",
    "4208218871478071297": "evt-mxy9e9m1-00006",
    "4208490016219574273": "evt-mxye7mot-00006",
    "4208908299091554305": "evt-mxyln19s-00007",
}


def _num(value: Any) -> float:
    return float(value or 0.0)


def _ts(ms: Any, sep: str = "T") -> str:
    return datetime.fromtimestamp(int(ms) / 1000.0).strftime(f"%Y-%m-%d{sep}%H:%M:%S.%f")


def index_fills(fills: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    by_order: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for fill in fills:
        order_id = str(fill.get("ordId") or "")
        if not order_id:
            raise ValueError("fill missing ordId")
        by_order[order_id].append(fill)
    return dict(by_order)


def _order_totals(fills: List[Dict[str, Any]]) -> Dict[str, Any]:
    size = sum(_num(f.get("fillSz")) for f in fills)
    if size <= 0:
        raise ValueError("non-positive fill size")
    notional_price = sum(_num(f.get("fillPx")) * _num(f.get("fillSz")) for f in fills)
    timestamps = [int(f["ts"]) for f in fills]
    return {
        "size": size, "avg_price": notional_price / size,
        "gross": sum(_num(f.get("fillPnl")) for f in fills),
        "fee": sum(_num(f.get("fee")) for f in fills),
        "count": len(fills), "first_ts": min(timestamps), "last_ts": max(timestamps),
        "_fills": fills,
    }


def summarize_roundtrip(by_order: Dict[str, List[Dict[str, Any]]], trade_id: str,
                        spec: Dict[str, Any]) -> Dict[str, Any]:
    entry = by_order.get(trade_id) or []
    if not entry:
        raise ValueError(f"{trade_id}: missing entry fills")
    exits: List[Dict[str, Any]] = []
    for exit_id in spec["exit_orders"]:
        part = by_order.get(exit_id) or []
        if not part:
            raise ValueError(f"{trade_id}: missing exit fills {exit_id}")
        exits.extend(part)
    all_fills = entry + exits
    symbols = {str(f.get("instId") or "") for f in all_fills}
    if symbols != {spec["symbol"]}:
        raise ValueError(f"{trade_id}: symbol mismatch {sorted(symbols)}")
    sides = {str(f.get("side") or "") for f in entry}
    if len(sides) != 1:
        raise ValueError(f"{trade_id}: ambiguous entry sides {sorted(sides)}")
    entry_side = next(iter(sides))
    if any(str(f.get("side") or "") == entry_side for f in exits):
        raise ValueError(f"{trade_id}: exit side equals entry side")
    ei, ex = _order_totals(entry), _order_totals(exits)
    if abs(ei["size"] - ex["size"]) > max(1e-9, ei["size"] * 1e-9):
        raise ValueError(f"{trade_id}: size mismatch entry={ei['size']} exits={ex['size']}")
    if ex["first_ts"] < ei["first_ts"] or ex["last_ts"] < ei["last_ts"]:
        raise ValueError(f"{trade_id}: exit timestamps precede entry")
    quantity = ei["size"] * float(spec["contract_value"])
    notional = ei["avg_price"] * quantity
    leverage = float(spec["leverage"])
    margin = notional / leverage
    fee_signed = ei["fee"] + ex["fee"]
    net = ei["gross"] + ex["gross"] + fee_signed
    return {
        "trade_id": trade_id, "label": spec["label"], "symbol": spec["symbol"],
        "entry_trace_id": ENTRY_TRACES.get(trade_id) or spec.get("entry_trace_id", ""),
        "entry_side": entry_side, "entry_price": ei["avg_price"], "exit_price": ex["avg_price"],
        "entry_size_contracts": ei["size"], "quantity": quantity, "notional": notional,
        "margin": margin, "leverage": int(leverage), "entry_fills": ei["count"],
        "exit_fills": ex["count"], "entry_fee": ei["fee"], "exit_fee": ex["fee"],
        "gross_pnl": ei["gross"] + ex["gross"], "fee_cost": abs(fee_signed),
        "net_pnl": net,
        "entry_fee_cost": abs(ei["fee"]), "exit_fee_cost": abs(ex["fee"]),
        # r208: TradeJournal口径为平仓腿增量（开仓费开仓时已扣权益）。权威fill口径下
        # 增量=gross+exit_fee_signed；全往返净仍单独保留在net_pnl，不能混写进增量字段。
        "incremental_pnl": ei["gross"] + ex["gross"] + ex["fee"],
        "win": int(ei["gross"] + ex["gross"] + ex["fee"] > 0),
        "pnl_ratio": (ei["gross"] + ex["gross"] + ex["fee"]) / notional,
        "pnl_percent": (ei["gross"] + ex["gross"] + ex["fee"]) / margin * 100.0,
        "entry_time": _ts(ei["first_ts"]), "exit_time": _ts(ex["last_ts"]),
    }


def compute_truth(fills: Iterable[Dict[str, Any]],
                  specs: Dict[str, Dict[str, Any]] | None = None) -> List[Dict[str, Any]]:
    specs = specs or VERIFIED_ROUNDTRIPS
    by_order = index_fills(fills)
    return [summarize_roundtrip(by_order, trade_id, spec)
            for trade_id, spec in specs.items()]


def load_fills(path: str | os.PathLike[str]) -> List[Dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        data = data["data"]
    if not isinstance(data, list) or not data:
        raise ValueError("fills-json must be a non-empty list or OKX response with data[]")
    return data


def _backup_database(db_path: str | os.PathLike[str], backup_to: str | os.PathLike[str]) -> None:
    target = Path(backup_to)
    if target.exists():
        raise FileExistsError(f"backup already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _trades_update(truth: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "entry_price": truth["entry_price"], "exit_price": truth["exit_price"],
        "quantity": truth["quantity"], "entry_time": truth["entry_time"],
        "exit_time": truth["exit_time"], "pnl_usdt": truth["incremental_pnl"],
        "fees": truth["exit_fee_cost"], "pnl": truth["pnl_ratio"], "win": truth["win"],
        "direction_gross_pnl_usdt": truth["gross_pnl"], "direction_realized": 1,
        "slippage_cost": 0.0, "funding_cost": 0.0, "spread_cost": 0.0,
        "trace_id": truth["entry_trace_id"],
        "trade_id": truth["trade_id"],
    }


def _records_update(truth: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "quantity": truth["quantity"], "pnl": truth["incremental_pnl"], "fees": truth["fee_cost"],
        "filled_price": truth["exit_price"],
        "pnl_percent": truth["pnl_percent"], "margin": truth["margin"],
        "leverage": truth["leverage"], "create_time": truth["entry_time"].replace("T", " "),
        "close_time": truth["exit_time"].replace("T", " "),
        "slippage_cost": 0.0, "funding_cost": 0.0, "spread_cost": 0.0,
        "trace_id": truth["entry_trace_id"],
        "id": truth["trade_id"],
    }


def reconcile_database(db_path: str | os.PathLike[str], truth: List[Dict[str, Any]],
                       apply: bool = False, backup_to: str | os.PathLike[str] | None = None) -> Dict[str, Any]:
    con = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    audit = []
    try:
        for item in truth:
            old_trade = con.execute("SELECT * FROM trades WHERE trade_id=?", (item["trade_id"],)).fetchone()
            old_record = con.execute("SELECT * FROM trade_records WHERE id=?", (item["trade_id"],)).fetchone()
            if old_trade is None or old_record is None:
                raise ValueError(f"{item['trade_id']}: missing local trades/trade_records row")
            audit.append({"truth": item, "old_trade": dict(old_trade), "old_record": dict(old_record),
                          "trades_update": _trades_update(item), "records_update": _records_update(item)})
    finally:
        con.close()
    if not apply:
        return {"applied": False, "backup": None, "rows": audit}
    if not backup_to:
        raise ValueError("--apply requires --backup-to")
    _backup_database(db_path, backup_to)
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        con.execute("BEGIN IMMEDIATE")
        for item in audit:
            cur = con.execute("""
                UPDATE trades SET entry_price=:entry_price, exit_price=:exit_price,
                    quantity=:quantity, entry_time=:entry_time, exit_time=:exit_time,
                    pnl_usdt=:pnl_usdt, fees=:fees, pnl=:pnl, win=:win,
                    direction_gross_pnl_usdt=:direction_gross_pnl_usdt, direction_realized=:direction_realized,
                    slippage_cost=:slippage_cost, funding_cost=:funding_cost, spread_cost=:spread_cost,
                    trace_id=:trace_id
                WHERE trade_id=:trade_id
            """, item["trades_update"])
            if cur.rowcount != 1:
                raise RuntimeError(f"trades rowcount {cur.rowcount} for {item['truth']['trade_id']}")
            cur = con.execute("""
                UPDATE trade_records SET quantity=:quantity, pnl=:pnl, fees=:fees,
                    pnl_percent=:pnl_percent, margin=:margin, leverage=:leverage,
                    create_time=:create_time, close_time=:close_time,
                    filled_price=:filled_price,
                    slippage_cost=:slippage_cost, funding_cost=:funding_cost, spread_cost=:spread_cost,
                    trace_id=:trace_id
                WHERE id=:id
            """, item["records_update"])
            if cur.rowcount != 1:
                raise RuntimeError(f"trade_records rowcount {cur.rowcount} for {item['truth']['trade_id']}")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {"applied": True, "backup": str(backup_to), "rows": audit}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fills-json", required=True, help="OKX /trade/fills data[] JSON")
    parser.add_argument("--db", default=str(ROOT / "data" / "trading.db"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup-to")
    args = parser.parse_args()
    truth = compute_truth(load_fills(args.fills_json))
    result = reconcile_database(args.db, truth, apply=args.apply, backup_to=args.backup_to)
    print("mode=" + ("APPLY" if result["applied"] else "AUDIT_ONLY") + " rows=" + str(len(truth)))
    if result["backup"]:
        print("backup=" + result["backup"])
    print("trade_id | label | actual_net | old_trades_pnl_usdt | old_trades_win | old_record_pnl | old_record_fees -> new_fees | new_win")
    for item in result["rows"]:
        t, ot, ore = item["truth"], item["old_trade"], item["old_record"]
        print(f"{t['trade_id']} | {t['label']} | {t['net_pnl']:+.8f} | {ot['pnl_usdt']:+.8f} | {ot['win']} | "
              f"{ore['pnl']:+.8f} | {ore['fees']:.8f} -> {t['fee_cost']:.8f} | {t['win']}")
    if not result["applied"]:
        print("AUDIT_ONLY: no database changes (pass --apply --backup-to NEW_PATH to write).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
