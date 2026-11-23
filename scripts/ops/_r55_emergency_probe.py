"""第55轮 #232 取证探针（只读）：EMERGENCY REGIME DETECTED 的发射率、去重缺口与持仓前提。

不写任何文件、不发动任何外部请求、不调交易所接口。
"""
import glob
import io
import json
import os
import re
import sqlite3
import statistics
import zipfile
from collections import Counter, defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOG_DIR = os.path.join(ROOT, "logs")
DAYS = ["2026-11-19", "2026-11-20", "2026-11-21", "2026-11-22", "2026-11-23"]
EM_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})\.\d+ \| (\w+)\s*\|.*EMERGENCY REGIME DETECTED symbol=(\S+) regime=(\S+)"
)
CRIT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+ \| CRITICAL")
ADVISORY_RE = re.compile(r"EMERGENCY CLOSE ADVISORY symbol=(\S+)")
CONFIRM_RE = re.compile(r"Regime confirmed for (\S+): (\S+) -> (\S+)")
SWITCH_RE = re.compile(r"P32: Strategy switch -> (\S+) for (\S+)")
HOLD_RE = re.compile(r"P32: auto hold, no regime evidence for (\S+)")
AUDIT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} (\d{2}):\d{2}")


def _open(day):
    """返回该日全部日志的「行迭代器工厂」列表（明文 + 轮转 zip），zip 内成员逐个展开。"""
    out = []
    plain = glob.glob(os.path.join(LOG_DIR, f"trading_{day}.log"))
    zips = sorted(set(glob.glob(os.path.join(LOG_DIR, f"trading_{day}.log.zip"))
                      + glob.glob(os.path.join(LOG_DIR, f"trading_{day}*.zip"))))
    seen = set()

    def _plain_factory(path):
        def _f():
            return open(path, encoding="utf-8", errors="replace")
        return _f

    def _zip_factory(path, member):
        def _f():
            zf = zipfile.ZipFile(path)
            return io.TextIOWrapper(zf.open(member), encoding="utf-8", errors="replace")
        return _f

    for p in plain:
        seen.add(os.path.basename(p))
        out.append((os.path.basename(p), _plain_factory(p)))
    for p in zips:
        label = os.path.basename(p)
        seen.add(label)
        try:
            with zipfile.ZipFile(p) as z:
                members = z.namelist()
        except Exception as e:
            out.append((f"{label}[ERR {e}]", lambda: iter(())))
            continue
        for name in members:
            out.append((f"{label}::{name}", _zip_factory(p, name)))
    return seen, out


