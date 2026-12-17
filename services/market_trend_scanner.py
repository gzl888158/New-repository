"""r129 B1/1a: 全局趋势扫描器（只读公开行情，默认 off，不接交易门）。

职责：按 60s 周期扫描 Top-N（默认 24）USDT 永续，输出趋势快照
（data/trend_scan_snapshot.json）供看板展示。纯观测设施：
- 不含任何下单/撤单/划转调用（tests/unit/test_r129_trend_scan.py 源码只读证明）；
- 默认 enabled=False 时不启动任务、不写快照；
- 单个币种失败只标记该行 stale/error，不中断整轮；
- r184：同轮复用 tickers/instruments 产出 USDT 永续 24h 涨幅榜只读参考（快照 `gainers` 段）。

指标（全部自实现纯函数，便于 30 天回放验证复用）：
EMA20/50/200、Wilder ADX14(+DI/-DI)、ATR14、24h 动量、spread bp、
liquidity_tier(A/B/C) 与 rank_score（趋势/动量/流动性加权）。
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from services.swap_gainers import (
    DEFAULT_TOP_N, build_gainers_reference, degraded_gainers, liquidity_tier,
)

SCHEMA_VERSION = 1

# Top-N 默认核心品种：始终保留在展示列表内（若通过基础过滤）
DEFAULT_CORE_SYMBOLS: Tuple[str, ...] = (
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
    "XRP-USDT-SWAP",
    "DOGE-USDT-SWAP",
)

DEFAULT_RANK_WEIGHTS = {"trend": 0.5, "momentum": 0.2, "liquidity": 0.3}

_LIQUIDITY_SCORE = {"A": 1.0, "B": 0.6, "C": 0.3}


# ───────────────────────── 纯函数指标 ─────────────────────────

def _f(value: Any, default: float = 0.0) -> float:
    """安全转 float：None/空串/NaN/inf/坏值一律回退 default。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(v) or math.isinf(v):
        return default
    return v


