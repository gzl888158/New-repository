"""只读探针：还原被 stale_order_manager 撤销的手动单的真实交易所状态与资金影响。"""
import json, os, pathlib, datetime
import requests, yaml

root = pathlib.Path(__file__).resolve().parents[2]
cfg = yaml.safe_load(open(root / "config.yaml", encoding="utf-8"))
okx = cfg["okx"]
env = {}
for line in open(root / ".env", encoding="utf-8"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
key = env.get("OKX_API_KEY") or okx.get("api_key")
sec = env.get("OKX_SECRET_KEY") or okx.get("secret_key")
passp = env.get("OKX_PASSPHRASE") or okx.get("passphrase")
proxy = okx.get("proxy")
base = okx.get("rest_url")
import hmac, base64

def call(path, params=None):
    qs = ""
    if params:
        from urllib.parse import urlencode
        qs = "?" + urlencode(params)
        url = base + path + qs
    else:
        url = base + path
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    msg = ts + "GET" + path + qs
    sign = base64.b64encode(hmac.new(sec.encode(), msg.encode(), "sha256").digest()).decode()
    h = {"OK-ACCESS-KEY": key, "OK-ACCESS-SIGN": sign, "OK-ACCESS-TIMESTAMP": ts,
         "OK-ACCESS-PASSPHRASE": passp, "x-simulated-trading": "1" if okx.get("is_testnet") else "0",
         "Content-Type": "application/json"}
    r = requests.get(url, headers=h, proxies={"http": proxy, "https": proxy}, timeout=20)
    return r.json()

ORD = "4102496163394719744"
d = call("/api/v5/trade/orders-history", {"instType": "SWAP", "ordId": ORD})
print("orders-history code=", d.get("code"), d.get("msg"))
for o in d.get("data", []):
    keep = {k: o.get(k) for k in ("instId","ordId","clOrdId","side","posSide","ordType","px","sz",
            "accFillSz","fillPx","fillSz","state","avgPx","feeCcy","fee","pnl","ts","uTime","createTs","updatedTs","lever","tdMode","reduceOnly")}
    print(json.dumps(keep, ensure_ascii=False, indent=1))

print("\n=== SOL bills last 24h (subType 1/5 fills) ===")
begin = int((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=26)).timestamp() * 1000)
b = call("/api/v5/account/bills", {"instType": "SWAP", "instId": "SOL-USDT-SWAP", "begin": begin})
print("bills code=", b.get("code"), "n=", len(b.get("data", [])))
for t in b.get("data", [])[:10]:
    print({k: t.get(k) for k in ("ts","type","subType","side","posSide","px","sz","fee","pnl","balChg","ordId","clOrdId")})

print("\n=== current pending (all instTypes SWAP) ===")
p = call("/api/v5/trade/orders-pending", {"instType": "SWAP"})
print("pending code=", p.get("code"), "n=", len(p.get("data", [])))
for o in p.get("data", []):
    print({k: o.get(k) for k in ("instId","ordId","clOrdId","side","posSide","ordType","px","sz","state","ordFrozen","availQty")})
