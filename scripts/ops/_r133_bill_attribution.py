"""r133 只读账单归因：12-06 22:37 → 12-08 10:58 缺口 −440.05。

只读：GET /account/bills（全类型，SWAP）+ GET /asset/bills。不下单/不撤单/不划转。
输出聚合到 stdout（供 docs/ops/_r133_bill_attribution_20261208.txt 收录）。
"""
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

WIN_START_MS = int(datetime(2026, 12, 6, 22, 37, 29).timestamp() * 1000)
WIN_END_MS = int(datetime(2026, 12, 8, 10, 58, 23).timestamp() * 1000)
EQUITY_BEFORE = 611.46   # flow #17 equity_after
EQUITY_AFTER_IMPLIED = 171.41  # flow #18 implied_before
GAP = EQUITY_AFTER_IMPLIED - EQUITY_BEFORE  # −440.05


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def main() -> int:
    from configs.settings import load_config
    from core.okx_client import OKXClient

    client = OKXClient(load_config())

    print(f"window: {datetime.fromtimestamp(WIN_START_MS/1000)} .. {datetime.fromtimestamp(WIN_END_MS/1000)}")
    print(f"gap to explain: {GAP:.2f} (equity {EQUITY_BEFORE} -> {EQUITY_AFTER_IMPLIED})")

    bills = client.get_all_bills_paginated(bill_type=None, max_pages=30) or []
    in_win = [b for b in bills if WIN_START_MS <= int(_f(b.get("ts"))) <= WIN_END_MS]
    print(f"account bills: total={len(bills)} in_window={len(in_win)}")

    by_type = defaultdict(lambda: {"n": 0, "pnl": 0.0, "fee": 0.0})
    by_sym = defaultdict(lambda: {"n": 0, "pnl": 0.0, "fee": 0.0})
    sub_by_type = defaultdict(lambda: defaultdict(int))
    for b in in_win:
        t = str(b.get("type", ""))
        st = str(b.get("subType", ""))
        pnl = _f(b.get("pnl"))
        fee = _f(b.get("fee"))  # OKX fee 为负数
        by_type[t]["n"] += 1
        by_type[t]["pnl"] += pnl
        by_type[t]["fee"] += fee
        sub_by_type[t][st] += 1
        sym = b.get("instId") or "-"
        by_sym[sym]["n"] += 1
        by_sym[sym]["pnl"] += pnl
        by_sym[sym]["fee"] += fee

    tot_pnl = sum(v["pnl"] for v in by_type.values())
    tot_fee = sum(v["fee"] for v in by_type.values())
    print("\n[account bills by type]  (pnl + fee = net)")
    for t, v in sorted(by_type.items()):
        print(f"  type={t}: n={v['n']} pnl={v['pnl']:+.2f} fee={v['fee']:+.2f} net={v['pnl']+v['fee']:+.2f} "
              f"subTypes={dict(sub_by_type[t])}")
    print(f"  TOTAL: pnl={tot_pnl:+.2f} fee={tot_fee:+.2f} net={tot_pnl+tot_fee:+.2f}")

    print("\n[account bills by symbol] (top by |net|)")
    for sym, v in sorted(by_sym.items(), key=lambda kv: -abs(kv[1]["pnl"] + kv[1]["fee"]))[:15]:
        print(f"  {sym}: n={v['n']} pnl={v['pnl']:+.2f} fee={v['fee']:+.2f} net={v['pnl']+v['fee']:+.2f}")

    # 资产账单（充值/提现/划转）窗口内
    try:
        data = client._make_request("GET", "/api/v5/asset/bills?limit=100")
        asset = (data or {}).get("data", []) if isinstance(data, dict) else []
    except Exception as e:
        asset = []
        print(f"asset bills error: {e}")
    asset_in = [b for b in asset if WIN_START_MS <= int(_f(b.get("ts"))) <= WIN_END_MS]
    print(f"\n[asset bills] total={len(asset)} in_window={len(asset_in)}")
    a_sum = 0.0
    for b in asset_in:
        amt = _f(b.get("amount"))
        a_sum += amt
        print(f"  {datetime.fromtimestamp(_f(b.get('ts'))/1000)} type={b.get('type')} subType={b.get('subType')} "
              f"ccy={b.get('ccy')} amount={amt:+.2f} bal={b.get('bal')} billId={b.get('billId')}")

    explained = tot_pnl + tot_fee
    residual = GAP - explained - a_sum
    print("\n[attribution]")
    print(f"  trading+fees net = {explained:+.2f}")
    print(f"  asset bills net  = {a_sum:+.2f}")
    print(f"  gap              = {GAP:+.2f}")
    print(f"  residual         = {residual:+.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
