# -*- coding: utf-8 -*-
"""2026-11-19 巡检：orders.db 近期订单活动与对账差异排查（只读）。"""
import sqlite3
import time

con = sqlite3.connect('data/orders.db')
con.row_factory = sqlite3.Row
cur = con.cursor()

tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")]
print('tables:', tables)

now = time.time()
for t in tables:
    try:
        cols = [c[1] for c in cur.execute(f'PRAGMA table_info({t})')]
        n = cur.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
        print(f'\n== {t} rows={n} cols={cols}')
    except Exception as e:
        print(t, 'ERR', e)

# 近24h成交与拒单
cols = [c[1] for c in cur.execute('PRAGMA table_info(orders)')]
print('\n-- 近24h按status分布:')
for r in cur.execute(
        "SELECT status, COUNT(*) c FROM orders WHERE create_time > ? GROUP BY 1",
        (now - 86400,)):
    print(dict(r))
print('\n-- 近24h最近15笔:')
for r in cur.execute(
        "SELECT trace_id, exchange_order_id, cl_ord_id, algo_id, symbol, side, "
        "order_type, price, quantity, filled_quantity, status, strategy, "
        "create_time, update_time FROM orders ORDER BY create_time DESC LIMIT 15"):
    d = dict(r)
    if d.get('create_time') and d['create_time'] < 10 ** 12:
        d['create_time_h'] = time.strftime('%m-%d %H:%M:%S', time.localtime(d['create_time']))
    print(d)
