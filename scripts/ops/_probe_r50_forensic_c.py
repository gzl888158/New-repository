# -*- coding: utf-8 -*-
"""第50轮前置取证 C（只读）：成交/风险事件/豁免重叠/交易所真相。

判据纪律：
  · trade_records/risk_events 的时间列格式先看样例再定谓词（#212/#227 的教训：
    类型不匹配的谓词会静默报「干净」）；
  · quantity 是币数、filled_quantity 是张数（#212），比值必须除以 ctVal 才有意义；
  · 交易所侧只读（get_positions_checked / get_algo_orders），绝不动单。
"""
import io
import json
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
BOOT = "2026-11-20 21:54:42"


def ro(db):
    con = sqlite3.connect("file:" + os.path.join(ROOT, "data", db).replace("\\", "/") + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def main():
    con = ro("trading.db")
    print("=== B. trade_records 样本格式 + 今日新行")
    for r in con.execute("SELECT id,create_time,close_time FROM trade_records ORDER BY id DESC LIMIT 3"):
        print("   sample", dict(r))
    n = con.execute("SELECT count(*) c FROM trade_records WHERE create_time>=?", (BOOT,)).fetchone()["c"]
    print("   create_time>='BOOT' 行数", n)
    for r in con.execute("SELECT id,symbol,side,quantity,price,filled_price,pnl,fees,status,"
                         "strategy_name,exit_reason,create_time,close_time FROM trade_records "
                         "WHERE create_time>=? ORDER BY id", (BOOT,)):
        print("   ", dict(r))
    print("   risk_events 样本", [dict(x) for x in con.execute(
        "SELECT * FROM risk_events ORDER BY id DESC LIMIT 2")])
    print("   risk_events 自举计数", [dict(x) for x in con.execute(
        "SELECT event_type,count(*) c FROM risk_events WHERE timestamp>=? GROUP BY 1 ORDER BY 2 DESC LIMIT 10", (BOOT,))])
    print("   account_history 最新 3", [dict(x) for x in con.execute(
        "SELECT * FROM account_history ORDER BY rowid DESC LIMIT 3")])
    con.close()

    print("=== C. 本地持仓 / 豁免表 / 交易所持仓 三方对齐")
    pos = json.loads(io.open(os.path.join(ROOT, "data", "position_state.json"), encoding="utf-8").read())
    items = pos if isinstance(pos, list) else list(pos.values())
    local = []
    for x in items:
        if isinstance(x, dict):
            local.append(x)
    print("  position_state 条目", len(local))
    for x in local:
        print("   ", {k: x.get(k) for k in ("symbol", "side", "quantity", "entry_price",
                                            "mark_price", "unrealized_pnl", "strategy_name", "status")})
    ov = json.loads(io.open(os.path.join(ROOT, "data", "manual_override_positions.json"),
                            encoding="utf-8").read())
    ent = ov if isinstance(ov, list) else (ov.get("positions") or ov.get("overrides") or [])
    keys = []
    for e in ent:
        keys.append(e.get("symbol") if isinstance(e, dict) else str(e))
    print("  豁免登记数", len(keys), "样例", keys[:4])
    bare = {str(k).split(":")[0] for k in keys if k}
    print("  裸 symbol 数", len(bare))

    try:
        import yaml
        from core.okx_client import OKXClient
        cfg = yaml.safe_load(io.open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
        client = OKXClient(cfg)
        got = client.get_positions_checked() if hasattr(client, "get_positions_checked") else None
        exch = got[0] if isinstance(got, tuple) else got
        print("  交易所持仓 checked:", None if exch is None else len(exch))
        held = set()
        for p in (exch or []):
            inst = p.get("instId")
            sz = p.get("pos") or p.get("position")
            if inst and sz not in (None, "", "0"):
                held.add(inst)
        print("  交易所非零持仓", sorted(held))
        print("  交易所无仓但仍在豁免表（上膛后 liveness 可放开）:", sorted(bare - held))
        print("  交易所有仓且在豁免表（上膛后仍保护、不会放开）:", sorted(bare & held))
        specs = {}
        for inst in sorted(held):
            try:
                sp = client.get_instrument_details(inst)
                specs[inst] = {k: sp.get(k) for k in ("ctVal", "ctValCcy", "lotSz", "minSz", "instType")}
            except Exception as e:
                specs[inst] = {"ERR": type(e).__name__ + ":" + str(e)[:50]}
        print("  ctVal 规格", json.dumps(specs, ensure_ascii=False))
    except Exception as e:
        print("  交易所读取失败:", type(e).__name__, str(e)[:200])


if __name__ == "__main__":
    main()
