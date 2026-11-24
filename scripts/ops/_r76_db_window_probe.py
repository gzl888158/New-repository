# -*- coding: utf-8 -*-
"""第76轮 只读探针：重启后（boot 2026-11-24 17:57:03.876）订单/成交数据库窗口计数。

存在理由：本探针的第一版把 `created_at >= '2026-11-24 17:57:03'` 直接下推到 SQL，
在三种真实列格式上有两种是错的：
  - epoch REAL 列（orders.create_time / order_intents.created_at）：SQLite 里数值恒
    小于文本，谓词**永远为假** ⇒ since_boot 恒 0，与"真的没有新单"同形（#309 空洞谓词）；
  - ISO 文本列（order_attempts.created_at 形如 2026-11-24T18:15:22）：'T'(0x54) > ' '
    (0x20)，所以今天全天的行都被算进"boot 之后"（首版报 10524）。
因此这里把每列的**格式先量出来**，再按格式选谓词，并把 total 与可判行数一起打印。
零写入、零动单；DB 以 mode=ro 打开。
"""
import os
import sqlite3
import sys
import datetime

BOOT_TEXT = "2026-11-24 17:57:03"
BOOT_DT = datetime.datetime.strptime(BOOT_TEXT, "%Y-%m-%d %H:%M:%S")
BOOT_EPOCH = BOOT_DT.timestamp()
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SPECS = (
    ("data/orders.db", "orders", "create_time"),
    ("data/orders.db", "orders", "update_time"),
    ("data/trading.db", "order_intents", "created_at"),
    ("data/trading.db", "order_attempts", "created_at"),
    ("data/trading.db", "trade_records", "create_time"),
    ("data/trading.db", "trade_records", "close_time"),
    ("data/trading.db", "active_orders", "created_at"),
)


def conn(db):
    path = os.path.abspath(os.path.join(ROOT, db)).replace("\\", "/")
    if not os.path.exists(os.path.join(ROOT, db)):
        return None
    return sqlite3.connect("file:///%s?mode=ro" % path, uri=True)


def classify(sample):
    """返回 'epoch' / 'iso_text' / 'unknown'，并给出行数可判性说明。"""
    vals = [v for v in sample if v is not None]
    if not vals:
        return "no_data"
    if all(isinstance(v, (int, float)) for v in vals):
        return "epoch"
    if all(isinstance(v, str) for v in vals):
        return "iso_text" if any("T" in v for v in vals) else "text_space"
    return "mixed"


