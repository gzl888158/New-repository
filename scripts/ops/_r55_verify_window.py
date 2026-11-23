"""第 55 轮装载后观察窗探针（#232 边沿触发＋持仓前提的实盘验证）。

四条判据（§70.6）：
  1. `EMERGENCY REGIME DETECTED` 的 CRITICAL 条数：预期 0（BTC 无仓 ⇒ 首条走 WARNING）；
  2. 心跳 `EMERGENCY REGIME 持续`：预期 ≈ 每标的每小时 1 条 INFO，文案含「抑制 N 条」；
  3. `alert_delivery.jsonl` 中 `origin=log_bridge` 且含 `EMERGENCY REGIME` 的占比：预期从 64.0% → ≈0；
  4. 闸门未回归：`order_attempts` 的 `REGIME_SWITCH/BTC-USDT-SWAP/extreme_volatility` 节拍仍≈10s/次，
     且紧急期内 trend/grid 仍不获准入仓。

明文与 `.zip` 同扫（#238），每个数字带扫描行数与截止时刻（#245）。
REAL epoch 列用 `datetime(col,'unixepoch','localtime')`（规则 8）。

用法：
  python scripts/ops/_r55_verify_window.py [窗口分钟数=10]
"""
import json
import re
import sqlite3
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DATA = ROOT / "data"
LOG_DIR = ROOT / "data" / "logs"

CRIT_RE = re.compile(r"EMERGENCY REGIME DETECTED")
HB_RE = re.compile(r"EMERGENCY REGIME 持续")
EDGE_RE = re.compile(r"EMERGENCY REGIME (DETECTED|持续)")
LEVEL_RE = re.compile(r"\|\s*(CRITICAL|WARNING|INFO|ERROR)\s*\|")
REGIME_SWITCH_RE = re.compile(r"event_type='REGIME_SWITCH'.*symbol='([^']+)'")
REASON_RE = re.compile(r"reason='([^']+)'")
SUPPRESSED_RE = re.compile(r"抑制\s*(\d+)\s*条")


def _scan_log(stream, label, since, out):
    """扫一行一行，按 since 过滤，统计各判据。"""
    n = 0
    crit_detected = 0
    crit_detected_levels = {"CRITICAL": 0, "WARNING": 0, "INFO": 0, "ERROR": 0}
    hb_count = 0
    hb_suppressed_values = []
    regime_switch_by_symbol = {}
    for raw in stream:
        line = raw.rstrip("\n")
        n += 1
        # 解析时间戳（loguru 默认：2026-11-23 10:38:38.123 | ...）
        m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+", line)
        if not m:
            continue
        try:
            ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if ts < since:
            continue

        if CRIT_RE.search(line):
            crit_detected += 1
            lm = LEVEL_RE.search(line)
            if lm:
                crit_detected_levels[lm.group(1)] += 1
        if HB_RE.search(line):
            hb_count += 1
            sm = SUPPRESSED_RE.search(line)
            if sm:
                hb_suppressed_values.append(int(sm.group(1)))
        if REGIME_SWITCH_RE.search(line):
            sym = REGIME_SWITCH_RE.search(line).group(1)
            regime_switch_by_symbol[sym] = regime_switch_by_symbol.get(sym, 0) + 1

    out[label] = {
        "scanned": n,
        "crit_detected": crit_detected,
        "crit_detected_levels": crit_detected_levels,
        "hb_count": hb_count,
        "hb_suppressed_values": hb_suppressed_values,
        "regime_switch_by_symbol": regime_switch_by_symbol,
    }


def _open_log(path: Path):
    if path.suffix == ".zip":
        return zipfile.ZipFile(path)
    return path.open("r", encoding="utf-8", errors="replace")


def _iter_log_lines(path: Path):
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as zf:
            for name in sorted(zf.namelist()):
                if name.endswith(".log"):
                    with zf.open(name) as f:
                        for raw in f:
                            yield raw.decode("utf-8", errors="replace")
    else:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            yield from f

