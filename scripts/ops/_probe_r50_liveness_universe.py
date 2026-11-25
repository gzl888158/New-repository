# -*- coding: utf-8 -*-
"""第50轮前置取证 D（只读）：交易所侧事实 = 上膛后 liveness 会放开谁。

自我更正（写死在这，别再犯）：上一版探针用 `yaml.safe_load` 直接喂 OKXClient，
没读 .env ⇒ HTTP 401 Invalid OK-ACCESS-KEY。**探针 401 ≠ 实盘 401**：
实盘 account_history 每 15s 刷新（20:22:34 equity 145.21249），凭证是好的。
正解＝`configs.settings.load_config()` + 先灌 .env（与 _probe_161 同）。
"""
import io
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

for line in io.open(os.path.join(ROOT, ".env"), encoding="utf-8"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def main():
    from configs.settings import load_config
    from core.okx_client import OKXClient

    cfg = load_config()
    okx = cfg.get("okx", {}) if isinstance(cfg, dict) else {}
    print("is_testnet=", okx.get("is_testnet"))
    client = OKXClient(cfg)

    raws = client.get_positions() or []
    held = {}
    for p in raws:
        inst = p.get("instId")
        pos = p.get("pos") or "0"
        if inst and pos not in (None, "", "0"):
            held[inst] = {"pos": pos, "posSide": p.get("posSide"), "side": p.get("side"),
                          "upl": p.get("upl"), "margin": p.get("margin"),
                          "markPx": p.get("markPx"), "accFillSz": p.get("accFillSz")}
    print("交易所非零持仓行数=", len(held))
    print(json.dumps(held, ensure_ascii=False, indent=1))

    ov = json.loads(io.open(os.path.join(ROOT, "data", "manual_override_positions.json"),
                            encoding="utf-8").read())
    bare = {str(k).split(":")[0] for k in ov}
    print("豁免登记数=", len(ov), "裸 symbol 数=", len(bare))
    print("  上膛后 liveness 会放开（交易所无仓）:", sorted(bare - set(held)))
    print("  上膛后仍受保护（交易所有仓）:", sorted(bare & set(held)))

    try:
        pend = client.get_pending_algos() or []
    except Exception as e:
        print("  条件单读取失败:", type(e).__name__, str(e)[:120])
        pend = []
    print("在管条件单数=", len(pend))
    for a in pend[:12]:
        print("   ", {k: a.get(k) for k in ("instId", "algoId", "ordId", "clOrdId", "side", "sz",
                                            "ordType", "state", "reduceOnly", "slTriggerPx", "tpTriggerPx")})

    ct = {}
    for inst in sorted(set(list(held) + list(bare))):
        try:
            sp = client.get_instrument_details(inst) or {}
            ct[inst] = (sp.get("ctVal"), sp.get("lotSz"), sp.get("minSz"))
        except Exception as e:
            ct[inst] = ("ERR", type(e).__name__)
    print("ctVal/lotSz/minSz（#212 的比值判据）=", json.dumps(ct, ensure_ascii=False))
    print("NOW", time.strftime("%Y-%m-%d %H:%M:%S"))


if __name__ == "__main__":
    main()
