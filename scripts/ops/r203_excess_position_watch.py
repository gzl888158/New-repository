"""r203: 场地净仓 vs 引擎台账持仓 超额识别（只读，只告警，不改减仓）。

背景（2026-12-25 15:31）：运营者在 OKX 手动买入 XRP 14.84 张（=1484 币，clOrdId 为空），
场地净仓 7 币 -> 1491 币，而引擎台账 `_open_positions` 仍只有 7 币。随后 contract_risk 把
杠杆 20x->5x，单品种保证金占比升到 99.34%，触发 25% 上限减仓 75%（市价卖 1116 币），
该成交因超出在册 record 的 7 币而被 `fill_ledger_runtime._quarantine(quantity_overclaim)`
正确拒账，PnL 不入账，并连锁触发 hourly loss 暂停与 L0 KillSwitch。

本工具把这类「场地净仓 > 台账持仓」的框架外超额在发生时就暴露出来（只读 + 只告警）：
  - 不改任何风控阈值、减仓逻辑、账本与配置；
  - 不写库（只读打开 trading.db）；
  - 退出码 1 表示存在超额，便于挂进巡检/看板。

口径：
  - 场地侧：/api/v5/account/positions 的 `pos` 为**合约张数**，按 instruments 的 ctVal 换币；
  - 台账侧：trade_records.status='open' 的 quantity（**币数**，与 journal 快照同口径）。

用法：
    python scripts/ops/r203_excess_position_watch.py            # 文本
    python scripts/ops/r203_excess_position_watch.py --json     # 机器可读
    python scripts/ops/r203_excess_position_watch.py --offline  # 只用 data/position_state.json 快照
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DB = ROOT / "data" / "trading.db"
REL_TOL = 0.02      # 台账数量的 2% 相对容差
ABS_TOL = 1e-8


def _ops_module(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, str(ROOT / "scripts" / "ops" / filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def book_quantities(db_path: Path = DB) -> Dict[str, float]:
    """只读台账：open record 的币数按 symbol 汇总（mode=ro，绝不写）。"""
    con = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT symbol, quantity FROM trade_records WHERE status='open'").fetchall()
    finally:
        con.close()
    out: Dict[str, float] = {}
    for symbol, qty in rows:
        try:
            out[str(symbol)] = out.get(str(symbol), 0.0) + float(qty or 0)
        except (TypeError, ValueError):
            continue
    return out


def venue_quantities(okx: Any, symbols: Optional[List[str]] = None
                     ) -> Dict[str, Dict[str, float]]:
    """场地净仓换币：pos(合约张数) x ctVal。返回 {symbol: {coins, contracts, ...}}。"""
    env = okx.get("/api/v5/account/positions?instType=SWAP", auth=True)
    out: Dict[str, Dict[str, float]] = {}
    for pos in (env.get("data") or []):
        symbol = str(pos.get("instId") or "")
        if not symbol or (symbols and symbol not in symbols):
            continue
        try:
            contracts = abs(float(pos.get("pos") or 0))
        except (TypeError, ValueError):
            continue
        if contracts <= 0:
            continue
        inst = okx.get(f"/api/v5/public/instruments?instType=SWAP&instId={symbol}", auth=True)
        ct_val = 1.0
        for i in (inst.get("data") or []):
            try:
                ct_val = float(i.get("ctVal") or 1) or 1.0
            except (TypeError, ValueError):
                ct_val = 1.0
        out[symbol] = {
            "contracts": contracts,
            "ct_val": ct_val,
            "coins": contracts * ct_val,
            "notional_usd": float(pos.get("notionalUsd") or 0) or 0.0,
            "pos_side": str(pos.get("posSide") or ""),
        }
    return out


def detect(venue: Dict[str, Dict[str, float]], book: Dict[str, float]) -> List[Dict[str, Any]]:
    gaps: List[Dict[str, Any]] = []
    for symbol, v in venue.items():
        exposed = v["coins"]
        ledger = book.get(symbol, 0.0)
        if exposed > ledger * (1.0 + REL_TOL) + ABS_TOL:
            gaps.append({
                "symbol": symbol,
                "venue_coins": round(exposed, 10),
                "venue_contracts": round(v["contracts"], 10),
                "ledger_coins": round(ledger, 10),
                "excess_coins": round(exposed - ledger, 10),
                "excess_ratio_pct": round((exposed - ledger) / exposed * 100.0, 2),
                "notional_usd": round(v["notional_usd"], 4),
                "unmanaged_notional_usd": round(
                    v["notional_usd"] * (exposed - ledger) / exposed, 4),
            })
    return sorted(gaps, key=lambda g: -g["unmanaged_notional_usd"])


def _offline_inputs() -> Dict[str, Any]:
    pos = json.loads((ROOT / "data" / "position_state.json").read_text(encoding="utf-8"))
    venue: Dict[str, Dict[str, float]] = {}
    for p in (pos.get("positions") or {}).values():
        symbol, qty = str((p or {}).get("symbol") or ""), (p or {}).get("quantity") or 0
        try:
            qty = abs(float(qty))
        except (TypeError, ValueError):
            continue
        if symbol and qty > 0:
            venue[symbol] = {"coins": qty, "contracts": qty, "ct_val": 1.0,
                             "notional_usd": 0.0, "pos_side": str(p.get("side") or "")}
    return {"venue": venue, "source": "offline data/position_state.json（ctVal 不可用，按 1:1）"}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="r203 场地净仓 vs 台账持仓 超额识别（只读）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args(argv)

    book = book_quantities()
    if args.offline:
        src = _offline_inputs()
        venue, source = src["venue"], src["source"]
    else:
        okx = _ops_module("exchange_drift_check.py", "edc_r203_watch").Okx(
            _ops_module("exchange_drift_check.py", "edc_r203_settings")._load_settings())
        try:
            venue = venue_quantities(okx)
        except Exception as exc:  # 问不到 ≠ 没问题
            print(f"❌ 场地持仓问不到（{type(exc).__name__}: {exc}）——不等于无超额，不渲染结论")
            return 2
        source = "实盘只读 REST /account/positions + /public/instruments"

    gaps = detect(venue, book)
    report = {"source": source, "venue_symbols": len(venue), "book_symbols": len(book),
              "gaps": gaps, "ok": not gaps}
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if not gaps else 1

    print(f"来源：{source}")
    print(f"场地品种 {len(venue)} / 台账品种 {len(book)}（容差 {REL_TOL:.0%}）")
    if not gaps:
        print("判定：无框架外超额（场地净仓 <= 台账持仓）")
        return 0
    for g in gaps:
        print(f"  ⚠ {g['symbol']:<18} 场地={g['venue_coins']:.6f} 币/{g['venue_contracts']:.4f} 张 "
              f"台账={g['ledger_coins']:.6f} 币 超额={g['excess_coins']:.6f} 币 "
              f"({g['excess_ratio_pct']:.1f}%) 未纳管名义≈{g['unmanaged_notional_usd']:.2f}U")
    print("判定：存在框架外超额持仓（只告警；处置口径：回收超额 / 登记 manual 白名单）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
