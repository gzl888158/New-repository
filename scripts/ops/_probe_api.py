#!/usr/bin/env python3
"""Read-only OKX mainnet probe + local cross-check.

无副作用：只调用 GET 端点与只读 SQL。用于重启后的健康核对。
"""
import os
import sqlite3
import sys
import time as _time
from pathlib import Path

BASE = Path(r"E:/新建文件夹/okx_quant_trading")
os.chdir(str(BASE))
sys.path.insert(0, str(BASE))

env_path = BASE / ".env"
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip())


def _row(cur, sql, params=()):
    try:
        cur.execute(sql, params)
        return cur.fetchall()
    except Exception as exc:  # noqa: BLE001 - probe must never die on one query
        return [("QUERY-ERROR", str(exc))]


def main():
    from configs.settings import load_config
    from core.okx_client import OKXClient

    cfg = load_config()
    okx = cfg.get("okx", {}) if isinstance(cfg, dict) else {}
    print("=== OKX read-only probe ===")
    print(f"is_testnet={okx.get('is_testnet')} proxy={okx.get('proxy')}")

    client = OKXClient(cfg)

    try:
        tick = client.get_ticker("BTC-USDT-SWAP") or {}
        print(f"\n[1] ticker BTC-USDT-SWAP last={tick.get('last', '?')}")
    except Exception as exc:  # noqa: BLE001
        print(f"\n[1] ticker FAILED: {exc}")

    try:
        info = client.get_account_info() or {}
        details = info.get("details", [])
        usdt = next((d for d in details if d.get("ccy") == "USDT"), {})
        print("\n[2] account USDT cashBal=%s availBal=%s frozenBal=%s" % (
            usdt.get("cashBal", "?"), usdt.get("availBal", "?"), usdt.get("frozenBal", "?")))
        print("    totalEq=%s" % info.get("totalEq", "?"))
    except Exception as exc:  # noqa: BLE001
        print(f"\n[2] account FAILED: {exc}")

    try:
        positions = client.get_positions_checked() or []
        print(f"\n[3] exchange positions: {len(positions)}")
        for p in positions[:20]:
            print("    %-18s %-5s pos=%s upl=%s margin=%s" % (
                p.get("instId"), p.get("posSide", "net"), p.get("pos"),
                p.get("upl", "?"), p.get("mgnMode", "?")))
    except Exception as exc:  # noqa: BLE001
        print(f"\n[3] positions FAILED: {exc}")
        positions = []

    try:
        pending = client.get_orders(inst_type="SWAP") or []
        print(f"\n[4] exchange pending orders: {len(pending)}")
        for o in pending[:20]:
            print("    %-18s %s/%s sz=%s px=%s state=%s clOrdId=%s" % (
                o.get("instId"), o.get("side"), o.get("ordType"), o.get("sz"),
                o.get("px"), o.get("state"), o.get("clOrdId")))
    except Exception as exc:  # noqa: BLE001
        print(f"\n[4] pending orders FAILED: {exc}")
        pending = []

    try:
        algos = client.get_algo_orders(ord_type="conditional") or []
        print(f"\n[5] exchange conditional algo orders: {len(algos)}")
        for a in algos[:20]:
            print("    %-18s %s/%s sz=%s state=%s algoId=%s" % (
                a.get("instId"), a.get("side"), a.get("ordType"), a.get("sz"),
                a.get("state"), a.get("algoId")))
    except Exception as exc:  # noqa: BLE001
        print(f"\n[5] algo orders FAILED: {exc}")
        algos = []

    print("\n--- local state ---")
    trading_db = BASE / "data" / "trading.db"
    orders_db = BASE / "data" / "orders.db"

    if trading_db.exists():
        con = sqlite3.connect(f"file:{trading_db.as_posix()}?mode=ro", uri=True)
        cur = con.cursor()
        for tbl, cols in (
            ("active_orders", "exchange_order_id,updated_at"),
            ("pending_stop_losses", "position_key,updated_at"),
            ("profit_lock_state", "symbol,pos_side,updated_at"),
            ("stop_loss_state", "strategy_name,symbol,updated_at"),
        ):
            res = _row(cur, f"SELECT {cols} FROM {tbl}")
            print(f"[local] {tbl}: {len(res)} rows -> %s" % [tuple(str(x)[:28] for x in r) for r in res[:6]])
        print("[local] stop_loss_state is NOT exposure evidence (keeps rows for closed positions)")
        con.close()
    else:
        print("[local] trading.db missing")

    if orders_db.exists():
        con = sqlite3.connect(f"file:{orders_db.as_posix()}?mode=ro", uri=True)
        cur = con.cursor()
        rows = _row(cur, "SELECT status, COUNT(*) FROM orders GROUP BY status")
        print("[local] orders.db status counts: %s" % dict(rows))
        now = _time.time()
        residue = _row(cur,
                       "SELECT trace_id, symbol, strategy, status, create_time "
                       "FROM orders WHERE status IN ('init','pending','partially_filled') "
                       "ORDER BY create_time DESC")
        print("[local] non-terminal rows: %d" % len(residue))
        for r in residue[:15]:
            if len(r) == 5 and r[0] != "QUERY-ERROR":
                tid, sym, strat, st, ct = r
                try:
                    age = int(now - float(ct))
                except (TypeError, ValueError):
                    age = -1
                print("    %-26s %-18s %-10s %-8s age=%ss" % (tid, sym, strat, st, age))
            else:
                print("    " + repr(r))
        con.close()
    else:
        print("[local] orders.db missing")

    print("\n=== done ===")


if __name__ == "__main__":
    main()
