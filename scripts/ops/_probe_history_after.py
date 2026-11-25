"""只读探针：orders-history 的 after 游标到底按哪个时间字段翻页。"""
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

SYM = "ARB-USDT-SWAP"
api = bf.Okx(bf._load_settings())


def _ms(field, rows):
    vals = [int(r.get(field) or 0) for r in rows if r.get(field)]
    return min(vals) if vals else 0


def _show(tag, page):
    if not page:
        print(f"  {tag}: 0 条")
        return
    print(f"  {tag}: {len(page)} 条 cTime "
          f"{time.strftime('%m-%d %H:%M', time.localtime(_ms('cTime', page)/1000))}~"
          f"{time.strftime('%m-%d %H:%M', time.localtime(max(int(r['cTime']) for r in page)/1000))}"
          f" 带clOrdId={sum(1 for r in page if r.get('clOrdId'))}")


base = f"/api/v5/trade/orders-history?instType=SWAP&instId={SYM}&limit=100"
p0 = api.get(base)
_show("无 begin/end 首页", p0)
c = _ms("cTime", p0)
time.sleep(0.2)
_show(f"无 begin/end after=cTime{c}", api.get(base + f"&after={c}"))
time.sleep(0.2)
f = _ms("fillTime", p0)
_show(f"无 begin/end after=fillTime{f}", api.get(base + f"&after={f}" if f else base))

begin = int((time.time() - 30 * 86400) * 1000)
end = int(time.time() * 1000)
bw = f"/api/v5/trade/orders-history?instType=SWAP&instId={SYM}&limit=100&begin={begin}&end={end}"
q0 = api.get(bw)
_show("带 30 天窗口首页", q0)
time.sleep(0.2)
cq = _ms("cTime", q0)
_show(f"带窗口 after=cTime{cq}", api.get(bw + f"&after={cq}"))
time.sleep(0.2)
# 用最早一条的 ordId 之前？OKX 归档接口试一口
try:
    arch = api.get("/api/v5/trade/orders-history-archive?instType=SWAP&instId="
                   f"{SYM}&limit=100&begin={begin}&end={end}")
    _show("归档接口", arch)
except Exception as e:
    print(f"  归档接口失败: {e}")

con = sqlite3.connect(f"file:{ROOT / 'data' / 'orders.db'}?mode=ro", uri=True)
n = con.execute("SELECT COUNT(*) FROM orders WHERE symbol=? AND create_time>=?",
                (SYM, time.time() - 30 * 86400)).fetchone()[0]
con.close()
print(f"本地 ARB 30 天订单行={n}")