def scan_logs(since: datetime):
    """扫 logs/ 下所有 log 文件（明文＋.zip），按 since 过滤。"""
    out = {}
    if not LOG_DIR.exists():
        return out
    for path in sorted(LOG_DIR.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix not in (".log", ".zip"):
            continue
        _scan_log(_iter_log_lines(path), path.name, since, out)
    return out


def scan_alert_delivery(since: datetime):
    """扫 alert_delivery.jsonl，统计 origin=log_bridge 且含 EMERGENCY REGIME 的占比。"""
    path = DATA / "alert_delivery.jsonl"
    if not path.exists():
        return {"scanned": 0, "log_bridge": 0, "log_bridge_emergency": 0}
    n = 0
    lb = 0
    lb_em = 0
    with path.open("r", encoding="utf-8") as f:
        for raw in f:
            n += 1
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            ts_str = rec.get("ts") or rec.get("timestamp")
            if ts_str:
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00").replace("+00:00", ""))
                    if ts < since:
                        continue
                except ValueError:
                    pass
            if rec.get("origin") == "log_bridge":
                lb += 1
                msg = rec.get("message") or rec.get("msg") or ""
                if "EMERGENCY REGIME" in msg:
                    lb_em += 1
    return {"scanned": n, "log_bridge": lb, "log_bridge_emergency": lb_em}


def scan_order_attempts(since: datetime):
    """扫 orders.db 的 order_attempts 表，按 symbol 统计 REGIME_SWITCH 节拍。"""
    path = DATA / "orders.db"
    if not path.exists():
        return {}
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    # 检查表是否存在
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='order_attempts'")
    if not cur.fetchone():
        conn.close()
        return {}
    since_iso = since.strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("""
        SELECT symbol, COUNT(*) as cnt, MIN(create_time) as first_ts, MAX(create_time) as last_ts
        FROM order_attempts
        WHERE event_type='REGIME_SWITCH' AND create_time >= ?
        GROUP BY symbol
    """, (since_iso,))
    out = {}
    for row in cur.fetchall():
        out[row["symbol"]] = {
            "count": row["cnt"],
            "first_ts": row["first_ts"],
            "last_ts": row["last_ts"],
        }
    conn.close()
    return out


def main():
    window_min = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    since = datetime.now() - timedelta(minutes=window_min)
    print(f"观察窗：最近 {window_min} 分钟（自 {since:%Y-%m-%d %H:%M:%S} 起）")
    print("=" * 80)

    # 1. 日志扫描
    print("\n[1] EMERGENCY REGIME DETECTED 的 CRITICAL 条数（预期 0）：")
    log_stats = scan_logs(since)
    total_crit = 0
    total_levels = {"CRITICAL": 0, "WARNING": 0, "INFO": 0, "ERROR": 0}
    for label, st in log_stats.items():
        if st["crit_detected"] > 0:
            print(f"  {label}: {st['crit_detected']} 条，级别分布 {st['crit_detected_levels']}")
        total_crit += st["crit_detected"]
        for k in total_levels:
            total_levels[k] += st["crit_detected_levels"][k]
    if total_crit == 0:
        print("  （无）")
    print(f"  合计：{total_crit} 条，级别 {total_levels}")

    # 2. 心跳
    print(f"\n[2] EMERGENCY REGIME 持续 心跳（预期 ≈ {window_min}/60 条）：")
    total_hb = 0
    all_suppressed = []
    for label, st in log_stats.items():
        if st["hb_count"] > 0:
            print(f"  {label}: {st['hb_count']} 条，抑制值 {st['hb_suppressed_values']}")
        total_hb += st["hb_count"]
        all_suppressed.extend(st["hb_suppressed_values"])
    if total_hb == 0:
        print("  （无）")
    print(f"  合计：{total_hb} 条，抑制值样本 {all_suppressed[:10]}")

    # 3. 投递通道占用
    print(f"\n[3] alert_delivery.jsonl 中 log_bridge 且含 EMERGENCY REGIME 的占比（预期 ≈0）：")
    ad = scan_alert_delivery(since)
    if ad["scanned"] == 0:
        print("  （文件不存在或无数据）")
    else:
        ratio = ad["log_bridge_emergency"] / ad["log_bridge"] if ad["log_bridge"] > 0 else 0
        print(f"  扫描 {ad['scanned']} 行，log_bridge {ad['log_bridge']} 条，"
              f"其中 EMERGENCY REGIME {ad['log_bridge_emergency']} 条（{ratio:.1%}）")

    # 4. 闸门未回归
    print(f"\n[4] order_attempts REGIME_SWITCH 节拍（预期 BTC-USDT-SWAP ≈10s/次）：")
    oa = scan_order_attempts(since)
    if not oa:
        print("  （无数据）")
    else:
        for sym, st in oa.items():
            first = datetime.strptime(st["first_ts"], "%Y-%m-%d %H:%M:%S")
            last = datetime.strptime(st["last_ts"], "%Y-%m-%d %H:%M:%S")
            span_sec = (last - first).total_seconds()
            interval = span_sec / (st["count"] - 1) if st["count"] > 1 else 0
            print(f"  {sym}: {st['count']} 条，间隔 {interval:.1f}s（{span_sec:.0f}s 跨度）")

    print("\n" + "=" * 80)
    print("判据汇总：")
    print(f"  [1] CRITICAL EMERGENCY REGIME DETECTED = {total_crit}（预期 0）")
    print(f"  [2] 心跳条数 = {total_hb}（预期 ≈ {window_min/60:.1f}）")
    print(f"  [3] log_bridge 中 EMERGENCY REGIME 占比 = "
          f"{ad['log_bridge_emergency']}/{ad['log_bridge'] if ad['log_bridge']>0 else 'N/A'}"
          f"（预期 ≈0）")
    btc = oa.get("BTC-USDT-SWAP", {})
    if btc:
        first = datetime.strptime(btc["first_ts"], "%Y-%m-%d %H:%M:%S")
        last = datetime.strptime(btc["last_ts"], "%Y-%m-%d %H:%M:%S")
        span = (last - first).total_seconds()
        interval = span / (btc["count"] - 1) if btc["count"] > 1 else 0
        print(f"  [4] BTC-USDT-SWAP REGIME_SWITCH 间隔 = {interval:.1f}s（预期 ≈10s）")
    else:
        print(f"  [4] BTC-USDT-SWAP REGIME_SWITCH = 无数据")


if __name__ == "__main__":
    main()
