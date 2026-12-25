"""r260: 震荡区间质量分析（只读快照，供 MarketRegimeEngine 透传、震荡策略/AGI 消费）。

在既有 regime 分类判据之外，对引擎缓存的 1H K 线做区间结构量化：
- 支撑/阻力（回看窗口排除最新一根未收完 K 线，避免前视）
- 区间宽度%、边界触及次数、价格在区间中的相对位置
- Kaufman 效率比（低＝来回震荡/均值回归，高＝单边推进）
- ADX（来自引擎趋势明细；缺失按中性 0.6 计分）
- 布林带宽%（20 周期 2σ 带宽 / 中轨）
合成 range_quality∈[0,1]：0.35×效率 + 0.25×ADX + 0.25×触及 + 0.15×宽度。

约束：
- 只读缓存、不修改既有 regime 分类与 confidence/strength 公式；
- 数据不足 / 价格异常 / 计算异常一律返回 None（fail-closed），调用方按缺失处理；
- 5 秒 TTL 且最新 K 线时间戳变化即失效，避免同周期内重复计算。
"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

RANGE_LOOKBACK = 48
MIN_BARS = 30
TOUCH_PROXIMITY_OF_RANGE = 0.05
MIN_HEALTHY_WIDTH_PCT = 0.003
MAX_HEALTHY_WIDTH_PCT = 0.12
SNAPSHOT_TTL_SECONDS = 5.0

# 权重与刻度（与 r260 审计口径一致，改动需同步测试）
_WEIGHT_EFFICIENCY = 0.35
_WEIGHT_ADX = 0.25
_WEIGHT_TOUCH = 0.25
_WEIGHT_WIDTH = 0.15
_ER_FULL_AT = 0.15
_ER_ZERO_AT = 0.50
_ADX_FULL_AT = 18.0
_ADX_ZERO_AT = 28.0
_NEUTRAL_ADX_SCORE = 0.6
_TOUCH_FULL_COUNT = 3.0


def _to_arrays(klines: Sequence[Any]) -> Tuple[List[float], List[float], List[float]]:
    highs: List[float] = []
    lows: List[float] = []
    closes: List[float] = []
    for k in klines or ():
        try:
            if isinstance(k, dict):
                closes.append(float(k.get("close", 0)))
                highs.append(float(k.get("high", 0)))
                lows.append(float(k.get("low", 0)))
            else:
                closes.append(float(k[4]))
                highs.append(float(k[2]))
                lows.append(float(k[3]))
        except (IndexError, TypeError, ValueError, KeyError):
            continue
    return highs, lows, closes


def _efficiency_ratio(closes: Sequence[float]) -> Optional[float]:
    if len(closes) < 2:
        return None
    net = abs(closes[-1] - closes[0])
    path = sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes)))
    if path <= 0:
        return 0.0
    return net / path


def _bollinger_bandwidth_pct(closes: Sequence[float], period: int = 20) -> Optional[float]:
    if len(closes) < period:
        return None
    window = closes[-period:]
    mean = sum(window) / period
    if mean <= 0:
        return None
    var = sum((x - mean) ** 2 for x in window) / period
    return (4.0 * math.sqrt(var)) / mean


def _lower_is_better(value: Optional[float], full_at: float, zero_at: float) -> Optional[float]:
    if value is None:
        return None
    if value <= full_at:
        return 1.0
    if value >= zero_at:
        return 0.0
    return (zero_at - value) / (zero_at - full_at)


def _width_score(width_pct: float) -> float:
    if width_pct < MIN_HEALTHY_WIDTH_PCT:
        return 0.0
    if width_pct <= MAX_HEALTHY_WIDTH_PCT:
        return 1.0
    return max(0.0, 1.0 - (width_pct - MAX_HEALTHY_WIDTH_PCT) / MAX_HEALTHY_WIDTH_PCT)


def analyze_range(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
                  adx: Optional[float] = None, lookback: int = RANGE_LOOKBACK) -> Optional[Dict[str, Any]]:
    """合成区间质量快照；数据不足/异常返回 None。"""
    n = len(closes)
    if n < MIN_BARS or len(highs) != n or len(lows) != n:
        return None
    if any(not math.isfinite(v) for v in (closes[-1], highs[-1], lows[-1])) or closes[-1] <= 0:
        return None
    window = min(int(lookback), n)
    # 排除最新未收完 K 线做边界，避免用未定型极值定义区间
    boundary_h = highs[-(window):-1] or highs[-window:]
    boundary_l = lows[-(window):-1] or lows[-window:]
    range_high = max(boundary_h)
    range_low = min(boundary_l)
    price = float(closes[-1])
    if range_high <= range_low or range_low <= 0:
        return None
    width_pct = (range_high - range_low) / price
    mid = (range_high + range_low) / 2.0
    position = (price - range_low) / (range_high - range_low)

    tol = (range_high - range_low) * TOUCH_PROXIMITY_OF_RANGE
    touches_low = sum(1 for lo in boundary_l if lo <= range_low + tol)
    touches_high = sum(1 for hi in boundary_h if hi >= range_high - tol)
    touch_count = int(min(touches_low, touches_high))

    er = _efficiency_ratio(list(closes[-window:]))
    bandwidth = _bollinger_bandwidth_pct(list(closes[-window:]), 20)
    adx_value: Optional[float] = None
    if isinstance(adx, (int, float)) and math.isfinite(adx) and adx > 0:
        adx_value = float(adx)

    er_score = _lower_is_better(er, _ER_FULL_AT, _ER_ZERO_AT)
    adx_score = _lower_is_better(adx_value, _ADX_FULL_AT, _ADX_ZERO_AT)
    if adx_score is None:
        adx_score = _NEUTRAL_ADX_SCORE
    touch_score = min(1.0, max(0.0, touch_count / _TOUCH_FULL_COUNT))
    width_score = _width_score(width_pct)
    er_component = er_score if er_score is not None else 0.0

    quality = (_WEIGHT_EFFICIENCY * er_component
               + _WEIGHT_ADX * adx_score
               + _WEIGHT_TOUCH * touch_score
               + _WEIGHT_WIDTH * width_score)
    quality = round(max(0.0, min(1.0, quality)), 4)
    return {
        "range_quality": quality,
        "range_metrics": {
            "support": round(range_low, 8),
            "resistance": round(range_high, 8),
            "mid": round(mid, 8),
            "width_pct": round(width_pct, 5),
            "touch_count": touch_count,
            "efficiency_ratio": round(er, 4) if er is not None else None,
            "adx": round(adx_value, 2) if adx_value is not None else None,
            "boll_bandwidth_pct": round(bandwidth, 5) if bandwidth is not None else None,
            "price_position": round(position, 4),
            "components": {
                "efficiency": round(er_component, 3),
                "adx": round(adx_score, 3),
                "touch": round(touch_score, 3),
                "width": round(width_score, 3),
            },
        },
    }


def _last_kline_ts(klines: Sequence[Any]) -> float:
    try:
        last = klines[-1]
        if isinstance(last, dict):
            return float(last.get("timestamp", last.get("ts", 0)) or 0)
        return float(last[0])
    except (IndexError, TypeError, ValueError, KeyError):
        return 0.0


def get_range_snapshot(kline_cache: Optional[Dict[str, Any]],
                       trend_detail: Optional[Dict[str, Any]], symbol: str,
                       cache: Optional[Dict[str, Any]] = None,
                       ttl: float = SNAPSHOT_TTL_SECONDS) -> Optional[Dict[str, Any]]:
    """从引擎缓存构建（并缓存）指定币种的区间质量快照；无数据返回 None。"""
    klines = (kline_cache or {}).get(f"{symbol}_1H") or []
    if len(klines) < MIN_BARS:
        return None
    last_ts = _last_kline_ts(klines)
    now = time.time()
    if cache is not None:
        entry = cache.get(symbol)
        if entry and entry[0] == last_ts and (now - entry[1]) < ttl:
            return entry[2]
    snapshot: Optional[Dict[str, Any]] = None
    try:
        highs, lows, closes = _to_arrays(klines)
        detail = (trend_detail or {}).get(symbol) or {}
        adx_val = detail.get("adx")
        adx = float(adx_val) if isinstance(adx_val, (int, float)) else None
        snapshot = analyze_range(highs, lows, closes, adx=adx)
    except Exception:
        snapshot = None
    if cache is not None:
        cache[symbol] = (last_ts, now, snapshot)
    return snapshot
