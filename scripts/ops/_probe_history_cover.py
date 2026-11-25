"""只读探针：orders-history 到底能不能覆盖 30 天窗口里的本地已受理订单。"""
import importlib.util
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
_spec = importlib.util.spec_from_file_location(
    "backfill_cl_ord_id", ROOT / "scripts" / "ops" / "backfill_cl_ord_id.py")
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)

SYM = sys.argv[1] if len(sys.argv) > 1 else "ARB-USDT-SWAP"
DAYS = 30
con = sqlite3.connect(f"file:{ROOT / 'data' / 'orders.db'}?mode=ro", uri=True)
con.row_factory = sqlite3.Row
cands = [dict(r) for r in con.execute(
    "SELECT trace_id, exchange_order_id, create_time, status FROM orders WHERE symbol=? "
    "AND status IN ('filled','cancelled','partial_filled') AND exchange_order_id<>'' "
    "AND (cl_ord_id IS NULL OR cl_ord_id='') AND create_time>=? ORDER BY create_time ASC",
    (SYM, time.time() - DAYS * 86400)).fetchall()]
con.close()
print(f"{SYM} 候选={len(cands)} 创建范围="
      f"{time.strftime('%m-%d', time.localtime(cands[0]['create_time']))}~"
      f"{time.strftime('%m-%d', time.localtime(cands[-1]['create_time']))}")

api = bf.Okx(bf._load_settings())
begin = int(cands[0]["create_time"] * 1000) - 3 * 86400_000
end = int(time.time() * 1000)
cursor, rows, pages = None, [], 0
while pages < 40:
    p = (f"?instType=SWAP&instId={SYM}&begin={begin}&end={end}&limit=100")
    if cursor:
        p += f"&after={cursor}"
    page = api.get("/api/v5/trade/orders-history" + p)
    pages += 1
    rows.extend(page)
    if len(page) < 100:
        print(f"  第{pages}页 {len(page)} 条 -> 自然结束")
        break
    cursor = min(bf._order_ms(o) for o in page)
    time.sleep(0.2)

by_ord = {str(o.get("ordId")): o for o in rows}
have_cl = {k: o for k, o in by_ord.items() if o.get("clOrdId")}
min_ms = min((bf._order_ms(o) for o in rows), default=0)
print(f"拉取: 页={pages} 行={len(rows)} 去重={len(by_ord)} 带clOrdId={len(have_cl)} "
      f"最早cTime={time.strftime('%m-%d %H:%M', time.localtime(min_ms/1000)) if min_ms else '-'}")
hit = sum(1 for c in cands if c["exchange_order_id"] in have_cl)
print(f"覆盖: 候选中能在交易所回执里带上 clOrdId 的 = {hit}/{len(cands)}")
missing = [c["exchange_order_id"] for c in cands if c["exchange_order_id"] not in by_ord]
print(f"完全查不到该 ordId 的候选 = {len(missing)} 示例={missing[:3]}")
in_but_no_cl = [c["exchange_order_id"] for c in cands
                if c["exchange_order_id"] in by_ord and not by_ord[c["exchange_order_id"]].get("clOrdId")]
print(f"查得到但交易所侧 clOrdId 为空 = {len(in_but_no_cl)}")
