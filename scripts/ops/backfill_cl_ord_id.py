"""#82 历史委托 cl_ord_id 回填工具：把交易所侧的客户端订单号补回本地 orders 表。

背景：修复前 clOrdId 在 INIT 落盘之后才生成且从不回填，orders.db 里已受理订单
（filled/cancelled）的 cl_ord_id 全空，无法与交易所回执对齐做归因。

安全口径：
- 默认 dry-run，只读 REST + 只读 DB，不写一行；写入必须显式 `--apply`。
- `--apply` 前先用 SQLite backup API 整库备份（WAL 下 copy 文件会丢帧，见 #74）。
- 只补 `cl_ord_id` 为空、且交易所 ordId 能对上、且交易所确实带 clOrdId 的行；
  绝不改状态、数量、时间等任何其他字段，也不碰已有值的行。

用法：
    python scripts/ops/backfill_cl_ord_id.py                    # 预演（近 30 天）
    python scripts/ops/backfill_cl_ord_id.py --days 60 --json    # 预演 + 机器可读
    python scripts/ops/backfill_cl_ord_id.py --apply            # 真正写入（须先看过预演）

退出码：0 正常 / 2 交易所或代理不可达。
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:
    pass

DB_PATH = ROOT / "data" / "orders.db"
BACKUP_DIR = ROOT / "data" / "backups"
# 只有「交易所一定受理过」的终态才需要 clOrdId；rejected 多数从未出网，补了反而误导。
BACKFILL_STATUSES = ("filled", "cancelled", "partial_filled")
PAGE_LIMIT = 100
SLICE_MS = 86_400_000


def _resolve_env(value):
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return os.getenv(value[2:-1], "")
    return value


def _load_settings():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    okx = cfg.get("okx", {})
    return {
        "base_url": okx.get("base_url", "https://www.okx.com"),
        "proxy": _resolve_env(okx.get("proxy", "")) or "",
        "is_testnet": bool(okx.get("is_testnet", False)),
        "api_key": _resolve_env(okx.get("api_key", "")) or os.getenv("OKX_API_KEY", ""),
        "secret": os.getenv("OKX_SECRET_KEY", ""),
        "passphrase": os.getenv("OKX_PASSPHRASE", ""),
    }


class Okx:
    """最小签名只读客户端（与 exchange_drift_check 同口径，不依赖生产代码）。"""

    def __init__(self, st):
        self.st = st
        self.proxies = ({"http": st["proxy"], "https": st["proxy"]} if st["proxy"] else None)

    def _headers(self, path):
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        sign = base64.b64encode(
            hmac.new(self.st["secret"].encode(), f"{ts}GET{path}".encode(),
                     hashlib.sha256).digest()).decode()
        h = {"OK-ACCESS-KEY": self.st["api_key"], "OK-ACCESS-SIGN": sign,
             "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": self.st["passphrase"],
             "Content-Type": "application/json"}
        if self.st["is_testnet"]:
            h["x-simulated-trading"] = "1"
        return h

    def get(self, path, timeout=20.0):
        resp = requests.get(self.st["base_url"] + path, headers=self._headers(path),
                            proxies=self.proxies, timeout=timeout)
        data = resp.json()
        if data.get("code") not in ("0", 0, None):
            raise RuntimeError(f"OKX {path} -> code={data.get('code')} msg={data.get('msg')}")
        return data.get("data") or []


def fetch_missing(conn, since_ts):
    """待回填行：已受理（有交易所 ordId）但本地没有 clOrdId。"""
    placeholders = ", ".join(f"'{s}'" for s in BACKFILL_STATUSES)
    rows = conn.execute(
        f"SELECT trace_id, exchange_order_id, symbol, status, create_time FROM orders "
        f"WHERE (cl_ord_id IS NULL OR cl_ord_id = '') "
        f"AND exchange_order_id IS NOT NULL AND exchange_order_id <> '' "
        f"AND status IN ({placeholders}) AND create_time >= ? "
        f"ORDER BY create_time ASC",
        (since_ts,),
    ).fetchall()
    return [dict(r) for r in rows]


def inst_id_of(symbol):
    """orders 表里 symbol 就是 instId（BTC-USDT-SWAP / BTC-USDT）；现货走 SPOT。"""
    return "SPOT" if not str(symbol).upper().endswith(("-SWAP", "-FUTURES")) else "SWAP"


def _order_ms(od):
    """orders-history 回执没有 ts 字段，创建时间在 cTime（完成时间在 fillTime）。"""
    for key in ("cTime", "fillTime", "ts"):
        try:
            v = int(od.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if v:
            return v
    return 0


def pull_client_ids(api, symbol, begin_ms, end_ms, max_requests, sleep_sec,
                    slice_ms=SLICE_MS):
    """按 instId + 时间片拉历史委托，返回 {ordId: clOrdId}（只收交易所确实带号的）。

    OKX orders-history 对同一查询窗口最多只回 100 条、after 深翻实测恒为 0 条
    （ARB 30 天本地 528 单只回 100 条），所以必须把 begin/end 切细逐片取全。
    """
    out, requests = {}, 0
    lo = begin_ms
    while lo < end_ms and requests < max_requests:
        hi = min(lo + slice_ms, end_ms)
        cursor = None
        while requests < max_requests:
            params = (f"?instType={inst_id_of(symbol)}&instId={symbol}"
                      f"&begin={lo}&end={hi}&limit={PAGE_LIMIT}")
            if cursor:
                # 单片内仍可能超 100 条：after=ts 取更早记录
                params += f"&after={cursor}"
            page = api.get("/api/v5/trade/orders-history" + params)
            requests += 1
            for od in page:
                oid, clid = str(od.get("ordId") or ""), str(od.get("clOrdId") or "")
                if oid and clid:
                    out[oid] = clid
            if len(page) < PAGE_LIMIT:
                break
            oldest = min((_order_ms(od) for od in page), default=0)
            if not oldest or oldest <= lo:
                break
            cursor = oldest
            time.sleep(sleep_sec)
        lo = hi
        time.sleep(sleep_sec)
    return out, requests


def build_plan(rows, api, days_span, max_requests, sleep_sec, slice_ms=SLICE_MS):
    """把本地行与交易所回执对齐；返回 (可回填明细, 统计)。"""
    by_symbol = {}
    for r in rows:
        by_symbol.setdefault(r["symbol"], []).append(r)
    matches, stats = [], {"symbols": len(by_symbol), "candidates": len(rows),
                          "exchange_orders": 0, "requests": 0, "unmatched": 0}
    for symbol, group in sorted(by_symbol.items()):
        begin_ms = int(min(g["create_time"] for g in group) * 1000) - days_span * 86400_000
        # 用本组自己的最晚创建时间收尾，别把空白天数也拿去问交易所
        end_ms = int(max(g["create_time"] for g in group) * 1000) + 86400_000
        client_ids, requests = pull_client_ids(api, symbol, begin_ms, end_ms,
                                               max_requests, sleep_sec, slice_ms)
        stats["requests"] += requests
        stats["exchange_orders"] += len(client_ids)
        for g in group:
            clid = client_ids.get(str(g["exchange_order_id"]))
            if clid:
                matches.append({**g, "cl_ord_id": clid})
            else:
                stats["unmatched"] += 1
    stats["matchable"] = len(matches)
    return matches, stats


def backup_db(db_path):
    """SQLite backup API 整库快照（WAL 帧一并落盘）。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dst = BACKUP_DIR / f"orders_pre_clordid_{datetime.now():%Y%m%d_%H%M%S}.db"
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    con = sqlite3.connect(str(dst), timeout=30)
    try:
        src.backup(con)
    finally:
        con.close()
        src.close()
    return dst


