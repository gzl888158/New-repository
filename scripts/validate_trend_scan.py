# -*- coding: utf-8 -*-
"""r129 B1/1a: 全局趋势扫描 30 天回放验证（只读公开行情，不下单）。

用途：验证趋势扫描口径（TrendState/score/rank）在近 N 天的方向命中率，
产出 JSON 报告到 docs/ops/（供台账引用）。

验收口径（r132 拍板选项 A / 2026-12-08：rank/decile 正式验收）：
- 方向命中 ≥ 55% 原为验收项；30 天回放实测 52.76%（strong 50.26%），判定为
  口径错配（扫描器用途是"排序选币"，不是逐样本方向预言），经拍板降为**信息项**，
  仅展示、不决定退出码（变更依据见 docs/ops/_core_trading_longterm_direction.md §6.1）；
- 正式验收 = Top decile 的 24h 前瞻收益均值 − Bottom decile > 0（排序区分度）
  且 平均每币每日方向翻转 ≤ 6 次（换手稳定性）；
- 退出码：0 = 正式验收通过，2 = 不通过（hit_rate 不再是门槛）。

数据：OKX /market/history-candles（1H/4H，after 分页，只读）。
局限：历史时点无历史盘口/成交额，rank 的流动性/点差用当前值近似（报告标注）。

用法：
  python -X utf8 scripts/validate_trend_scan.py --days 30 --top 24
  python -X utf8 scripts/validate_trend_scan.py --days 3 --top 5   # 冒烟
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from configs.settings import load_config  # noqa: E402
from core.okx_client import OKXClient  # noqa: E402
from services.market_trend_scanner import (  # noqa: E402
    DEFAULT_RANK_WEIGHTS,
    MarketTrendScanner,
    compute_row,
    select_universe,
)

WARMUP_1H = 240      # EMA200 + ADX 预热
WARMUP_4H = 60
EVAL_STEP_H = 4      # 每 4h 评估一次状态
FWD_H = 24           # 前瞻窗口


def acceptance_verdict(hit_rate: float, strong_hit: float,
                       decile_spread: float, avg_daily_flips: float) -> dict:
    """验收判定（r132 选项 A）：rank/decile 为正式验收，方向命中率仅作信息项。

    hit_rate_* 两个键保留是为了报告与历史对照可读，但 **不参与** acceptance_ok；
    退出码只看 decile_spread_ok 与 flips_ok（30 天实测 52.76% 不再是失败依据）。
    """
    verdict = {
        "hit_rate_all_ok": hit_rate >= 0.55,      # 信息项，不参与 acceptance_ok
        "hit_rate_ok": strong_hit >= 0.55,        # 信息项，不参与 acceptance_ok
        "decile_spread_ok": decile_spread > 0,
        "flips_ok": avg_daily_flips <= 6.0,
    }
    verdict["acceptance_ok"] = verdict["decile_spread_ok"] and verdict["flips_ok"]
    return verdict


def _fetch_history(client: OKXClient, symbol: str, bar: str, total_bars: int) -> list:
    """按 after 向更早分页抓取，返回升序的 OKX 原始数组列表。"""
    out = []
    after = None
    while len(out) < total_bars:
        limit = min(100, total_bars - len(out))
        path = f"/api/v5/market/history-candles?instId={symbol}&bar={bar}&limit={limit}"
        if after:
            path += f"&after={after}"
        data = client._make_request("GET", path)
        if not data or data.get("code") != "0" or not data.get("data"):
            break
        batch = data["data"]
        out.extend(batch)
        oldest = min(int(float(k[0])) for k in batch)
        after = str(oldest)
        if len(batch) < limit:
            break
    out.sort(key=lambda k: int(float(k[0])))
    return out


def _series(raw: list):
    highs = [float(k[2]) for k in raw]
    lows = [float(k[3]) for k in raw]
    closes = [float(k[4]) for k in raw]
    ts_list = [int(float(k[0])) for k in raw]
    return highs, lows, closes, ts_list


def _state_direction(state: str) -> int:
    if state in ("up", "up_weak"):
        return 1
    if state in ("down", "down_weak"):
        return -1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--top", type=int, default=24)
    ap.add_argument("--out-dir", default=os.path.join("docs", "ops"))
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args()

    config = load_config()
    client = OKXClient(config)
    params = {"rank_weights": dict(DEFAULT_RANK_WEIGHTS), "adx_floor": 15.0, "adx_saturation": 60.0}

    async def _universe():
        tickers = await client.get_swap_tickers_async()
        instruments = await client.get_swap_instruments_async()
        return tickers, instruments

    tickers, instruments = asyncio.run(_universe())
    symbols, meta = select_universe(tickers, instruments, top_n=args.top)
    tick_by_symbol = {t.get("instId"): t for t in tickers}
    print(f"[replay] universe: {len(symbols)} symbols (eligible={meta.get('eligible')}), "
          f"days={args.days}")

    # 当前 tickers 快照（历史时点的流动性/点差以当前值近似，报告标注）
    extras = {}
    for sym in symbols:
        t = tick_by_symbol.get(sym) or {}
        last = float(t.get("last") or 0)
        bid = float(t.get("bidPx") or 0)
        ask = float(t.get("askPx") or 0)
        mid = (bid + ask) / 2 if bid > 0 and ask > 0 else last
        spread_bp = (ask - bid) / mid * 1e4 if mid > 0 and ask >= bid > 0 else 0.0
        turnover = float(t.get("volCcy24h") or 0) * last
        extras[sym] = (turnover, spread_bp)

    end_ts = int(time.time() * 1000)
    start_ts = end_ts - (args.days + 12) * 86400 * 1000  # 预热 12 天
    eval_start = end_ts - args.days * 86400 * 1000
    fwd_ms = FWD_H * 3600 * 1000

    rows = []          # 评估样本
    per_symbol = {}
    errors = []
    for idx, sym in enumerate(symbols, 1):
        try:
            raw_1h = _fetch_history(client, sym, "1H", total_bars=(args.days + 12) * 24 // 1 + WARMUP_1H)
            raw_4h = _fetch_history(client, sym, "4H", total_bars=(args.days + 12) * 6 + WARMUP_4H)
            raw_1h = [k for k in raw_1h if int(float(k[0])) >= start_ts]
            highs_1h, lows_1h, closes_1h, ts_1h = _series(raw_1h)
            _, _, closes_4h, ts_4h = _series(raw_4h)
            if len(closes_1h) < WARMUP_1H + FWD_H + 10:
                errors.append({"symbol": sym, "error": f"insufficient_1h:{len(closes_1h)}"})
                continue
            turnover, spread_bp = extras.get(sym, (0.0, 0.0))
            base = {"highs": highs_1h, "lows": lows_1h, "closes": closes_1h}

            # 4H 序列按时间二分取切片
            import bisect
            n_evals = 0
            prev_dir = 0
            flips = defaultdict(int)
            t = eval_start  # 数据窗口已含预热段，评估从窗口起点开始
            while t + fwd_ms <= end_ts:
                i1 = bisect.bisect_right(ts_1h, t) - 1
                if i1 < WARMUP_1H or i1 + FWD_H >= len(ts_1h):
                    t += EVAL_STEP_H * 3600 * 1000
                    continue
                i4 = bisect.bisect_right(ts_4h, t) - 1
                if i4 < 50:
                    t += EVAL_STEP_H * 3600 * 1000
                    continue
                b1 = {k: v[:i1 + 1] for k, v in base.items()}
                b4 = {"closes": closes_4h[:i4 + 1]}
                mom = (closes_1h[i1] / closes_1h[i1 - 24] - 1.0) if i1 >= 24 else 0.0
                try:
                    row = compute_row(sym, b1, b4, turnover, spread_bp, mom, params)
                except Exception as e:
                    errors.append({"symbol": sym, "error": str(e)})
                    break
                fwd_ret = closes_1h[i1 + FWD_H] / closes_1h[i1] - 1.0
                d = _state_direction(row["trend_state"])
                day = datetime.fromtimestamp(t / 1000).date().isoformat()
                if d != 0 and prev_dir != 0 and d != prev_dir:
                    flips[day] += 1
                if d != 0:
                    prev_dir = d
                rows.append({
                    "symbol": sym, "ts": int(t), "day": day,
                    "state": row["trend_state"], "dir": d, "adx": row["adx"],
                    "rank": row["rank_score"], "fwd_ret": fwd_ret,
                })
                n_evals += 1
                t += EVAL_STEP_H * 3600 * 1000
            per_symbol[sym] = {
                "evals": n_evals,
                "flips_per_day": {k: v for k, v in sorted(flips.items())},
            }
            print(f"[replay] {idx}/{len(symbols)} {sym}: evals={n_evals}")
        except Exception as e:
            errors.append({"symbol": sym, "error": f"{type(e).__name__}: {e}"})
            print(f"[replay] {idx}/{len(symbols)} {sym}: ERROR {e}")

    # 方向命中
    directional = [r for r in rows if r["dir"] != 0]
    hits = sum(1 for r in directional if r["dir"] * r["fwd_ret"] > 0)
    hit_rate = hits / len(directional) if directional else 0.0

    def _bucket(seq):
        sub = [r for r in seq if r["dir"] != 0]
        if not sub:
            return {"n": 0, "hit_rate": 0.0}
        h = sum(1 for r in sub if r["dir"] * r["fwd_ret"] > 0)
        return {"n": len(sub), "hit_rate": round(h / len(sub), 4)}

    strong = [r for r in rows if r["state"] in ("up", "down")]
    weak = [r for r in rows if r["state"] in ("up_weak", "down_weak")]
    hit_by_state = {st: _bucket([r for r in rows if r["state"] == st])
                    for st in ("up", "down", "up_weak", "down_weak")}
    hit_strong = _bucket(strong)
    hit_weak = _bucket(weak)
    hit_adx25 = _bucket([r for r in rows if r["adx"] >= 25])
    hit_adx20 = _bucket([r for r in rows if r["adx"] >= 20])
    hit_adx15 = _bucket([r for r in rows if r["adx"] >= 15])

    # 横截面十分位差：同一时间戳的 rank 排序
    by_ts = defaultdict(list)
    for r in rows:
        by_ts[r["ts"]].append(r)
    spread_points = []
    for ts, group in by_ts.items():
        if len(group) < 10:
            continue
        group.sort(key=lambda x: x["rank"])
        k = max(len(group) // 10, 1)
        bottom = sum(g["fwd_ret"] for g in group[:k]) / k
        top = sum(g["fwd_ret"] for g in group[-k:]) / k
        spread_points.append(top - bottom)
    decile_spread = sum(spread_points) / len(spread_points) if spread_points else 0.0

    # 日均翻转
    all_flips = []
    for sym_stats in per_symbol.values():
        fpd = sym_stats.get("flips_per_day") or {}
        if fpd:
            all_flips.extend(fpd.values())
    avg_daily_flips = sum(all_flips) / len(all_flips) if all_flips else 0.0

    state_counts = defaultdict(int)
    for r in rows:
        state_counts[r["state"]] += 1

    strong_hit = hit_strong["hit_rate"]
    verdict = acceptance_verdict(hit_rate, strong_hit, decile_spread, avg_daily_flips)
    report = {
        "schema": "trend_scan_replay_v1",
        "acceptance": "rank_decile",
        "acceptance_note": ("2026-12-08 拍板选项 A：正式验收=decile_spread_ok && flips_ok；"
                            "hit_rate 为信息项，不再决定退出码"),
        "ts": datetime.now().isoformat(timespec="seconds"),
        "params": {
            "days": args.days, "top": args.top,
            "eval_step_hours": EVAL_STEP_H, "forward_hours": FWD_H,
            "warmup_1h": WARMUP_1H, "warmup_4h": WARMUP_4H,
            "rank_weights": DEFAULT_RANK_WEIGHTS,
        },
        "universe": {"selected": len(symbols), "eligible": meta.get("eligible")},
        "samples": len(rows),
        "directional_samples": len(directional),
        "state_counts": dict(state_counts),
        "hit_rate": round(hit_rate, 4),
        "hit_rate_all_directional": round(hit_rate, 4),
        "hit_rate_strong_only": strong_hit,
        "hit_by_state": hit_by_state,
        "hit_strong": hit_strong,
        "hit_weak": hit_weak,
        "hit_by_adx": {"adx>=25": hit_adx25, "adx>=20": hit_adx20, "adx>=15": hit_adx15},
        "hit_rate_target": 0.55,
        "decile_spread_24h": round(decile_spread, 6),
        "avg_daily_flips": round(avg_daily_flips, 2),
        "flip_target_max": 6.0,
        "verdict": verdict,
        "limitations": [
            "历史时点无盘口/成交额历史：流动性分层与点差用当前快照近似",
            "rank 分位差依赖上述近似，仅作方向性参考",
        ],
        "errors": errors[:20],
        "per_symbol": per_symbol,
    }
    print("\n===== SUMMARY =====")
    print(f"samples={len(rows)} directional={len(directional)}")
    print(f"hit_rate(all directional)={hit_rate:.2%}  [info]")
    print(f"hit_rate(strong up/down)={strong_hit:.2%}  [info] (原目标 >= 55%，r132 起仅展示)")
    print(f"hit_by_state={hit_by_state}")
    print(f"hit_by_adx={{'25': {hit_adx25}, '20': {hit_adx20}, '15': {hit_adx15}}}")
    print(f"decile_spread_24h={decile_spread:.4%} (>0) -> {'PASS' if verdict['decile_spread_ok'] else 'FAIL'}")
    print(f"avg_daily_flips={avg_daily_flips:.2f} (<=6) -> {'PASS' if verdict['flips_ok'] else 'FAIL'}")
    print(f"acceptance(rank_decile) -> {'PASS' if verdict['acceptance_ok'] else 'FAIL'}")
    print(f"errors={len(errors)}")

    if not args.no_write:
        os.makedirs(args.out_dir, exist_ok=True)
        path = os.path.join(args.out_dir, f"trend_scan_backtest_{datetime.now():%Y%m%d_%H%M}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print(f"report -> {path}")

    return 0 if verdict["acceptance_ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
