"""紧急自撤：只撤本系统自己下的 clOrdId（okxqt 前缀）减仓挂单，其他任何单不碰。

用法：python scripts/ops/_cancel_our_aztec_reduce.py <clOrdId>
"""
import base64
import hashlib
import hmac
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parents[2]
PREFIX = "okxqt"


def _env():
    out = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def main(cl_ord_id: str, inst_id: str) -> int:
    if not cl_ord_id.startswith(PREFIX):
        print(f"拒绝：clOrdId={cl_ord_id!r} 不是本系统（{PREFIX} 前缀）下的单")
        return 1
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    okx = cfg.get("okx", {})
    env = _env()

    def resolve(v):
        if isinstance(v, str) and v.startswith("${") and v.endswith("}"):
            return env.get(v[2:-1], "")
        return v

    proxy = resolve(okx.get("proxy", ""))
    base = okx.get("base_url", "https://www.okx.com")
    st = {"key": resolve(okx.get("api_key", "")) or env.get("OKX_API_KEY", ""),
          "secret": env.get("OKX_SECRET_KEY", ""), "pass": env.get("OKX_PASSPHRASE", ""),
          "testnet": bool(okx.get("is_testnet", False))}

    inst = cl_ord_id[len(PREFIX):]  # 只用于日志，不作为请求参数
    body = json.dumps({"instId": inst_id, "clOrdId": cl_ord_id})
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    msg = f"{ts}POST/api/v5/trade/cancel-order{body}"
    sign = base64.b64encode(
        hmac.new(st["secret"].encode(), msg.encode(), hashlib.sha256).digest()).decode()
    headers = {"OK-ACCESS-KEY": st["key"], "OK-ACCESS-SIGN": sign,
               "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": st["pass"],
               "Content-Type": "application/json"}
    if st["testnet"]:
        headers["x-simulated-trading"] = "1"
    print(f"撤单目标 clOrdId={cl_ord_id} (instHint={inst[:12]}...) testnet={st['testnet']}")
    r = requests.post(base + "/api/v5/trade/cancel-order", headers=headers, data=body,
                      proxies={"http": proxy, "https": proxy} if proxy else None, timeout=25)
    data = r.json()
    print("resp:", json.dumps(data, ensure_ascii=False)[:600])
    return 0 if str(data.get("code")) == "0" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
