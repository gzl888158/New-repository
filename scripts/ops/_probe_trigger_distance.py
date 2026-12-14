#!/usr/bin/env python3
"""r177 Phase 1：条件单触发价「当前价距」实时探针（只读，无副作用）。

输出每个持仓币的条件单触发距离（TP/SL、累计全平点、容量释放事件），
支持 --interval 轮询模式：越过阈值打印 ALERT，周期打印 STATUS，
并把快照追加到 data/trigger_distance_snapshots.jsonl（本地运行态，不入库）。

用法：
  python scripts/ops/_probe_trigger_distance.py                 # 单次快照
  python scripts/ops/_probe_trigger_distance.py --interval 15 --duration 1800 \
      --status-every 300 --alert-pcts 0.3,0.15,0.05             # 轮询 30 分钟
"""
import argparse
import json
import os
import sys
import time as _time
from datetime import datetime
from pathlib import Path

BASE = Path(r"E:/新建文件夹/okx_quant_trading")
os.chdir(str(BASE))
sys.path.insert(0, str(BASE))

for _line in (BASE / ".env").read_text(encoding="utf-8").splitlines():
    _line = _line.strip()
    if _line and not _line.startswith("#") and "=" in _line:
        _k, _v = _line.split("=", 1)
        os.environ.setdefault(_k.strip(), _v.strip())

SYMBOLS = ("SUI-USDT-SWAP", "XRP-USDT-SWAP")
SNAP_PATH = BASE / "data" / "trigger_distance_snapshots.jsonl"