def main():
    print("PROBE _r76_db_window_probe  (READ-ONLY, mode=ro)")
    print("BOOT = %s  epoch=%.3f  NOW=%s" % (BOOT_TEXT, BOOT_EPOCH, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    print("[SELF] 待判列数=%d  解释：任一列若 format=no_data/unparseable 则该列判词作废，不得读成 0" % len(SPECS))
    handled = 0
    for db, table, col in SPECS:
        c = conn(db)
        if c is None:
            print("  %-18s %-14s.%-12s DB_ABSENT (判词作废)" % (db, table, col))
            continue
        try:
            cols = [r[1] for r in c.execute("PRAGMA table_info(%s)" % table).fetchall()]
            if not cols:
                print("  %-18s %-14s TABLE_ABSENT (判词作废)" % (db, table))
                continue
            if col not in cols:
                print("  %-18s %-14s.%-12s COL_ABSENT cols_time_like=%s" % (
                    db, table, col, [x for x in cols if "time" in x or "created" in x or x.endswith("_at")]))
                continue
            total = c.execute("select count(*) from %s" % table).fetchone()[0]
            sample = [r[0] for r in c.execute(
                "select %s from %s order by rowid desc limit 5" % (col, table)).fetchall()]
            fmt = classify(sample)
            if fmt == "epoch":
                n = c.execute("select count(*) from %s where %s >= ?" % (table, col), (BOOT_EPOCH,)).fetchone()[0]
                mx = c.execute("select max(%s) from %s" % (col, table)).fetchone()[0]
                mxh = datetime.datetime.fromtimestamp(mx).strftime("%Y-%m-%d %H:%M:%S") if mx else "None"
            elif fmt in ("iso_text", "text_space"):
                parsed = 0
                n = 0
                bad = 0
                for (v,) in c.execute("select %s from %s" % (col, table)).fetchall():
                    if v is None:
                        bad += 1
                        continue
                    try:
                        dt = datetime.datetime.fromisoformat(str(v).replace(" ", "T"))
                    except Exception:
                        bad += 1
                        continue
                    parsed += 1
                    if dt >= BOOT_DT:
                        n += 1
                mxh = "max_raw=%s" % c.execute("select max(%s) from %s" % (col, table)).fetchone()[0]
                if parsed == 0:
                    fmt = "unparseable(作废)"
            else:
                n = -1
                mxh = "n/a"
            print("  %-18s %-14s.%-12s fmt=%-10s total=%-7d since_boot=%-6d latest=%s"
                  % (db, table, col, fmt, total, n, mxh))
            if fmt in ("no_data", "mixed") or n < 0:
                print("     !! 该列不可判 ⇒ 不得折叠成「0 单」")
            else:
                handled += 1
        finally:
            c.close()
    print("[SELF] 可判列数=%d / 待判列数=%d" % (handled, len(SPECS)))
    # 交易所侧/本地挂单数对照（active_orders 表 + 内存快照文件）
    c = conn("data/trading.db")
    if c is not None:
        try:
            print("  active_orders 行数=%d（本地在管挂单，非窗口判据）" % c.execute("select count(*) from active_orders").fetchone()[0])
        finally:
            c.close()
    # 最近 5 笔订单库尾部行，给判词一个可见的实物锚
    o = conn("data/orders.db")
    if o is not None:
        try:
            rows = o.execute("select trace_id,symbol,side,status,strategy,create_time from orders order by rowid desc limit 5").fetchall()
            print("  orders 尾部5行（create_time 换算本地时间）:")
            for r in rows:
                ct = r[5]
                cts = datetime.datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M:%S") if isinstance(ct, (int, float)) else str(ct)
                print("    %s | %s %s | %s | %s | %s" % (str(r[0])[:16], r[1], r[2], r[3], r[4], cts))
        finally:
            o.close()
    census_order_attempts()
    return 0


def census_order_attempts():
    """order_attempts 的窗内 event_type 判词，附带「该类型在全表确实存在」的反空洞前提。"""
    import collections
    c = conn("data/trading.db")
    if c is None:
        print("  [order_attempts] DB_ABSENT ⇒ 判词作废")
        return
    try:
        win = collections.Counter()
        reasons = collections.Counter()
        scanned = 0
        for et, rs, ca in c.execute("select event_type,reason,created_at from order_attempts order by rowid desc limit 2000"):
            scanned += 1
            try:
                dt = datetime.datetime.fromisoformat(str(ca).replace(" ", "T"))
            except Exception:
                continue
            if dt < BOOT_DT:
                continue
            win[et] += 1
            reasons[(et, str(rs)[:60])] += 1
        print("[order_attempts] 窗内 event_type 分布 (扫描尾部 %d 行, 窗起点 %s):" % (scanned, BOOT_TEXT))
        for k, v in win.most_common():
            print("    %-18s %d" % (k, v))
        print("  reason 前 8 类:")
        for (et, rs), v in reasons.most_common(8):
            print("    %-16s %-62s %d" % (et, rs, v))
        # 反空洞前提：真实提交类事件在全表存在，所以窗内为 0 才是判词而不是谓词失效
        print("  [NON-HOLLOW] 全表 event_type 分母:")
        for et, n in c.execute("select event_type,count(*) from order_attempts group by event_type order by 2 desc"):
            print("    %-18s %d%s" % (et, n, "   <- 窗内=%d" % win.get(et, 0) if et in (
                "order_placed", "order_filled", "order_rejected", "order_cancelled") else ""))
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