def apply_matches(db_path, matches):
    """逐行补 cl_ord_id；WHERE 里再挡一次已有值，避免任何覆盖。"""
    con = sqlite3.connect(str(db_path), timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    changed = 0
    try:
        for m in matches:
            cur = con.execute(
                "UPDATE orders SET cl_ord_id = :cid "
                "WHERE trace_id = :tid AND (cl_ord_id IS NULL OR cl_ord_id = '')",
                {"cid": m["cl_ord_id"], "tid": m["trace_id"]},
            )
            changed += cur.rowcount
        con.commit()
    finally:
        con.close()
    return changed


def main(argv=None):
    p = argparse.ArgumentParser(description="orders.cl_ord_id 历史回填（默认 dry-run）")
    p.add_argument("--days", type=int, default=30, help="只处理最近 N 天创建的订单")
    p.add_argument("--lookback-days", type=int, default=3, help="交易所查询比创建时间多回溯的天数")
    p.add_argument("--max-requests", type=int, default=60, help="每个标的最多请求数（含片内翻页）")
    p.add_argument("--sleep", type=float, default=0.2, help="单次 REST 间隔（给实盘让路）")
    p.add_argument("--apply", action="store_true", help="真正写入（先跑 dry-run 看条数）")
    p.add_argument("--json", action="store_true", dest="as_json")
    p.add_argument("--db", default=str(DB_PATH))
    args = p.parse_args(argv)

    since_ts = time.time() - args.days * 86400
    ro = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=30)
    ro.row_factory = sqlite3.Row
    try:
        rows = fetch_missing(ro, since_ts)
    finally:
        ro.close()

    try:
        matches, stats = build_plan(rows, Okx(_load_settings()), args.lookback_days,
                                    args.max_requests, args.sleep)
    except Exception as exc:
        print(f"[backfill] 交易所查询失败: {type(exc).__name__}: {exc}")
        return 2

    result = {"days": args.days, "applied": bool(args.apply), "stats": stats,
              "sample": matches[:5]}
    if args.apply:
        result["backup"] = str(backup_db(args.db))
        result["rows_changed"] = apply_matches(args.db, matches)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"[backfill] 窗口={args.days}天 候选={stats['candidates']} "
              f"标的数={stats['symbols']} 交易所回执={stats['exchange_orders']} "
              f"请求数={stats['requests']} 可回填={stats['matchable']} 对不上={stats['unmatched']}")
        for m in matches[:5]:
            print(f"  样本 {m['status']:9s} {m['symbol']:16s} ordId={m['exchange_order_id']} "
                  f"-> clOrdId={m['cl_ord_id']}")
        if args.apply:
            print(f"  备份={result['backup']} 实际写入={result['rows_changed']} 行")
        else:
            print("  dry-run：未写入。确认条数后加 --apply。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