def main():
    print(f"[第55轮 #232 探针] 读取时刻 {datetime.now().isoformat(timespec='seconds')}")
    per_day = {}
    for day in DAYS:
        files, streams = _open(day)
        scanned = 0
        em = []
        advisories = Counter()
        confirm_edges = Counter()
        switches = Counter()
        holds = Counter()
        crit_total = 0
        hour_bucket = Counter()
        per_file = Counter()
        for src, factory in streams:
            fh = factory()
            count = 0
            try:
                for line in fh:
                    count += 1
                    scanned += 1
                    if CRIT_RE.match(line):
                        crit_total += 1
                    m = EM_RE.match(line)
                    if m:
                        em.append((m.group(2), m.group(4), m.group(5)))
                        hour_bucket[m.group(2)[:2]] += 1
                        continue
                    a = ADVISORY_RE.search(line)
                    if a:
                        advisories[a.group(1)] += 1
                        continue
                    c = CONFIRM_RE.search(line)
                    if c and c.group(3) in ("extreme_volatility", "funding_crush", "liquidity_crisis"):
                        confirm_edges[c.group(1)] += 1
                        continue
                    s = SWITCH_RE.search(line)
                    if s:
                        switches[(s.group(2), s.group(1))] += 1
                        continue
                    h = HOLD_RE.search(line)
                    if h:
                        holds[h.group(1)] += 1
            finally:
                per_file[src] = count
                try:
                    fh.close()
                except Exception:
                    pass
        by_sym = Counter(x[1] for x in em)
        by_reg = Counter(x[2] for x in em)
        gaps = defaultdict(list)
        prev = {}
        for hhmmss, sym, _reg in em:
            h, mi, s = (int(x) for x in hhmmss.split(":"))
            ts = h * 3600 + mi * 60 + s
            if sym in prev:
                gaps[sym].append(ts - prev[sym])
            prev[sym] = ts
        all_gaps = [g for v in gaps.values() for g in v]
        per_day[day] = dict(
            scanned=scanned,
            files=sorted(files),
            per_file=dict(per_file),
            em=len(em),
            em_list=em,
            crit_total=crit_total,
            by_sym=by_sym,
            by_reg=by_reg,
            hour=hour_bucket,
            gaps=all_gaps,
            advisories=advisories,
            edges=confirm_edges,
            switches=switches,
            holds=holds,
        )

    print("\n== A. 发射率（明文+zip 全扫，附扫描行数） ==")
    for day in DAYS:
        d = per_day[day]
        share = (d["em"] / d["crit_total"] * 100.0) if d["crit_total"] else 0.0
        print(f"  {day}: 扫描行数={d['scanned']} 逐文件行数={d['per_file']}")
        print(f"    EMERGENCY REGIME 行数={d['em']} 当日 CRITICAL 总行={d['crit_total']} 占比={share:.1f}%")
        print(f"    按 symbol={dict(d['by_sym'])} 按 regime={dict(d['by_reg'])}")
        if d["gaps"]:
            g = sorted(d["gaps"])
            print(
                f"    同 symbol 相邻发射间隔(秒): n={len(g)} min={g[0]} p50={statistics.median(g):.0f} "
                f"max={g[-1]} <60s 占比={sum(1 for x in g if x < 60) / len(g):.1%} "
                f"<300s 占比={sum(1 for x in g if x < 300) / len(g):.1%}"
            )
        else:
            print("    同 symbol 相邻发射间隔: 无重复（0 条间隔样本）")
        print(f"    真·边缘事件(Regime confirmed -> 紧急)={dict(d['edges'])} 平仓建议 WARNING={dict(d['advisories'])}")
        top = d["hour"].most_common(6)
        print(f"    小时分布 Top={top}")
        if d["em"]:
            minute = Counter(x[0][:5] for x in d["em_list"])
            per_sym_min = Counter((x[0][:5], x[1]) for x in d["em_list"])
            print(
                f"    覆盖分钟数={len(minute)} 单分钟最多={minute.most_common(1)[0][1]} "
                f"同 (分钟,symbol) 最多={per_sym_min.most_common(1)[0][1]}"
            )
            print(f"    首条={d['em_list'][0]} 末条={d['em_list'][-1]}")

    print("\n== B. 发射节律：状态跳变（边沿）还是每诊断周期（电平） ==")
    for day in DAYS:
        d = per_day[day]
        total_calls = d["em"] + sum(d["switches"].values()) + sum(d["holds"].values())
        mode = Counter(k[1] for k, v in d["switches"].items() for _ in range(v))
        print(f"  {day}: 决策函数可见落点合计≈{total_calls}，其中紧急分支={d['em']}")
        print(f"    其它分支 Top={mode.most_common(6)}")
        print(f"    边沿日志『Regime confirmed -> 紧急』={dict(d['edges'])}"
              f"（紧急在 _apply_regime_hysteresis 早退，结构上不产该边沿日志）")
        print(f"    auto hold 无 regime 证据={dict(d['holds'])}")

    print("\n== D. 持仓前提：告警内容（『立即检查已有持仓』）是否成立 ==")
    snap = os.path.join(ROOT, "data", "position_state.json")
    if os.path.exists(snap):
        try:
            with open(snap, encoding="utf-8") as f:
                st = json.load(f)
            pos = st.get("positions") or {}
            risk = st.get("account_risk") or {}
            print(
                f"  position_state.json mtime={datetime.fromtimestamp(os.path.getmtime(snap)).isoformat(timespec='seconds')}"
                f" ts={st.get('timestamp')} positions 条数={len(pos)}"
                f" account_risk.position_count={risk.get('position_count')}"
                f" used_margin={risk.get('used_margin')} unrealized_pnl={risk.get('unrealized_pnl')}"
            )
            print(f"  positions 明细(前8)={dict(list(pos.items())[:8])}")
        except Exception as e:
            print(f"  position_state.json 读取失败: {e}")
    db = os.path.join(ROOT, "data", "trading.db")
    odb = os.path.join(ROOT, "data", "orders.db")
    emitting = sorted({s for d in per_day.values() for s in d["by_sym"]})
    print(f"  发射 symbol 全集={emitting}")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    for sym in emitting:
        try:
            r = conn.execute(
                "SELECT COUNT(*) AS n, MAX(timestamp) AS last_row, "
                "SUM(CASE WHEN quantity != 0 THEN 1 ELSE 0 END) AS nonzero "
                "FROM position_history WHERE symbol = ? AND timestamp >= '2026-11-19'",
                (sym,),
            ).fetchone()
            print(f"  position_history {sym} 11-19起行数={r['n']} 非零持仓行数={r['nonzero']} 最后快照={r['last_row']}")
        except Exception as e:
            print(f"  position_history {sym} 读取失败: {e}")
    for sym in emitting:
        try:
            r = conn.execute(
                "SELECT COUNT(*) AS n, MAX(substr(close_time,1,19)) AS last_close "
                "FROM trade_records WHERE symbol = ?",
                (sym,),
            ).fetchone()
            r2 = conn.execute(
                "SELECT COUNT(*) AS n FROM trade_records WHERE symbol = ? "
                "AND substr(replace(close_time,'T',' '),1,10) IN ('2026-11-22','2026-11-23')",
                (sym,),
            ).fetchone()
            print(f"  trade_records {sym} 全史成交={r['n']} 最后平仓={r['last_close']} 近两日成交={r2['n']}")
        except Exception as e:
            print(f"  trade_records {sym} 读取失败: {e}")
    conn.close()
    if os.path.exists(odb):
        conn = sqlite3.connect(odb)
        conn.row_factory = sqlite3.Row
        for day in DAYS:
            try:
                r = conn.execute(
                    "SELECT COUNT(*) AS n FROM orders "
                    "WHERE substr(datetime(create_time,'unixepoch','localtime'),1,10) = ?",
                    (day,),
                ).fetchone()
                print(f"  orders.db {day} 订单数={r['n']}（REAL epoch，已加 unixepoch）")
            except Exception as e:
                print(f"  orders.db {day} 读取失败: {e}")
        for sym in emitting:
            try:
                r = conn.execute(
                    "SELECT COUNT(*) AS n, MAX(substr(datetime(create_time,'unixepoch','localtime'),1,19)) AS last "
                    "FROM orders WHERE symbol = ?",
                    (sym,),
                ).fetchone()
                print(f"  orders.db {sym} 全史挂单={r['n']} 最后一单={r['last']}")
            except Exception as e:
                print(f"  orders.db {sym} 读取失败: {e}")
        try:
            r = conn.execute(
                "SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY n DESC LIMIT 8"
            ).fetchall()
            print(f"  orders.db 状态分布={[(x['status'], x['n']) for x in r]}")
        except Exception as e:
            print(f"  orders.db 状态分布读取失败: {e}")
        conn.close()

    print("\n== E. 告警投递通道占用（第53轮 loguru CRITICAL 桥接回执） ==")
    p = os.path.join(ROOT, "data", "alert_delivery.jsonl")
    if os.path.exists(p):
        n = 0
        bridge = 0
        em_recv = 0
        day_c = Counter()
        sev_c = Counter()
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                n += 1
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("origin") == "log_bridge":
                    bridge += 1
                    sev_c[str(r.get("severity"))] += 1
                    if "EMERGENCY REGIME DETECTED" in str(r.get("message", "")):
                        em_recv += 1
                        day_c[str(r.get("ts", ""))[:10]] += 1
        print(f"  扫描行数={n} log_bridge 回执={bridge} 其中 EMERGENCY REGIME={em_recv}")
        print(f"  按日={dict(day_c)} 按级别={dict(sev_c)}")
        log_em = sum(per_day[day]["em"] for day in ("2026-11-22", "2026-11-23"))
        if em_recv:
            print(f"  同期日志明文发射={log_em} 行 ⇒ 桥接内容去重把 {log_em} 折成 {em_recv}（×{log_em / em_recv:.1f}），"
                  f"但该行仍占桥接回执的 {em_recv / bridge:.1%}")

    print("\n== F. 去重后应保留的真信号量（(symbol,regime) 首次 + 连续紧急段） ==")
    for day in DAYS:
        d = per_day[day]
        if not d["em"]:
            continue
        first_ts = {}
        uniq = 0
        for hhmmss, sym, reg in d["em_list"]:
            key = (sym, reg)
            if key not in first_ts:
                first_ts[key] = hhmmss
                uniq += 1
        run_gap_sec = 900
        runs = 0
        last = {}
        for hhmmss, sym, reg in d["em_list"]:
            h, mi, s = (int(x) for x in hhmmss.split(":"))
            ts = h * 3600 + mi * 60 + s
            k = (sym, reg)
            if k not in last or ts - last[k] > run_gap_sec:
                runs += 1
            last[k] = ts
        print(f"  {day}: 实发={d['em']} 按 (symbol,regime) 首次={uniq} 连续紧急段(间隔>900s 断段)={runs}")

    print("\n== G. 独立节律源：order_attempts REGIME_SWITCH（决策器落库，与日志发射互不相关） ==")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    for day in DAYS:
        rows = list(conn.execute(
            "SELECT symbol, reason_code, COUNT(*) AS n, MIN(substr(ts,12,8)) AS first_t, "
            "MAX(substr(ts,12,8)) AS last_t FROM order_attempts "
            "WHERE event_type = 'REGIME_SWITCH' AND substr(ts,1,10) = ? "
            "GROUP BY symbol, reason_code ORDER BY n DESC LIMIT 5",
            (day,),
        ))
        tot = conn.execute(
            "SELECT COUNT(*) AS n FROM order_attempts WHERE event_type='REGIME_SWITCH' AND substr(ts,1,10)=?",
            (day,),
        ).fetchone()["n"]
        em_day = per_day[day]["em"]
        print(f"  {day}: REGIME_SWITCH 总行数={tot} 日志紧急发射={em_day}")
        for r in rows:
            print(f"    {r['symbol']} {r['reason_code']} x{r['n']} 窗 {r['first_t']}→{r['last_t']}")
        if rows and rows[0]["n"]:
            print(f"    Top 组的平均节拍≈{86400 / rows[0]['n']:.1f}s/次（若满日）；紧急发射/决策周期={em_day / tot:.3f}")
    conn.close()

    print("\n[读取完毕] 只读探针：未写入任何文件、未发起任何外部请求、未调用交易所接口")


if __name__ == "__main__":
    main()