def ema(values: List[float], period: int) -> float:
    """指数移动平均（SMA 种子）。样本不足返回 0.0。"""
    n = len(values)
    if period <= 0 or n < period:
        return 0.0
    seed = sum(values[:period]) / period
    alpha = 2.0 / (period + 1)
    out = seed
    for v in values[period:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def atr(highs: List[float], lows: List[float], closes: List[float], period: int = 14) -> float:
    """Wilder ATR。样本不足返回 0.0。"""
    n = len(closes)
    if n < period + 1:
        return 0.0
    trs = []
    for i in range(1, n):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    if len(trs) < period:
        return 0.0
    value = sum(trs[:period]) / period
    for tr in trs[period:]:
        value = (value * (period - 1) + tr) / period
    return value


def wilder_adx(highs: List[float], lows: List[float], closes: List[float],
               period: int = 14) -> Tuple[float, float, float]:
    """Wilder ADX / +DI / -DI。样本不足返回 (0,0,0)。"""
    n = len(closes)
    if n < period * 2 + 1:
        return 0.0, 0.0, 0.0
    trs: List[float] = []
    pdms: List[float] = []
    mdms: List[float] = []
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        pdm = up if (up > down and up > 0) else 0.0
        mdm = down if (down > up and down > 0) else 0.0
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
        pdms.append(pdm)
        mdms.append(mdm)

    def _wilder_smooth(values: List[float]) -> List[float]:
        s = sum(values[:period])
        out = [s]
        for v in values[period:]:
            s = s - s / period + v
            out.append(s)
        return out

    tr_s = _wilder_smooth(trs)
    pdm_s = _wilder_smooth(pdms)
    mdm_s = _wilder_smooth(mdms)

    dxs: List[float] = []
    pdi = mdi = 0.0
    for trv, pv, mv in zip(tr_s, pdm_s, mdm_s):
        if trv <= 0:
            continue
        pdi = 100.0 * pv / trv
        mdi = 100.0 * mv / trv
        denom = pdi + mdi
        dxs.append(100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0)
    if not dxs:
        return 0.0, 0.0, 0.0
    if len(dxs) < period:
        adx = sum(dxs) / len(dxs)
    else:
        adx = sum(dxs[:period]) / period
        for dx in dxs[period:]:
            adx = (adx * (period - 1) + dx) / period
    return adx, pdi, mdi


def classify_trend_state(ema20: float, ema50: float, ema200: float,
                         adx: float, plus_di: float, minus_di: float) -> str:
    """趋势状态分类：up/down（强排列+ADX≥25）、up_weak/down_weak、range。

    弱趋势要求 EMA20 与 EMA200 有 ≥2% 的分离度，避免均线粘连误报方向。
    """
    sep = abs(ema20 - ema200) / ema200 if ema200 > 0 else 0.0
    if ema20 > ema50 > ema200 and adx >= 25 and plus_di > minus_di:
        return "up"
    if ema20 < ema50 < ema200 and adx >= 25 and minus_di > plus_di:
        return "down"
    if sep >= 0.02 and ema20 > ema50 and plus_di > minus_di:
        return "up_weak"
    if sep >= 0.02 and ema20 < ema50 and minus_di > plus_di:
        return "down_weak"
    return "range"


def score_trend(adx: float, mtf_agreement: float,
                adx_floor: float = 15.0, adx_saturation: float = 60.0) -> float:
    """趋势评分 ∈[0,1]：ADX 归一（floor→saturation）占 70%，多周期一致占 30%。"""
    span = max(adx_saturation - adx_floor, 1e-9)
    adx_norm = min(max((adx - adx_floor) / span, 0.0), 1.0)
    mtf = min(max(mtf_agreement, 0.0), 1.0)
    return 0.7 * adx_norm + 0.3 * mtf


def _squash_momentum(momentum_24h: float) -> float:
    """24h 动量压缩到 [0,1]（±10% 截断线性映射）。"""
    return (min(max(momentum_24h, -0.10), 0.10) + 0.10) / 0.20


def rank_score(trend_score: float, momentum_24h: float, liquidity: str,
               weights: Optional[Dict[str, float]] = None) -> float:
    """综合排序分 ∈[0,1]：趋势/动量/流动性加权（权重默认 0.5/0.2/0.3）。"""
    w = dict(DEFAULT_RANK_WEIGHTS)
    if weights:
        for k, v in weights.items():
            if k in w:
                w[k] = _f(v, w[k])
    score = (
        w["trend"] * min(max(trend_score, 0.0), 1.0)
        + w["momentum"] * _squash_momentum(momentum_24h)
        + w["liquidity"] * _LIQUIDITY_SCORE.get(liquidity, 0.3)
    )
    return min(max(score, 0.0), 1.0)


def select_universe(
    tickers: List[Dict[str, Any]],
    instruments: List[Dict[str, Any]],
    top_n: int = 24,
    min_turnover: float = 5_000_000,
    max_spread_bp: float = 20.0,
    core_symbols: Tuple[str, ...] = DEFAULT_CORE_SYMBOLS,
) -> Tuple[List[str], Dict[str, Any]]:
    """从全市场 tickers 选出 Top-N USDT 永续（by 24h turnover），核心品种保留。

    过滤：非 -USDT-SWAP / instrument state != live / 价格或盘口缺失 /
    spread>max_spread_bp / turnover<min_turnover。返回 (selected, meta)。
    """
    inst_map = {str(i.get("instId", "")): i for i in instruments or [] if isinstance(i, dict)}

    # 同 instId 多条 ticker 时后者覆盖前者（测试语义：以最后一条为准）
    ticker_map: Dict[str, Dict[str, Any]] = {}
    for t in tickers or []:
        if not isinstance(t, dict):
            continue
        inst_id = str(t.get("instId", "") or t.get("symbol", ""))
        if inst_id:
            ticker_map[inst_id] = t

    candidates: List[Tuple[float, str]] = []
    for inst_id, t in ticker_map.items():
        if not inst_id.endswith("-USDT-SWAP"):
            continue
        inst = inst_map.get(inst_id) or {}
        if inst and str(inst.get("state", "live")) != "live":
            continue
        last = _f(t.get("last"))
        bid = _f(t.get("bidPx"))
        ask = _f(t.get("askPx"))
        if last <= 0 or bid <= 0 or ask <= 0 or ask < bid:
            continue
        mid = (bid + ask) / 2.0
        spread_bp = (ask - bid) / mid * 1e4 if mid > 0 else 9999.0
        if spread_bp > max_spread_bp:
            continue
        turnover = _f(t.get("turnover_24h"))
        if turnover <= 0:
            vol_ccy = _f(t.get("volCcy24h"))
            if vol_ccy > 0:
                turnover = vol_ccy * last
            else:
                turnover = _f(t.get("vol24h")) * last
        if turnover < min_turnover:
            continue
        candidates.append((turnover, inst_id))

    candidates.sort(key=lambda x: (-x[0], x[1]))
    ordered = [sym for _, sym in candidates]
    selected = ordered[:max(int(top_n), 1)]

    # 核心品种恒含：挤掉末位非核心
    for core in core_symbols or ():
        if core in selected or core not in ordered:
            continue
        if len(selected) < max(int(top_n), 1):
            selected.append(core)
            continue
        for idx in range(len(selected) - 1, -1, -1):
            if selected[idx] not in set(core_symbols):
                selected[idx] = core
                break

    meta = {
        "eligible": len(ordered),
        "eligible_symbols": ordered,
        "total_tickers": len(ticker_map),
        "filters": {
            "inst_suffix": "-USDT-SWAP",
            "state": "live",
            "min_turnover": min_turnover,
            "max_spread_bp": max_spread_bp,
            "top_n": top_n,
        },
    }
    return selected, meta


def _bars_arrays(raw: List[List[Any]]) -> Dict[str, List[float]]:
    """OKX 倒序 K 线数组 → 升序的高/低/收序列。"""
    rows = []
    for k in raw or []:
        if not isinstance(k, (list, tuple)) or len(k) < 5:
            continue
        rows.append(k)
    rows.sort(key=lambda k: _f(k[0]))
    return {
        "highs": [_f(k[2]) for k in rows],
        "lows": [_f(k[3]) for k in rows],
        "closes": [_f(k[4]) for k in rows],
    }


def compute_row(symbol: str, bars_1h: Dict[str, List[float]],
                bars_4h: Dict[str, List[float]], turnover_24h: float,
                spread_bp: float, momentum_24h: float,
                params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """单币种趋势行（纯函数，回放复用）。样本不足抛 ValueError。"""
    p = params or {}
    closes_1h = bars_1h.get("closes") or []
    highs_1h = bars_1h.get("highs") or []
    lows_1h = bars_1h.get("lows") or []
    if len(closes_1h) < 60:
        raise ValueError(f"insufficient_history:{len(closes_1h)}")

    e20 = ema(closes_1h, 20)
    e50 = ema(closes_1h, 50)
    e200 = ema(closes_1h, 200) if len(closes_1h) >= 200 else ema(closes_1h, len(closes_1h))
    adx, pdi, mdi = wilder_adx(highs_1h, lows_1h, closes_1h)
    atr_v = atr(highs_1h, lows_1h, closes_1h)
    last_close = closes_1h[-1]
    atr_pct = (atr_v / last_close * 100.0) if last_close > 0 else 0.0

    state = classify_trend_state(e20, e50, e200, adx, pdi, mdi)

    # 4H 多周期一致
    closes_4h = (bars_4h or {}).get("closes") or []
    if len(closes_4h) >= 50:
        e20_4h = ema(closes_4h, 20)
        e50_4h = ema(closes_4h, 50)
        dir_4h = 1 if e20_4h > e50_4h else (-1 if e20_4h < e50_4h else 0)
    else:
        dir_4h = 0
    dir_1h = 1 if state in ("up", "up_weak") else (-1 if state in ("down", "down_weak") else 0)
    if dir_1h != 0 and dir_1h == dir_4h:
        agreement = 1.0
    elif dir_1h != 0 and dir_4h != 0:
        agreement = 0.0
    else:
        agreement = 0.5

    t_score = score_trend(adx, agreement,
                          adx_floor=_f(p.get("adx_floor"), 15.0),
                          adx_saturation=_f(p.get("adx_saturation"), 60.0))
    tier = liquidity_tier(turnover_24h, spread_bp)
    r_score = rank_score(t_score, momentum_24h, tier, p.get("rank_weights"))

    return {
        "symbol": symbol,
        "trend_state": state,
        "trend_score": round(t_score, 4),
        "adx": round(adx, 2),
        "atr_pct": round(atr_pct, 3),
        "spread_bp": round(spread_bp, 2),
        "turnover_24h": round(turnover_24h, 0),
        "liquidity_tier": tier,
        "momentum_24h": round(momentum_24h, 4),
        "rank_score": round(r_score, 4),
        "stale": False,
        "error": "",
    }


# ───────────────────────── 扫描器 ─────────────────────────

class MarketTrendScanner:
    """60s 周期全局趋势扫描器（默认 off；start() 未启用时立即返回）。"""

    def __init__(self, config: Optional[Dict[str, Any]], client: Any,
                 snapshot_path: Optional[str] = None):
        cfg = (config or {}).get("trend_scan") or {}
        self._cfg = cfg
        self._client = client
        self._enabled = bool(cfg.get("enabled", False))
        self._top_n = int(cfg.get("top_n", 24) or 24)
        self._interval_sec = max(int(cfg.get("interval_sec", 60) or 60), 10)
        self._concurrency = max(int(cfg.get("concurrency", 3) or 3), 1)
        self._min_turnover = _f(cfg.get("min_turnover_usdt"), 5_000_000.0)
        self._max_spread_bp = _f(cfg.get("max_spread_bp"), 20.0)
        self._k1h_limit = int(cfg.get("kline_1h_limit", 240) or 240)
        self._k4h_limit = int(cfg.get("kline_4h_limit", 120) or 120)
        self._core_symbols = tuple(cfg.get("core_symbols") or DEFAULT_CORE_SYMBOLS)
        self._rank_weights = cfg.get("rank_weights") or dict(DEFAULT_RANK_WEIGHTS)
        self._adx_floor = _f(cfg.get("adx_floor"), 15.0)
        self._adx_saturation = _f(cfg.get("adx_saturation"), 60.0)
        # r184：涨幅榜只读参考（复用同轮 tickers/instruments；候选池仅作标注不参与判定）
        self._focus_cfg = (config or {}).get("focused_allocation") or {}
        self._gainers_top_n = max(1, int(_f(cfg.get("gainers_top_n"), float(DEFAULT_TOP_N))))
        self._gainers_min_turnover = _f(cfg.get("gainers_min_turnover_usdt"), self._min_turnover)
        self._gainers_max_spread_bp = _f(cfg.get("gainers_max_spread_bp"), self._max_spread_bp)
        self._snapshot_path = snapshot_path or str(
            cfg.get("snapshot_path")
            or os.path.join("data", "trend_scan_snapshot.json")
        )
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._last_snapshot: Optional[Dict[str, Any]] = None

    # —— 生命周期 ——
    async def start(self) -> None:
        if not self._enabled:
            logger.info("TrendScanner disabled (trend_scan.enabled=false), not started")
            return
        if self._task is not None and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info(f"TrendScanner started (top_n={self._top_n}, interval={self._interval_sec}s)")

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _loop(self) -> None:
        while self._running:
            t0 = time.time()
            try:
                await self.scan_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"TrendScanner scan failed (will retry): {e}")
            elapsed = time.time() - t0
            await asyncio.sleep(max(self._interval_sec - elapsed, 1.0))

    # —— 数据获取（兼容 FakeOkxClient：优先 get_candles_async，回退 get_kline_async） ——
    async def _fetch_candles(self, symbol: str, interval: str, limit: int) -> List[List[Any]]:
        fetch = getattr(self._client, "get_candles_async", None)
        if callable(fetch):
            return await fetch(symbol, interval, limit) or []
        return await self._client.get_kline_async(symbol, interval, limit) or []

    def _build_gainers(self, tickers: Any, instruments: Any, ts: str,
                       error: Optional[str] = None) -> Dict[str, Any]:
        """r184：生成涨幅榜参考段；任何异常降级为空榜，不影响趋势快照。"""
        kw = dict(top_n=self._gainers_top_n, min_turnover=self._gainers_min_turnover,
                  max_spread_bp=self._gainers_max_spread_bp,
                  focus_cfg=self._focus_cfg, ts=ts, error=error)
        try:
            return build_gainers_reference(tickers, instruments, **kw)
        except Exception as e:  # noqa: BLE001 - 榜单失败不拖垮趋势快照
            kw.pop("error", None)
            return degraded_gainers(error=f"gainers:{e}", **kw)

    # —— 单轮扫描 ——
    async def scan_once(self) -> Dict[str, Any]:
        """执行一轮扫描：选币 → 并发取K线计算 → 原子写快照。返回快照 dict。"""
        t0 = time.time()
        params = {
            "top_n": self._top_n,
            "interval_sec": self._interval_sec,
            "rank_weights": dict(self._rank_weights),
            "adx_floor": self._adx_floor,
            "adx_saturation": self._adx_saturation,
            "min_turnover_usdt": self._min_turnover,
            "max_spread_bp": self._max_spread_bp,
        }
        ts = datetime.now().isoformat(timespec="seconds")
        snapshot: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "ts": ts,
            "duration_sec": 0.0,
            "universe": {"selected": 0, "coverage_pct": 0.0},
            "params": params,
            "stale": False,
            "error_count": 0,
            "rows": [],
            "gainers": self._build_gainers([], [], ts),
        }

        try:
            tickers = await self._client.get_swap_tickers_async()
            instruments = await self._client.get_swap_instruments_async()
        except Exception as e:
            snapshot["stale"] = True
            snapshot["errors"] = [f"market_data:{e}"]
            snapshot["gainers"] = self._build_gainers([], [], ts, error=f"market_data:{e}")
            snapshot["duration_sec"] = round(time.time() - t0, 2)
            self._write_snapshot(snapshot)
            return snapshot
        if not tickers:
            snapshot["stale"] = True
            snapshot["errors"] = ["market_data:empty_tickers"]
            snapshot["gainers"] = self._build_gainers([], [], ts, error="market_data:empty_tickers")
            snapshot["duration_sec"] = round(time.time() - t0, 2)
            self._write_snapshot(snapshot)
            return snapshot
        snapshot["gainers"] = self._build_gainers(tickers, instruments, ts)

        selected, universe_meta = select_universe(
            tickers, instruments,
            top_n=self._top_n,
            min_turnover=self._min_turnover,
            max_spread_bp=self._max_spread_bp,
            core_symbols=self._core_symbols,
        )
        ticker_map: Dict[str, Dict[str, Any]] = {}
        for t in tickers or []:
            inst_id = str(t.get("instId", "") or "")
            if inst_id:
                ticker_map[inst_id] = t

        sem = asyncio.Semaphore(self._concurrency)

        async def _scan_symbol(sym: str) -> Dict[str, Any]:
            tick = ticker_map.get(sym) or {}
            last = _f(tick.get("last"))
            bid = _f(tick.get("bidPx"))
            ask = _f(tick.get("askPx"))
            mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 else last
            spread_bp = (ask - bid) / mid * 1e4 if mid > 0 and ask >= bid > 0 else 0.0
            open_24h = _f(tick.get("open24h"))
            momentum = (last - open_24h) / open_24h if open_24h > 0 and last > 0 else 0.0
            turnover = _f(tick.get("turnover_24h"))
            if turnover <= 0:
                vol_ccy = _f(tick.get("volCcy24h"))
                turnover = vol_ccy * last if vol_ccy > 0 else _f(tick.get("vol24h")) * last
            try:
                async with sem:
                    raw_1h = await self._fetch_candles(sym, "1H", self._k1h_limit)
                    raw_4h = await self._fetch_candles(sym, "4H", self._k4h_limit)
                row = compute_row(
                    sym, _bars_arrays(raw_1h), _bars_arrays(raw_4h),
                    turnover, spread_bp, momentum, params,
                )
                return row
            except Exception as e:
                return {
                    "symbol": sym,
                    "trend_state": "unknown",
                    "trend_score": 0.0,
                    "adx": 0.0,
                    "atr_pct": 0.0,
                    "spread_bp": round(spread_bp, 2),
                    "turnover_24h": round(turnover, 0),
                    "liquidity_tier": liquidity_tier(turnover, spread_bp),
                    "momentum_24h": round(momentum, 4),
                    "rank_score": -1.0,
                    "stale": True,
                    "error": str(e) or e.__class__.__name__,
                }

        rows = await asyncio.gather(*[_scan_symbol(s) for s in selected])
        rows = sorted(rows, key=lambda r: _f(r.get("rank_score"), -1.0), reverse=True)
        ok_rows = [r for r in rows if not r.get("stale")]
        error_count = len(rows) - len(ok_rows)

        snapshot["rows"] = rows
        snapshot["error_count"] = error_count
        snapshot["stale"] = len(ok_rows) == 0 and len(rows) > 0
        snapshot["universe"] = {
            "selected": len(selected),
            "coverage_pct": round(len(ok_rows) / len(selected) * 100.0, 1) if selected else 0.0,
            "meta": universe_meta,
        }
        snapshot["duration_sec"] = round(time.time() - t0, 2)
        self._last_snapshot = snapshot
        self._write_snapshot(snapshot)
        logger.debug(
            f"TrendScanner scan done: {len(ok_rows)}/{len(selected)} ok, "
            f"duration={snapshot['duration_sec']}s, errors={error_count}"
        )
        return snapshot

    # —— 快照原子写 ——
    def _write_snapshot(self, snapshot: Dict[str, Any]) -> None:
        try:
            path = self._snapshot_path
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except Exception as e:
            logger.debug(f"TrendScanner snapshot write failed: {e}")
