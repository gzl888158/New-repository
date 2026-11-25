#!/usr/bin/env python3
"""#201 只读取证：逐张订单/条件单的归属核对 + 豁免表 32 键对当仓实盘持仓的身份试算。

无副作用：只调 GET /account/positions、/trade/orders-pending、/trade/orders-algo-pending，
只读 data/*.json 与 trading.db（sqlite `mode=ro`）。不下单、不撤单、不写任何文件。

判据一律用生产代码本体（`kernel.order_ownership` / `kernel.algo_order_scope`），
不在探针里另起一套口径——否则试算结论与实盘行为可能不同源。

#196：日志 sink 目录在 import 应用模块之前改到临时目录，探针日志不进实盘 app log。
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

BASE = Path(r"E:/新建文件夹/okx_quant_trading")
os.chdir(str(BASE))
sys.path.insert(0, str(BASE))
# Windows 控制台默认 GBK，探针里的中文/符号必须先改流编码，否则半路 UnicodeEncodeError
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
# #208：日志目录覆盖现在只认"显式自证的离线会话"，只读探针属于这一类，两个变量必须成对设
os.environ["OKQUANT_TEST_SESSION"] = "1"
os.environ["OKQUANT_LOG_DIR"] = tempfile.mkdtemp(prefix="probe201_logs_")

env_path = BASE / ".env"
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip())


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def main():
    from configs.settings import load_config
    from core.okx_client import OKXClient
    from kernel.order_ownership import is_own_order, prefix_from_config
    from kernel.algo_order_scope import ALGO_OWN_PREFIXES, algo_client_id, is_own_algo_id

    cfg = load_config()
    okx_cfg = cfg.get("okx", {}) if isinstance(cfg, dict) else {}
    prefix = prefix_from_config(cfg)
    print(f"=== #201 归属试算  is_testnet={okx_cfg.get('is_testnet')}  own_prefix={prefix!r} "
          f"algo_own_prefixes={ALGO_OWN_PREFIXES} ===")

    client = OKXClient(cfg)

    # ---------- [1] 交易所持仓（fail-closed：None 与 [] 必须区分） ----------
    positions = client.get_positions_checked()
    print(f"\n[1] get_positions_checked → {'查询失败(None)' if positions is None else f'{len(positions)} 行'}")
    live = {}
    for p in positions or []:
        if abs(_f(p.get("pos"))) <= 0:
            continue
        sym, side = p.get("instId"), p.get("posSide")
        live[sym] = live.get(sym, {})
        live[sym][side] = {
            "pos": _f(p.get("pos")), "notional": _f(p.get("notionalUsd")),
            "upl": _f(p.get("upl")), "mgnRatio": _f(p.get("mgnRatio")),
        }
        print(f"    {sym} {side} pos={p.get('pos')} notional={p.get('notionalUsd')} upl={p.get('upl')}")

    # ---------- [2] 普通挂单归属 ----------
    orders = client.get_orders_checked("SWAP")
    print(f"\n[2] get_orders_checked(SWAP) → {'查询失败(None)' if orders is None else f'{len(orders)} 张'}")
    own_n = foreign_n = blank_n = 0
    for o in orders or []:
        cid = str(o.get("clOrdId") or "")
        own = is_own_order(cid, prefix)
        own_n += own
        foreign_n += (not own and bool(cid))
        blank_n += (not own and not cid)
        print(f"    {'自有' if own else '外部'} clOrdId={cid!r} {o.get('instId')} {o.get('side')}"
              f" sz={o.get('sz')} state={o.get('state')}")
    print(f"    小计：自有 {own_n} / 外部有标识 {foreign_n} / 空前缀无标识 {blank_n}")

    # ---------- [3] 条件单归属（三重判据：okxqt ∪ 引擎生成前缀 ∪ 本地登记 algoId） ----------
    reg = {}
    reg_path = BASE / "data" / "conditional_orders.json"
    if reg_path.exists():
        reg = (json.loads(reg_path.read_text(encoding="utf-8")) or {}).get("active_orders") or {}
    algos = client.get_algo_orders()
    print(f"\n[3] get_algo_orders → {'查询失败(None)' if algos is None else f'{len(algos)} 张'}"
          f"，本地登记 active_orders={len(reg)} 条")
    for a in algos or []:
        cid = algo_client_id(a)
        aid = str(a.get("algoId") or "")
        by_prefix = is_own_algo_id(cid, prefix)
        by_reg = aid in reg
        print(f"    自有={by_prefix or by_reg} 前缀判据={by_prefix} 登记判据={by_reg} "
              f"algoClOrdId={cid!r} algoId={aid} {a.get('instId')} {a.get('side')} "
              f"sz={a.get('sz')} state={a.get('state')}")
    orphan_reg = [k for k in reg if algos and k not in {str(a.get("algoId") or "") for a in algos}]
    print(f"    登记在本地但交易所已无（幽灵登记）: {len(orphan_reg)} {orphan_reg[:5]}")

    # ---------- [4] 本地持仓账本的身份（strategy_name 是引擎自有的直接证据） ----------
    ps = {}
    ps_path = BASE / "data" / "position_state.json"
    if ps_path.exists():
        ps = (json.loads(ps_path.read_text(encoding="utf-8")) or {}).get("positions") or {}
    print(f"\n[4] position_state.json 本地账本 {len(ps)} 条")
    for k, v in ps.items():
        print(f"    {k} qty={v.get('quantity')} strategy={v.get('strategy_name')!r} "
              f"entry_time={v.get('entry_time')} notional={v.get('notional_usd')}")

    # ---------- [5] 豁免表 32 键 × 实盘持仓身份 ----------
    wl_path = BASE / "data" / "manual_override_positions.json"
    wl = json.loads(wl_path.read_text(encoding="utf-8")) or {}
    wl_symbols = {str(k).split(":")[0] for k in wl}
    print(f"\n[5] 豁免表 {len(wl)} 键 / {len(wl_symbols)} 个 symbol（生产判据粒度=symbol，非 symbol:side）")
    bucket_live, bucket_dead = [], []
    for key, ent in sorted(wl.items()):
        sym = str(key).split(":")[0]
        if sym not in live:
            bucket_dead.append(key)
            continue
        bucket_live.append((key, sym, ent, live[sym]))
    print(f"    无对应实仓（陈旧豁免，#129 上膛后才会被摘）: {len(bucket_dead)}")
    print(f"    有对应实仓（豁免正在生效）: {len(bucket_live)}")
    for key, sym, ent, sides in bucket_live:
        local = ps.get(key) or ps.get(f"{sym}:net") or {}
        strat = local.get("strategy_name") or "(本地账本无此仓)"
        reg_for_sym = [aid for aid, v in reg.items() if v.get("symbol") == sym]
        print(f"    ▶ {key}: 交易所 {sides} | 登记 qty={ent.get('qty')} @{ent.get('registered_at')} "
              f"| 本地 strategy_name={strat!r} | 引擎条件单 {len(reg_for_sym)} 张")
        engine_own = strat not in ("(本地账本无此仓)", "manual_override")
        print(f"      ⇒ 归属证据：{'引擎自有仓被豁免遮蔽（#170 受害者）' if engine_own else '与登记一致/无引擎证据'}")

    # ---------- [6] 数据库里未平仓记录的策略署名（第三个独立证据源） ----------
    db_path = BASE / "data" / "trading.db"
    if db_path.exists():
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        rows = con.execute(
            "select symbol, side, strategy_name, quantity, create_time from trade_records "
            "where (close_time is null or close_time='') order by id desc limit 12").fetchall()
        con.close()
        print(f"\n[6] trading.db 未平仓记录（近 12 条）")
        for r in rows:
            print(f"    {r[0]} {r[1]} strategy={r[2]!r} qty={r[3]} at={r[4]}")

    print("\n=== 结论口径 ===")
    print(f"  豁免遮蔽的引擎自有仓 = 上面 ▶ 行中标注「#170 受害者」的条数")
    print(f"  条件单归属失配（交易所在管但前缀/登记两判据均否）= 需人工复核，方向是少处置")


if __name__ == "__main__":
    main()
