"""#124 现场只读探针：豁免发布滞后期间条件单链给用户手动仓挂了市价全仓止损，现在还在不在。

复用 `exchange_drift_check` 的只读 Okx 封装，仅 GET positions / orders-algo-pending / orders-pending。
不下单、不撤单、不改配置、不写 data/。
"""
import importlib.util
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

_spec = importlib.util.spec_from_file_location(
    "drift", os.path.join(ROOT, "scripts", "ops", "exchange_drift_check.py"))
drift = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drift)

SYMBOL = "MMT-USDT-SWAP"


def main():
    ok = drift.Okx(drift._load_settings())

    pos = ok.get("/api/v5/account/positions?instType=SWAP")["data"]
    print("SWAP 持仓:")
    for p in pos:
        print(f"  {p['instId']} {p.get('posSide')} pos={p['pos']} avgPx={p.get('avgPx')} "
              f"markPx={p.get('markPx')} upl={p.get('upl')} liqPx={p.get('liqPx')} mgnMode={p.get('mgnMode')}")

    print("\n条件单/算法单（在途）:")
    found = 0
    for ord_type in ("conditional", "move_stop_average", "oco", "trigger"):
        rows = ok.get(f"/api/v5/trade/orders-algo-pending?ordType={ord_type}&instType=SWAP")["data"]
        for a in rows:
            if a.get("instId") != SYMBOL:
                continue
            found += 1
            ctime = a.get("cTime")
            iso = ""
            if ctime:
                from datetime import datetime, timezone, timedelta
                iso = datetime.fromtimestamp(int(ctime) / 1000, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S")
            print(f"  [{ord_type}] algoId={a.get('algoId')} side={a.get('side')} sz={a.get('sz')} "
                  f"reduceOnly={a.get('reduceOnly')} slTriggerPx={a.get('slTriggerPx')} slOrdPx={a.get('slOrdPx')} "
                  f"tpTriggerPx={a.get('tpTriggerPx')} tpOrdPx={a.get('tpOrdPx')} state={a.get('state')} "
                  f"创建={iso} algoClOrdId={a.get('algoClOrdId')}")
        if rows and found == 0:
            print(f"  [{ord_type}] 该标的 0 条（全账户 {len(rows)} 条）")
    if found == 0:
        print("  该标的无任何在途条件单")

    pend = ok.get("/api/v5/trade/orders-pending?instType=SWAP")["data"]
    print(f"\n普通在途挂单 {len(pend)} 笔:")
    for o in pend:
        print(f"  {o['instId']} {o['side']} {o['ordType']} sz={o['sz']} px={o.get('px')} "
              f"clOrdId='{o.get('clOrdId')}' state={o['state']} ordId={o.get('ordId')}")

    bl = ok.get("/api/v5/account/balance")["data"][0]
    print(f"\n权益 totalEq={bl.get('totalEq')} 可用USDT={bl.get('details') and [d['availBal'] for d in bl['details'] if d['ccy']=='USDT']}")
    print("\n（只读，零动单）")
    json.dumps({})


if __name__ == "__main__":
    main()
