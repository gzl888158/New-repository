"""第十九轮只读探针：逐仓核对交易所持仓 vs 本地 open 行（#136/#120/#134）。

只发 GET，不撤不改不下单，不写 data/，不写 trading.db。草稿，永不提交。
"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))


def _load_ops(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, str(REPO / "scripts" / "ops" / filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    edc = _load_ops("exchange_drift_check.py", "edc_r19")
    okx = edc.Okx(edc._load_settings())

    env = okx.get("/api/v5/account/positions", auth=True)
    if not isinstance(env, dict) or env.get("code") != "0":
        print("问不到：positions REST 失败/信封异常 code=%r" % (env.get("code") if isinstance(env, dict) else type(env)))
        return 2
    positions = env.get("data") or []
    print("=== 交易所逐仓（GET /account/positions，只读）===")
    # ctVal 不在 positions 响应里（实测缺失）⇒ 必须从 instruments 取；取不到就「问不到」，绝不渲染 0
    ctval_map = {}
    for p in positions:
        inst = p.get("instId")
        if inst in ctval_map:
            continue
        ie = okx.get("/api/v5/public/instruments?instType=SWAP&instId=%s" % inst, auth=False)
        data = (ie.get("data") or []) if isinstance(ie, dict) else []
        cv = float(data[0].get("ctVal") or 0) if data else 0.0
        ctval_map[inst] = cv
        if cv <= 0:
            print("  问不到 %s 的 ctVal（instruments 返回空/0）——数量口径不可核验，不渲染差额" % inst)
    tot_pos = 0.0
    tot_margin = 0.0
    unverifiable = []
    for p in positions:
        inst = p.get("instId")
        pos = float(p.get("pos") or 0)
        ctval = ctval_map.get(inst, 0.0)
        margin = float(p.get("margin") or 0)
        tot_margin += margin
        if ctval <= 0:
            unverifiable.append(inst)
            coin = None
        else:
            coin = pos * ctval
            tot_pos += abs(coin)
        # 独立互证：notionalUsd / markPx 应≈|币|
        notion = float(p.get("notionalUsd") or 0)
        mark = float(p.get("markPx") or 0)
        cross = notion / mark if mark > 0 else None
        print("  %-16s posSide=%-5s mgnMode=%-8s pos=%s张 ctVal=%s ⇒ %s币 avgPx=%s margin=%.6f lever=%s"
              % (inst, p.get("posSide"), p.get("mgnMode"), p.get("pos"), ctval or "问不到",
                 ("%.6f" % coin) if coin is not None else "问不到",
                 p.get("avgPx"), margin, p.get("lever")))
        print("      posId=%s cTime=%s uTime=%s upl=%s notionalUsd=%s markPx=%s"
              % (p.get("posId"), p.get("cTime"), p.get("uTime"), p.get("upl"), p.get("notionalUsd"), p.get("markPx")))
        if cross is not None and coin is not None:
            print("      互证 notionalUsd/markPx=%.6f vs pos×ctVal=%.6f 偏差=%+.6f %s"
                  % (cross, abs(coin), cross - abs(coin), "OK" if abs(cross - abs(coin)) < 0.001 else "不一致"))
        if margin > 0 and coin is not None and p.get("avgPx") and float(p.get("lever") or 0) > 0:
            implied = abs(coin) * float(p["avgPx"]) / float(p["lever"])
            print("      互证 |币|×avgPx/lever=%.6f vs margin=%.6f 偏差=%+.6f %s"
                  % (implied, margin, implied - margin, "OK" if abs(implied - margin) < 0.01 else "不一致"))
    print("  合计 |币|=%.6f  margin=%.6f  仓位数=%d  不可核验=%s"
          % (tot_pos, tot_margin, len(positions), unverifiable or "无"))

    print()
    print("=== 本地 open 行（只读 sqlite）===")
    c = sqlite3.connect("file:%s?mode=ro" % (REPO / "data" / "trading.db"), uri=True)
    c.row_factory = sqlite3.Row
    rows = c.execute(
        "select id,symbol,side,quantity,filled_price,margin,strategy_name,leverage,create_time,trace_id "
        "from trade_records where status='open' order by create_time"
    ).fetchall()
    loc_swap_qty = 0.0
    loc_swap_margin = 0.0
    for r in rows:
        print("  %-16s %-5s qty=%-10s px=%-10s margin=%.6f lev=%s %-10s %s"
              % (r["symbol"], r["side"], r["quantity"], r["filled_price"], r["margin"],
                 r["leverage"], r["strategy_name"], r["create_time"]))
        if r["symbol"].endswith("-SWAP"):
            loc_swap_qty += float(r["quantity"])
            loc_swap_margin += float(r["margin"])
    c.close()
    print("  本地合约合计 qty=%.6f  margin=%.6f  行数=%d"
          % (loc_swap_qty, loc_swap_margin, sum(1 for r in rows if r["symbol"].endswith("-SWAP"))))

    print()
    print("=== 差额 ===")
    if unverifiable or tot_pos <= 0:
        print("  数量口径**问不到**（ctVal 缺失或交易所零持仓）⇒ 不渲染数量差额，不输出百分比")
    else:
        print("  数量：本地 %.6f − 交易所 %.6f = %+.6f 币（%+.2f%%）"
              % (loc_swap_qty, tot_pos, loc_swap_qty - tot_pos,
                 100 * (loc_swap_qty - tot_pos) / tot_pos))
        print("  每仓高报倍数：%.4f" % (loc_swap_qty / tot_pos))
    print("  保证金：本地 %.6f − 交易所 %.6f = %+.6f U"
          % (loc_swap_margin, tot_margin, loc_swap_margin - tot_margin))
    print("cleanup=ok (只读 GET + mode=ro，未写 data/ 未写 trading.db)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())