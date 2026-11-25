"""#59 只读取证 v2：按 create_time（epoch float）过滤，算拒因覆盖率 + 重复开仓被拦的真实层次。"""
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime

BOOT = datetime(2026, 11, 19, 12, 41, 30).timestamp()
DAY0 = datetime(2026, 11, 19, 0, 0, 0).timestamp()

con = sqlite3.connect("file:data/orders.db?mode=ro", uri=True)
con.row_factory = sqlite3.Row


def ts(v):
    return datetime.fromtimestamp(v).strftime("%H:%M:%S")


print("=== 全表基线 ===")
for r in con.execute("SELECT MIN(create_time) a, MAX(create_time) b, COUNT(*) c FROM orders"):
    print("rows=%d  span %s .. %s" % (r["c"], ts(r["a"]), ts(r["b"])))

print("\n=== 今日按 status 的订单分布（拒单口径）===")
for r in con.execute("SELECT status, COUNT(*) c, SUM(CASE WHEN reject_reason IS NOT NULL AND "
                     "reject_reason<>'' THEN 1 ELSE 0 END) w FROM orders WHERE create_time>=? "
                     "GROUP BY status ORDER BY c DESC", (DAY0,)):
    print("%-12s %6d  带拒因 %6d" % (r["status"], r["c"], r["w"]))

print("\n=== boot 12:41:30 之后：拒因分布 ===")
rows = con.execute("SELECT create_time t, reject_reason rr, strategy s, symbol sym, side sd "
                   "FROM orders WHERE create_time>=? AND status='rejected' ORDER BY t", (BOOT,)).fetchall()
print("rejected 合计 %d 笔（%.1f 起）" % (len(rows), (BOOT and (rows[-1]["t"] - BOOT) / 3600 if rows else 0)))
c_rr, c_strat, c_sym, pair = Counter(), Counter(), Counter(), Counter()
for r in rows:
    c_rr[r["rr"] or "(NULL)"] += 1
    c_strat[r["s"] or "(NULL)"] += 1
    c_sym[r["sym"]] += 1
    pair[(r["s"], r["sym"], r["rr"])] += 1
n = max(len(rows), 1)
print("-- 拒因 --")
for k, v in c_rr.most_common():
    print("%6d %5.1f%%  %s" % (v, 100.0 * v / n, k))
print("-- 策略 --")
for k, v in c_strat.most_common():
    print("%6d %5.1f%%  %s" % (v, 100.0 * v / n, k))
print("-- 策略×标的×拒因 Top12 --")
for (s, sym, rr), v in pair.most_common(12):
    print("%6d  %-10s %-16s %s" % (v, s, sym, rr))

print("\n=== 同一标的是否被反复派发开仓（#59 原命题）===")
buckets = defaultdict(list)
for r in con.execute("SELECT create_time t, symbol sym, strategy s, status, reject_reason rr, "
                     "quantity q, price p FROM orders WHERE create_time>=? AND side='buy' "
                     "ORDER BY sym, t", (BOOT,)):
    buckets[r["sym"]].append(r)
for sym, lst in sorted(buckets.items(), key=lambda kv: -len(kv[1]))[:8]:
    span = (lst[-1]["t"] - lst[0]["t"]) / 60.0
    print("%-18s %3d 笔 buy / %.1f min（约 %.1f 笔/10min） 状态:%s"
          % (sym, len(lst), span, len(lst) / max(span / 10, 0.1),
             dict(Counter(x["status"] for x in lst))))

print("\n=== 重复持仓闸门（duplicate/already 类）证据 ===")
dup = con.execute("SELECT COUNT(*) c FROM orders WHERE create_time>=? AND (lower(reject_reason) LIKE "
                  "'%dup%' OR lower(reject_reason) LIKE '%already%' OR reject_reason LIKE '%重复%' "
                  "OR reject_reason LIKE '%持仓%')", (BOOT,)).fetchone()["c"]
print("orders.db 中带重复/持仓字样的拒单：%d 笔" % dup)
con.close()
