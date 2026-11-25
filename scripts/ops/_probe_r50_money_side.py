# -*- coding: utf-8 -*-
"""第50轮前置取证 B（只读）：03:14 冻结 / 03:17 减仓的资金面事实 + 豁免与持仓重叠。

判据：orders.create_time 是 epoch 秒（不是毫秒、不是文本）；只读 URI 打开，绝不写。
"""
import io
import json
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BOOT = time.mktime(time.strptime("2026-11-20 21:54:42", "%Y-%m-%d %H:%M:%S"))


def rows(db, sql, args=()):
    con = sqlite3.connect("file:" + os.path.join(ROOT, "data", db).replace("\\", "/") + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def fmt(ts):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def main():
    print("=== A. 自举订单逐笔（64 行，按时间）")
    rs = rows("orders.db",
              "SELECT symbol,side,order_type,quantity,filled_quantity,status,reject_reason,"
              "cl_ord_id,strategy,create_time FROM orders WHERE create_time>=? ORDER BY create_time",
              (BOOT,))
    for r in rs:
        print("  %s %-14s %-5s %-10s qty=%-12s fill=%-10s %-9s %-34s %s" % (
            fmt(r["create_time"]), r["symbol"], r["side"], r["order_type"],
            r["quantity"], r["filled_quantity"], r["status"], str(r["reject_reason"])[:34],
            str(r["cl_ord_id"])[:26]))

    print("=== B. 今日 trade_records（真实成交/资金面）")
    tr = rows("trading.db",
              "SELECT id,symbol,side,quantity,price,pnl,fee,timestamp,close_time,strategy_name "
              "FROM trade_records WHERE coalesce(timestamp,'')>='2026-11-20T21:54:42' "
              "ORDER BY id", ())
    print("  rows", len(tr))
    for r in tr[-25:]:
        print("  ", {k: r[k] for k in ("timestamp", "symbol", "side", "quantity", "price", "pnl", "fee", "strategy_name")})

    print("=== C. risk_events.jsonl 结构与实际字段")
    p = os.path.join(ROOT, "data", "risk_events.jsonl")
    if os.path.exists(p):
        lines = io.open(p, encoding="utf-8", errors="replace").read().splitlines()
        print("  file lines", len(lines), "size", os.path.getsize(p),
              "mtime", fmt(os.path.getmtime(p)))
        if lines:
            print("  last keys", sorted(json.loads(lines[-1]).keys()))
            print("  last row", lines[-1][:220])
    else:
        print("  MISSING")
    print("  risk_events 表(trading.db) 今日:",
          rows("trading.db", "SELECT count(*) c FROM risk_events WHERE timestamp>='2026-11-20T21:54:42'"))

    print("=== D. 当前本地持仓 vs 豁免表（#224 上膛会放开谁）")
    pos = json.loads(io.open(os.path.join(ROOT, "data", "position_state.json"), encoding="utf-8").read())
    items = pos if isinstance(pos, list) else list(pos.values())
    live = []
    for x in items:
        if isinstance(x, dict) and (x.get("quantity") or x.get("size")):
            live.append((x.get("symbol"), x.get("side"), x.get("quantity") or x.get("size"),
                         x.get("strategy_name") or x.get("strategy")))
    print("  position_state 非零条目", len(live))
    for x in live:
        print("   ", x)
    ov = json.loads(io.open(os.path.join(ROOT, "data", "manual_override_positions.json"),
                            encoding="utf-8").read())
    ent = ov if isinstance(ov, list) else (ov.get("positions") or ov.get("overrides") or list(ov.values()))
    syms = set()
    for e in (ent if isinstance(ent, list) else []):
        s = e.get("symbol") if isinstance(e, dict) else str(e)
        if s:
            syms.add(str(s))
    print("  豁免登记键数", len(syms))
    bare = {s.split(":")[0] for s in syms}
    print("  去 side 后的裸 symbol 数", len(bare))
    held = {str(x[0]) for x in live}
    print("  本地持仓里命中豁免（＝上膛后仍被保护、不会放开）:", sorted(held & bare))
    print("  豁免表里本地无仓（＝交易所确认后可放开）:", len(bare - held))


if __name__ == "__main__":
    main()
