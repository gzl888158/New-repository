"""只读探针：核验 20:46 XRP 多翻空是否只动了引擎自有 grid 状态、手动白名单仓是否完好。"""
import json, os, pathlib, datetime, hmac, base64
import requests, yaml
from urllib.parse import urlencode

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


def call(path, params=None):
    qs = "?" + urlencode(params) if params else ""
    url = base + path + qs
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    msg = ts + "GET" + path + qs
    sign = base64.b64encode(hmac.new(sec.encode(), msg.encode(), "sha256").digest()).decode()
    h = {"OK-ACCESS-KEY": key, "OK-ACCESS-SIGN": sign, "OK-ACCESS-TIMESTAMP": ts,
         "OK-ACCESS-PASSPHRASE": passp, "x-simulated-trading": "1" if okx.get("is_testnet") else "0",
         "Content-Type": "application/json"}
    r = requests.get(url, headers=h, proxies={"http": proxy, "https": proxy}, timeout=25)
    return r.json()


print("=== account settings ===")
d = call("/api/v5/account/settings")
for a in d.get("data", []):
    print("  positionMode=", a.get("posMode"), "acctLv=", a.get("acctLv"), "mgnMode=", a.get("mgnMode"))

print("=== XRP positions (exchange truth) ===")
d = call("/api/v5/account/positions", {"instType": "SWAP", "instId": "XRP-USDT-SWAP"})
print("  code=", d.get("code"), d.get("msg"))
for p in d.get("data", []):
    keep = {k: p.get(k) for k in ("instId", "mgnMode", "posSide", "pos", "availPos", "avgPx", "upl",
            "lever", "margin", "accFundingFee", "accFee", "openMgn", "ctVal", "posCode")}
    print(" ", json.dumps(keep, ensure_ascii=False))

print("=== pending algo orders on XRP (ownership) ===")
for ot in ("conditional", "plan_post_only", "move_algo_order_stop"):
    d = call("/api/v5/trade/orders-algo-pending", {"ordType": ot, "instType": "SWAP", "instId": "XRP-USDT-SWAP"})
    rows = d.get("data", []) or []
    print(f"  ordType={ot} code={d.get('code')} n={len(rows)}")
    for o in rows:
        keep = {k: o.get(k) for k in ("algoId", "instId", "ordType", "side", "posSide", "sz", "px",
                "algoClOrdId", "clOrdId", "state", "createTime", "uTime", "amendPxOnTriggerType")}
        print("   ", json.dumps(keep, ensure_ascii=False))

print("=== account bills XRP 2026-11-20 20:30-21:10 UTC+8 ===")
tz = datetime.timezone(datetime.timedelta(hours=8))
begin = int(datetime.datetime(2026, 11, 20, 20, 30, tzinfo=tz).timestamp() * 1000)
end = int(datetime.datetime.now(tz).timestamp() * 1000)
d = call("/api/v5/account/bills", {"instType": "SWAP", "instId": "XRP-USDT-SWAP",
        "begin": begin, "end": end, "limit": 50})
rows = d.get("data", []) or []
print("  code=", d.get("code"), "n=", len(rows))
for b in reversed(rows):
    t = datetime.datetime.fromtimestamp(int(b["ts"]) / 1000, tz).strftime("%H:%M:%S")
    print("  ", t, "type=", b.get("type"), "subType=", b.get("subType"), "side=", b.get("side"),
          "posSide=", b.get("posSide"), "sz=", b.get("sz"), "px=", b.get("px"),
          "ordId=", b.get("ordId"), "clOrdId=", b.get("clOrdId"),
          "pnl=", b.get("pnl"), "fee=", b.get("fee"), "balChg=", b.get("balChg"))

print("=== live open orders XRP (manual vs engine, by clOrdId prefix) ===")
d = call("/api/v5/trade/orders-pending", {"instType": "SWAP", "instId": "XRP-USDT-SWAP"})
rows = d.get("data", []) or []
print("  code=", d.get("code"), "n=", len(rows))
for o in rows:
    keep = {k: o.get(k) for k in ("ordId", "clOrdId", "instId", "side", "posSide", "ordType", "px",
            "sz", "state", "createDate", "uTime", "reduceOnly")}
    print("   ", json.dumps(keep, ensure_ascii=False))
