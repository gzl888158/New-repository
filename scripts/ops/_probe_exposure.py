"""只读：当前持仓 + 交易所侧条件单（SL/TP）保护是否还在。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
from exchange_drift_check import Okx, _load_settings  # noqa: E402


def main():
    api = Okx(_load_settings())
    pos = api.get("/api/v5/account/positions").get("data") or []
    live = [p for p in pos if float(p.get("pos") or 0) != 0]
    print(f"live_positions={len(live)}")
    for p in live:
        print(f"  {p['instId']:16s} posSide={p.get('posSide')} mgn={p.get('mgnMode')} "
              f"pos={p['pos']} avgPx={p.get('avgPx')} markPx={p.get('markPx')} upl={p.get('upl')} "
              f"margin={p.get('margin')} liqPx={p.get('liqPx')}")
    for t in ("conditional", "oco", "trigger", "plan_sub", "move_order_algo"):
        try:
            rows = api.get(f"/api/v5/trade/orders-algo-pending?ordType={t}&instType=SWAP").get("data") or []
        except Exception as e:
            print(f"algo {t}: ERR {e}")
            continue
        if rows:
            print(f"algo_pending[{t}]={len(rows)}")
            for o in rows:
                print(f"  {o['instId']:16s} side={o.get('side')} posSide={o.get('posSide')} "
                      f"sz={o.get('sz')} px={o.get('px')} tpTrigger={o.get('tpTriggerPx')} "
                      f"slTrigger={o.get('slTriggerPx')} state={o.get('state')} "
                      f"algoOrdId={o.get('algoOrdId')}")
    tot = api.get("/api/v5/account/positions?instType=SPOT").get("data") or []
    spot = [p for p in tot if float(p.get("pos") or 0) != 0]
    print(f"spot_positions={len(spot)} {[ (p['instId'], p['pos']) for p in spot ]}")


if __name__ == "__main__":
    main()
