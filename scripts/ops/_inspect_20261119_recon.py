# -*- coding: utf-8 -*-
"""2026-11-19 巡检：成交明细 + 拒单原因分布 + 交易所侧对账（只读探测）。"""
import json
import sqlite3
import time

con = sqlite3.connect('data/orders.db')
con.row_factory = sqlite3.Row
cur = con.cursor()
now = time.time()

print('== 近24h filled 明细:')
for r in cur.execute(
        "SELECT symbol, side, price, quantity, filled_quantity, strategy, "
        "create_time, update_time FROM orders WHERE status='filled' "
        "AND create_time > ? ORDER BY create_time DESC", (now - 86400,)):
    d = dict(r)
    d['t'] = time.strftime('%m-%d %H:%M', time.localtime(d.pop('create_time')))
    print(d)

print('\n== 近24h 拒单原因分布:')
reasons = {}
for r in cur.execute(
        "SELECT raw_json FROM orders WHERE status='rejected' AND create_time > ?",
        (now - 86400,)):
    try:
        j = json.loads(r['raw_json'])
        reason = (j.get('reject_reason') or j.get('reason')
                  or j.get('rejectReason') or 'unknown')
        reasons[reason] = reasons.get(reason, 0) + 1
    except Exception:
        reasons['<unparsable>'] = reasons.get('<unparsable>', 0) + 1
for k, v in sorted(reasons.items(), key=lambda x: -x[1]):
    print(f'  {k}: {v}')

print('\n== reconciliation 疑似差异单（近2h非终态且无持仓）:')
for r in cur.execute(
        "SELECT cl_ord_id, algo_id, symbol, side, price, quantity, status, "
        "strategy, create_time FROM orders WHERE create_time > ? "
        "AND status NOT IN ('filled','rejected','canceled','cancelled') "
        "ORDER BY create_time DESC", (now - 7200,)):
    d = dict(r)
    d['t'] = time.strftime('%m-%d %H:%M', time.localtime(d.pop('create_time')))
    print(d)
