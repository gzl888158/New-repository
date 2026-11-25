"""只读探针：本地是否已有可用来回填 orders.cl_ord_id 的 ordId→clOrdId 数据源。"""
import sqlite3

for db in ("data/trading.db", "data/orders.db"):
    print(f"=== {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    for t in names:
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({t})").fetchall()]
        hit = [c for c in cols if "cl" in c.lower() or "ord" in c.lower()]
        if any("clord" in c.lower() or "cl_ord" in c.lower() for c in cols):
            n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"  [clid] {t} rows={n} cols={cols}")
        elif t in ("orders",):
            n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"  [table] {t} rows={n} cols={cols}")
    conn.close()

conn = sqlite3.connect("file:data/orders.db?mode=ro", uri=True)
print("=== orders.db 明细")
for st, total, nulls, with_ex in conn.execute(
    "SELECT status, COUNT(*), SUM(CASE WHEN cl_ord_id IS NULL OR cl_ord_id='' THEN 1 ELSE 0 END), "
    "SUM(CASE WHEN exchange_order_id IS NOT NULL AND exchange_order_id<>'' THEN 1 ELSE 0 END) "
    "FROM orders GROUP BY status ORDER BY 2 DESC"):
    print(f"  {st:20s} rows={total:6d} cl_null={nulls:6d} has_exid={with_ex:6d}")
mn, mx = conn.execute(
    "SELECT MIN(create_time), MAX(create_time) FROM orders "
    "WHERE (cl_ord_id IS NULL OR cl_ord_id='') AND exchange_order_id IS NOT NULL "
    "AND exchange_order_id<>'' AND status IN ('filled','cancelled','partial_filled')").fetchone()
import datetime


def _d(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else "None"


print(f"  需回填时间范围: {_d(mn)} ~ {_d(mx)}")
cnt = conn.execute(
    "SELECT COUNT(*) FROM orders WHERE (cl_ord_id IS NULL OR cl_ord_id='') "
    "AND exchange_order_id IS NOT NULL AND exchange_order_id<>'' "
    "AND status IN ('filled','cancelled','partial_filled')").fetchone()[0]
print(f"  需回填行数: {cnt}")
conn.close()
