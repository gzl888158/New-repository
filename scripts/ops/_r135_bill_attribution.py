"""r135 只读账单归因：12-02 16:59 → 12-05 16:48 缺口 −218.98。

只读：GET /account/bills（全类型，SWAP 分页）+ GET /asset/bills。不下单/不撤单/不划转。
输出聚合到 stdout（供 docs/ops/_r135_bill_attribution_20261208.txt 收录）。
方法同 r133（scripts/ops/_r133_bill_attribution.py），窗口与缺口不同。
"""
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

WIN_START_MS = int(datetime(2026, 12, 2, 16, 59, 27).timestamp() * 1000)
WIN_END_MS = int(datetime(2026, 12, 5, 16, 48, 46).timestamp() * 1000)
EQUITY_BEFORE = 872.71           # flow #09 equity_after
EQUITY_AFTER_IMPLIED = 653.73    # flow #10 implied_before
GAP = EQUITY_AFTER_IMPLIED - EQUITY_BEFORE  # −218.98


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def summarize_bills(bills):
    """按 type / symbol 聚合 pnl 与 fee（OKX fee 为负数，net = pnl + fee）。

    划转类（type=1 划转 / type=6 保证金划转）pnl=0，金额在 sz，方向由 subType
    （1=转入 +，2=转出 −），单独聚合成 transfer_net 仅作报告——统一账户内部
    模式/子户互转经权益探针证实零和，不计入归因 explained。
    """
    by_type = defaultdict(lambda: {"n": 0, "pnl": 0.0, "fee": 0.0, "net": 0.0})
    by_sym = defaultdict(lambda: {"n": 0, "pnl": 0.0, "fee": 0.0, "net": 0.0})
    transfer_net = 0.0
    for b in bills:
        t = str(b.get("type", ""))
        pnl, fee = _f(b.get("pnl")), _f(b.get("fee"))
        by_type[t]["n"] += 1
        by_type[t]["pnl"] += pnl
        by_type[t]["fee"] += fee
        by_type[t]["net"] += pnl + fee
        sym = b.get("instId") or "-"
        by_sym[sym]["n"] += 1
        by_sym[sym]["pnl"] += pnl
        by_sym[sym]["fee"] += fee
        by_sym[sym]["net"] += pnl + fee
        if t in ("1", "6"):
            sign = 1.0 if str(b.get("subType", "1")) == "1" else -1.0
            transfer_net += sign * _f(b.get("sz"))
    ranked = sorted(by_sym.items(), key=lambda kv: -abs(kv[1]["net"]))
    return {"by_type": dict(by_type), "by_symbol": ranked,
            "transfer_net": transfer_net,
            "total_net": sum(v["net"] for v in by_type.values())}


def attribution_summary(gap, bills_summary, asset_net):
    # transfer_net 不在 explained 内：本窗 type=1/6 划转经 account_history 权益探针
    # 证实为统一账户内部零和转换（保证金模式/钱包子户互转，不改 total_equity），
    # 仅作报告项。真正的资金进出已在 r132 流表（流前后权益）中体现。
    explained = bills_summary["total_net"] + asset_net
    return {"explained": explained, "residual": gap - explained}


def fetch_window_bills(client, path):
    """begin/end 直查窗口 + after(billId) 向老翻页；返回 (all, in_window)。"""
    out, seen, after = [], set(), None
    for _ in range(40):
        q = (f"{path}?begin={WIN_START_MS}&end={WIN_END_MS}&limit=100"
             + (f"&after={after}" if after else ""))
        data = client._make_request("GET", q)
        if not isinstance(data, dict) or data.get("code") != "0":
            print(f"  {path} error: {data if not isinstance(data, dict) else data.get('msg')}")
            break
        batch = data.get("data") or []
        new = [b for b in batch if b.get("billId") not in seen]
        for b in new:
            seen.add(b.get("billId"))
            out.append(b)
        oldest = min(batch, key=lambda b: int(_f(b.get("ts")))) if batch else None
        if not new or len(batch) < 100 or not oldest or oldest.get("billId") == after:
            break
        after = oldest.get("billId")
    in_win = [b for b in out if WIN_START_MS <= int(_f(b.get("ts"))) <= WIN_END_MS]
    return out, in_win


def main() -> int:
    from configs.settings import load_config
    from core.okx_client import OKXClient

    client = OKXClient(load_config())

    print(f"window: {datetime.fromtimestamp(WIN_START_MS/1000)} .. {datetime.fromtimestamp(WIN_END_MS/1000)}")
    print(f"gap to explain: {GAP:.2f} (equity {EQUITY_BEFORE} -> {EQUITY_AFTER_IMPLIED})")

    total, in_win = fetch_window_bills(client, "/api/v5/account/bills")
    print(f"account bills(/account/bills, begin/end): total={len(total)} in_window={len(in_win)}")
    if not in_win:
        total2, in_win2 = fetch_window_bills(client, "/api/v5/account/bills-archive")
        print(f"account bills(archive fallback): total={len(total2)} in_window={len(in_win2)}")
        if len(in_win2) > len(in_win):
            total, in_win = total2, in_win2

    s = summarize_bills(in_win)
    print("\n[account bills by type]  (net = pnl + fee)")
    for t, v in sorted(s["by_type"].items()):
        print(f"  type={t}: n={v['n']} pnl={v['pnl']:+.2f} fee={v['fee']:+.2f} net={v['net']:+.2f}")

    print("\n[account bills by symbol] (top by |net|)")
    for sym, v in s["by_symbol"][:15]:
        print(f"  {sym}: n={v['n']} pnl={v['pnl']:+.2f} fee={v['fee']:+.2f} net={v['net']:+.2f}")

    print("\n[transfer bills] (type=1/6, 金额在 sz, subType 1=转入/2=转出)")
    for b in in_win:
        if str(b.get("type")) in ("1", "6"):
            sign = "+" if str(b.get("subType")) == "1" else "-"
            print(f"  {datetime.fromtimestamp(_f(b.get('ts'))/1000)} type={b.get('type')} "
                  f"subType={b.get('subType')} sz={sign}{b.get('sz')} ccy={b.get('ccy')} "
                  f"bal={b.get('bal')} billId={b.get('billId')}")
    print(f"  transfer_net = {s['transfer_net']:+.2f}")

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
        print(f"  {datetime.fromtimestamp(_f(b.get('ts'))/1000)} type={b.get('type')} "
              f"subType={b.get('subType')} ccy={b.get('ccy')} amount={amt:+.2f} "
              f"bal={b.get('bal')} billId={b.get('billId')}")

    out = attribution_summary(GAP, s, a_sum)
    print("\n[attribution]")
    print(f"  trading+fees net = {s['total_net']:+.2f}   (计入 explained)")
    print(f"  transfer_net     = {s['transfer_net']:+.2f}   (仅报告：内部零和转换，不计入)")
    print(f"  asset bills net  = {a_sum:+.2f}   (计入 explained)")
    print(f"  gap              = {GAP:+.2f}")
    print(f"  residual         = {out['residual']:+.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
