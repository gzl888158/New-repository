"""撤销 17:21 误挂在用户手动 MMT 仓上的两条本系统条件单（#125，用户 18:20 下令「两条都撤」）。

只针对这两个 algoId（本系统 17:21:09/11 下单，日志与 algoClOrdId 双重可证）；
用户自己的限价卖单与其他任何订单一律不碰。

两处 fail-closed 约束（第一版把「查询失败」当「查不到」，导致 401 时误报「全部撤销成功」）：
- 鉴权/查询失败一律 `SystemExit`，绝不把 `None` 塌成空集再据此判定成败；
- 撤销成败以 `orders-algo-pending` 复查为准，不看 `cancel_algo_order` 的返回值
  （它对 sCode=51400 走「幂等成功」，会把「接口调错但没撤销」伪装成成功）。
"""
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import yaml  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))

from core.okx_client import OKXClient  # noqa: E402

SYMBOL = "MMT-USDT-SWAP"
TARGETS = [
    ("4107225860281249792", "SL sz=235 trigger=0.1075 市价 reduceOnly（会市价平掉整笔手动仓）"),
    ("4107225928430301184", "TP sz=117 trigger=0.1251 市价 reduceOnly"),
]


def _expand(v):
    """config.yaml 里密钥写成 ${OKX_API_KEY}，OKXClient 原样取值，必须先展开一次。"""
    if isinstance(v, str):
        m = re.fullmatch(r"\$\{(\w+)}", v.strip())
        if m:
            val = os.getenv(m.group(1), "")
            if not val:
                raise SystemExit(f"环境变量 {m.group(1)} 未设置，拒绝以空密钥继续")
            return val
    return v


def _client():
    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
    okx = cfg["okx"]
    cfg = dict(cfg)
    cfg["okx"] = {**okx, "api_key": _expand(okx.get("api_key")),
                  "secret_key": _expand(okx.get("secret_key")),
                  "passphrase": _expand(okx.get("passphrase"))}
    return OKXClient(cfg)


def _live(c):
    """返回 {algoId: row}；查询失败返回 None（调用方必须区分 None 与 {}）。"""
    rows = c.get_algo_orders(SYMBOL, "conditional")
    if rows is None:
        return None
    return {str(a.get("algoId")): a for a in rows if a.get("state") == "live"}


def main():
    c = _client()

    before = _live(c)
    if before is None:
        raise SystemExit("撤销前查询 live 条件单失败（鉴权/网络），未执行任何撤单")
    print(f"撤销前 {SYMBOL} live 条件单: {sorted(before)}")

    for algo_id, desc in TARGETS:
        if algo_id not in before:
            print(f"  algoId={algo_id} 不在 live 集合，跳过（不猜、不扩大范围）")
            continue
        print(f"\n--- 撤销 algoId={algo_id} ({desc}) ---")
        r = c.cancel_algo_order(SYMBOL, algo_id)
        print("  cancel-algos 返回:", r)
        ok = bool(r) and (str(r.get("sCode", "")) == "0" or r.get("success"))
        if not ok:
            print("  回退 cancel-algo-order（单条，带 algoOrdType）")
            r2 = c._make_request("POST", "/api/v5/trade/cancel-algo-order",
                                 '{"algoId": "%s", "instId": "%s", "algoOrdType": "conditional"}'
                                 % (algo_id, SYMBOL))
            print("  返回:", r2)
        time.sleep(1.0)

    after = _live(c)
    if after is None:
        raise SystemExit("撤销后复查失败：无法确认这两条单是否真的不在了，须人工核对")
    still = [a for a, _ in TARGETS if a in after]
    print(f"\n撤销后 live 条件单: {sorted(after)}")
    print("判定:", "全部撤销成功（以交易所侧复查为准）" if not still else f"仍在挂: {still}")

    data = c._make_request("GET", "/api/v5/trade/orders-pending?instType=SWAP")
    if not data or str(data.get("code")) != "0":
        print(f"在途挂单复查失败（不影响上面的条件单判定）: {data}")
    else:
        mine = [o for o in (data.get("data") or []) if o.get("instId") == SYMBOL]
        print(f"\n{SYMBOL} 普通在途挂单 {len(mine)} 笔（用户的单不应被动）:")
        for o in mine:
            print(f"  ordId={o.get('ordId')} {o.get('side')} {o.get('ordType')} sz={o.get('sz')} "
                  f"px={o.get('px')} clOrdId='{o.get('clOrdId')}' state={o.get('state')}")


if __name__ == "__main__":
    main()
