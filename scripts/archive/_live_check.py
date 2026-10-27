"""实时确认 OKX ARB 持仓 + 挂单 + 最新权益"""
import sys, os
sys.path.insert(0, os.getcwd())

try:
    import yaml
    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
except Exception as e:
    print("config load fail:", e)
    cfg = {}

from core.okx_client import OKXClient

api = cfg.get("okx", {})
client = OKXClient(cfg)

print("=== 账户余额 ===")
try:
    bal = client.get_account_balance()
    if bal:
        details = bal.get("data", [{}])[0].get("details", [])
        for d in details:
            if float(d.get("cashBal", 0)) != 0 or float(d.get("eq", 0)) != 0:
                print(f"  {d.get('ccy')}: eq={d.get('eq')} avail={d.get('availEq') or d.get('cashBal')}")
except Exception as e:
    print("  balance err:", e)

print("\n=== SWAP 持仓 ===")
try:
    positions = client.get_positions("SWAP") or []
    for p in positions:
        if float(p.get("pos", 0)) != 0:
            print(f"  {p.get('instId')} {p.get('posSide')} pos={p.get('pos')} avgPx={p.get('avgPx')} "
                  f"markPx={p.get('markPx')} upnl={p.get('upl')} lever={p.get('lever')} mgnMode={p.get('mgnMode')}")
except Exception as e:
    print("  positions err:", e)

print("\n=== ARB 挂单 ===")
try:
    orders = client.get_orders("SWAP") or []
    for o in orders:
        if "ARB" in o.get("instId", ""):
            print(f"  {o.get('instId')} {o.get('side')} {o.get('ordType')} sz={o.get('sz')} px={o.get('px')} state={o.get('state')}")
    print(f"  (总挂单数: {len(orders)})")
except Exception as e:
    print("  orders err:", e)

print("\n=== ARB 最新价 ===")
try:
    t = client.get_ticker("ARB-USDT-SWAP")
    if t:
        print(f"  last={t.get('last')} bid={t.get('bidPx')} ask={t.get('askPx')} ts={t.get('ts')}")
except Exception as e:
    print("  ticker err:", e)
