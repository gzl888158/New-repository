"""只读探针：orders-history 的 begin/end 与翻页语义，决定回填工具的窗口口径。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "ops"))

import importlib.util  # noqa: E402
import sqlite3  # noqa: E402
import time  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "backfill_cl_ord_id", ROOT / "scripts" / "ops" / "backfill_cl_ord_id.py")
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)

api = bf.Okx(bf._load_settings())
SYM = "ARB-USDT-SWAP"

con = sqlite3.connect(f"file:{ROOT / 'data' / 'orders.db'}?mode=ro", uri=True)
con.row_factory = sqlite3.Row
n_all = con.execute(
    "SELECT COUNT(*) c FROM orders WHERE symbol=? AND status IN ('filled','cancelled','partial_filled') "
    "AND exchange_order_id<>'' AND (cl_ord_id IS NULL OR cl_ord_id='')", (SYM,)).fetchone()["c"]
n30 = con.execute(
    "SELECT COUNT(*) c FROM orders WHERE symbol=? AND status IN ('filled','cancelled','partial_filled') "
    "AND exchange_order_id<>'' AND (cl_ord_id IS NULL OR cl_ord_id='') AND create_time>=?",
    (SYM, time.time() - 30 * 86400)).fetchone()["c"]
n7 = con.execute(
    "SELECT COUNT(*) c FROM orders WHERE symbol=? AND status IN ('filled','cancelled','partial_filled') "
    "AND exchange_order_id<>'' AND (cl_ord_id IS NULL OR cl_ord_id='') AND create_time>=?",
    (SYM, time.time() - 7 * 86400)).fetchone()["c"]
mn = con.execute(
    "SELECT MIN(create_time) t FROM orders WHERE symbol=? AND create_time>=?",
    (SYM, time.time() - 30 * 86400)).fetchone()["t"]
con.close()
print(f"{SYM} 待回填: 全量={n_all} 30天={n30} 7天={n7} 30天最早创建={time.strftime('%m-%d', time.localtime(mn))}")

begin = int(mn * 1000) - 3 * 86400_000
end = int(time.time() * 1000)

p1 = api.get(f"/api/v5/trade/orders-history?instType=SWAP&instId={SYM}"
             f"&begin={begin}&end={end}&limit=100")
print(f"带 begin/end: 返回={len(p1)} ts范围="
      f"{time.strftime('%m-%d %H:%M', time.localtime(min(int(o.get('ts') or 0) for o in p1)/1000)) if p1 else '-'} ~ "
      f"{time.strftime('%m-%d %H:%M', time.localtime(max(int(o.get('ts') or 0) for o in p1)/1000)) if p1 else '-'}")
print("  样本键:", sorted(p1[0].keys())[:20] if p1 else "-")
print("  state分布:", {s: sum(1 for o in p1 if o.get('state') == s)
                       for s in {o.get('state') for o in p1}})
print("  空clOrdId:", sum(1 for o in p1 if not o.get('clOrdId')))

p2 = api.get(f"/api/v5/trade/orders-history?instType=SWAP&instId={SYM}&limit=100")
print(f"不带时间: 返回={len(p2)} 最早ts="
      f"{time.strftime('%m-%d', time.localtime(min(int(o.get('ts') or 0) for o in p2)/1000)) if p2 else '-'}")

if len(p1) >= 100:
    cur = min(int(o.get("ts") or 0) for o in p1)
    p3 = api.get(f"/api/v5/trade/orders-history?instType=SWAP&instId={SYM}"
                 f"&begin={begin}&end={end}&limit=100&after={cur}")
    print(f"after 翻页: 返回={len(p3)}")
else:
    print(f"after 翻页: 首页已满 {len(p1)}<100，无需翻页 —— 说明交易所侧该窗口只认到这些")
