"""#125 重启后只读复查：交易所侧持仓/在途单/条件单，查询失败即报错，绝不把失败读成空。"""
import os
import sys
from dotenv import load_dotenv

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
load_dotenv(os.path.join(ROOT, ".env"))
sys.path.insert(0, ROOT)

from scripts.ops.exchange_drift_check import Okx, _load_settings  # noqa: E402

SYMBOL = "MMT-USDT-SWAP"


def fetch(ok, path, label):
    try:
        resp = ok.get(path)
    except Exception as exc:  # 网络/签名失败必须显式暴露
        print(f"  [{label}] 查询失败: {exc}")
        return None
    if str(resp.get("code")) != "0":
        print(f"  [{label}] 接口报错 code={resp.get('code')} msg={resp.get('msg')}")
        return None
    rows = resp.get("data")
    if rows is None:
        print(f"  [{label}] 返回缺 data 字段")
        return None
    print(f"  [{label}] 共 {len(rows)} 条")
    for r in rows:
        print("      ", r)
    return rows


def main():
    st = _load_settings()
    print(f"  is_testnet={st['is_testnet']} proxy={st['proxy']} key_prefix={str(st['api_key'])[:4]}…")
    ok = Okx(st)
    print("== 1) SWAP 持仓 ==")
    pos = fetch(ok, f"/api/v5/account/positions?instType=SWAP", "positions")
    print("== 2) 在途普通挂单 ==")
    pending = fetch(ok, "/api/v5/trade/orders-pending?instType=SWAP", "orders-pending")
    print("== 3) 在途条件单 conditional ==")
    algo = fetch(ok, "/api/v5/trade/orders-algo-pending?instType=SWAP&ordType=conditional", "algo-conditional")
    print("== 判定 ==")
    if pos is None or pending is None or algo is None:
        print("  证据不足（有查询失败），不做任何'为空即安全'的结论")
        return 1
    mmt_pos = [p for p in pos if p.get("instId") == SYMBOL]
    mmt_algo = [a for a in algo if a.get("instId") == SYMBOL]
    mmt_pending = [o for o in pending if o.get("instId") == SYMBOL]
    print(f"  {SYMBOL} 持仓条数={len(mmt_pos)} 本系统条件单条数={len(mmt_algo)} 普通挂单条数={len(mmt_pending)}")
    for p in mmt_pos:
        sz, avg = float(p.get("pos") or 0), float(p.get("avgPx") or 0)
        print(f"    pos={sz} avgPx={avg} upl={p.get('upl')} markPx={p.get('markPx')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
