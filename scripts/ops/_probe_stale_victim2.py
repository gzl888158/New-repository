"""只读探针2：定位被撤单的交易所终态记录 + 重启后账户全部资金流水。"""
import json, pathlib, datetime, hmac, base64, requests, yaml
from urllib.parse import urlencode

root = pathlib.Path(__file__).resolve().parents[2]
cfg = yaml.safe_load(open(root / "config.yaml", encoding="utf-8"))
okx = cfg["okx"]
env = {}
for line in open(root / ".env", encoding="utf-8"):
    s = line.strip()
    if s and not s.startswith("#") and "=" in s:
        k, v = s.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
key = env.get("OKX_API_KEY") or okx.get("api_key")
sec = env.get("OKX_SECRET_KEY") or okx.get("secret_key")
passp = env.get("OKX_PASSPHRASE") or okx.get("passphrase")
proxy, base = okx.get("proxy"), okx.get("rest_url")

def call(path, params=None):
    qs = "?" + urlencode(params) if params else ""
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    msg = ts + "GET" + path + qs
    sign = base64.b64encode(hmac.new(sec.encode(), msg.encode(), "sha256").digest()).decode()
    h = {"OK-ACCESS-KEY": key, "OK-ACCESS-SIGN": sign, "OK-ACCESS-TIMESTAMP": ts,
         "OK-ACCESS-PASSPHRASE": passp, "x-simulated-trading": "0"}
    return requests.get(base + path + qs, headers=h, proxies={"http": proxy, "https": proxy}, timeout=25).json()

def fmt(ms):
    return datetime.datetime.fromtimestamp(int(ms) / 1000, datetime.timezone(datetime.timedelta(hours=8))).strftime("%m-%d %H:%M:%S")

TARGET = "4102496163394719744"
before = None
found = None
for page in range(6):
    p = {"instType": "SWAP", "limit": 100}
    if before:
        p["before"] = before
    d = call("/api/v5/trade/orders-history", p)
    rows = d.get("data", [])
    if not rows:
        break
    for o in rows:
        if o.get("ordId") == TARGET:
            found = o
            break
    if found:
        break
    before = rows[-1].get("ordId")
if found:
    print("=== 目标单交易所终态 ===")
    keep = ("instId","ordId","clOrdId","side","posSide","ordType","px","sz","accFillSz","fillSz",
            "state","avgPx","fee","feeCcy","pnl","lever","tdMode","reduceOnly","createTime","uTime")
    o = found
    out = {k: o.get(k) for k in keep}
    for k in ("createTime","uTime"):
        if out.get(k):
            out[k + "_h"] = fmt(int(out[k]))
    print(json.dumps(out, ensure_ascii=False, indent=1))
else:
    print("目标单未在 orders-history 前 600 条内命中")

begin = int(datetime.datetime(2026, 11, 16, 13, 45).timestamp() * 1000)
b = call("/api/v5/account/bills-archive", {"begin": begin}) or {}
d = call("/api/v5/account/bills", {"begin": begin})
print("\n=== 13:45 后账户资金流水 n=", len(d.get("data", [])))
for t in d.get("data", []):
    print({k: t.get(k) for k in ("type","subType","instId","balChg","fee","pnl","ts")}, fmt(t["ts"]) if t.get("ts") else "")