def _f(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def snapshot(client):
    """采集一次：返回 {symbol: {...}} 与可打印行列表。"""
    out, lines = {}, []
    try:
        positions = client.get_positions_checked() or []
    except Exception as exc:  # noqa: BLE001
        return out, [f"ERROR positions: {exc}"]
    try:
        algos = client.get_algo_orders(ord_type="conditional") or []
    except Exception as exc:  # noqa: BLE001
        return out, [f"ERROR algos: {exc}"]

    for sym in SYMBOLS:
        pos = next((p for p in positions if p.get("instId") == sym), None)
        try:
            last = _f((client.get_ticker(sym) or {}).get("last"))
        except Exception:  # noqa: BLE001
            last = 0.0
        pos_sz = abs(_f((pos or {}).get("pos")))
        avg = _f((pos or {}).get("avgPx"))
        liq = _f((pos or {}).get("liqPx"))
        rows = [a for a in algos if a.get("instId") == sym]
        tps, sls = [], []
        for a in rows:
            if a.get("tpTriggerPx"):
                tps.append({"sz": _f(a.get("sz")), "px": _f(a.get("tpTriggerPx")),
                            "id": a.get("algoId")})
            if a.get("slTriggerPx"):
                sls.append({"sz": _f(a.get("sz")), "px": _f(a.get("slTriggerPx")),
                            "id": a.get("algoId")})
        if last <= 0:
            lines.append(f"{sym} ticker unavailable")
            continue
        tps.sort(key=lambda r: abs(r["px"] - last))
        sls.sort(key=lambda r: abs(r["px"] - last))
        for r in tps + sls:
            r["dist"] = (r["px"] - last) / last * 100.0

        cum = 0.0
        tp_complete_px = None
        for r in tps:
            cum += r["sz"]
            r["cum"] = cum
            if tp_complete_px is None and pos_sz > 0 and cum >= pos_sz - 1e-12:
                tp_complete_px = r["px"]
        sl_full = next((r for r in sls if r["sz"] >= pos_sz - 1e-12), None)
        sl_cov = sum(r["sz"] for r in sls)

        events = {}
        if sl_full:
            events["sl_full"] = {"px": sl_full["px"], "dist": sl_full["dist"]}
        if tp_complete_px is not None:
            tp_complete = next(r for r in tps if r["px"] == tp_complete_px)
            events["tp_complete"] = {"px": tp_complete_px, "dist": tp_complete["dist"]}
        nearest = min(events.items(), key=lambda kv: abs(kv[1]["dist"])) if events else None

        out[sym] = {
            "last": last, "pos": pos_sz, "avgPx": avg, "liqPx": liq,
            "tp": tps, "sl": sls, "sl_coverage": sl_cov,
            "sl_uncovered": max(0.0, pos_sz - sl_cov),
            "events": events,
            "nearest_event": {"name": nearest[0], **nearest[1]} if nearest else None,
        }
        lines.append(
            f"{sym} pos=-{pos_sz:g} avgPx={avg:g} last={last:g} liq={liq:g}")
        tp_desc = " | ".join(
            f"TP sz={r['sz']:g}@{r['px']:g} {r['dist']:+.2f}% cum={r['cum']:g}"
            for r in tps) or "TP none"
        sl_desc = " | ".join(
            f"SL sz={r['sz']:g}@{r['px']:g} {r['dist']:+.2f}%"
            + (" FULL" if r['sz'] >= pos_sz - 1e-12 else "")
            for r in sls) or "SL none"
        lines.append(f"  {tp_desc}")
        lines.append(f"  {sl_desc}  sl_cov={sl_cov:g}/{pos_sz:g} uncovered={max(0.0, pos_sz - sl_cov):g}")
        if nearest:
            lines.append(
                f"  nearest_full_close={nearest[0]}({nearest[1]['dist']:+.2f}%) "
                f"px={nearest[1]['px']:g}")
        else:
            lines.append("  nearest_full_close=None (capacity won't free via conditionals)")
    return out, lines


def alert_keys(snap):
    """可告警键：每个触发单的 (sym, kind, px)。"""
    keys = {}
    for sym, s in snap.items():
        for kind in ("tp", "sl"):
            for r in s.get(kind, []):
                keys[(sym, kind, r["px"])] = r["dist"]
    return keys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=0.0, help="轮询秒数；0=单次")
    ap.add_argument("--duration", type=float, default=0.0, help="总时长秒；0=不限")
    ap.add_argument("--status-every", type=float, default=300.0)
    ap.add_argument("--alert-pcts", default="0.3,0.15,0.05",
                    help="距离阈值（%），越过即 ALERT")
    args = ap.parse_args()
    levels = sorted({float(x) for x in args.alert_pcts.split(",") if x.strip()})

    from configs.settings import load_config
    from core.okx_client import OKXClient

    client = OKXClient(load_config())

    if args.interval <= 0:
        snap, lines = snapshot(client)
        for ln in lines:
            print(ln)
        return 0

    t0 = _time.time()
    last_status = 0.0
    alerted = {}  # (sym,kind,px) -> min level already alerted
    print(f"WATCH start interval={args.interval:g}s duration={args.duration:g}s "
          f"levels={levels}", flush=True)
    try:
        while True:
            now = _time.time()
            if args.duration > 0 and now - t0 >= args.duration:
                print("WATCH end (duration reached)", flush=True)
                break
            snap, lines = snapshot(client)
            ts = datetime.now().isoformat(timespec="seconds")
            try:
                SNAP_PATH.parent.mkdir(parents=True, exist_ok=True)
                with open(SNAP_PATH, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": ts, "snap": snap}, ensure_ascii=False) + "\n")
            except Exception:  # noqa: BLE001
                pass
            for (sym, kind, px), dist in alert_keys(snap).items():
                ad = abs(dist)
                for lv in levels:  # levels 升序：越小的先命中
                    done = alerted.get((sym, kind, px))
                    if ad <= lv and (done is None or lv < done):
                        alerted[(sym, kind, px)] = lv
                        print(f"ALERT {ts} {sym} {kind.upper()} px={px:g} "
                              f"dist={dist:+.3f}% <= {lv:g}%", flush=True)
                        break
            if now - t0 >= last_status:
                for ln in lines:
                    print(f"STATUS {ts} {ln}", flush=True)
                last_status = now - t0 + args.status_every
            _time.sleep(max(1.0, args.interval))
    except KeyboardInterrupt:
        print("WATCH end (interrupted)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
