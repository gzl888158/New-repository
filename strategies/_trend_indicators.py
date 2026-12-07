"""#526 趋势指标共享标尺（Wilder ADX / Wilder RSI / 趋势相位门）。

背景（r126 深化交易策略）：
- 系统内已有两套互不相干的趋势强度实现：donchian 的 `_wilder_adx`（ADX 下限门）
  与 `analysis/trend_phase.py` 的相位分类器（仅 AGI 信号路径接线，策略路径从未使用）。
- 本模块把 Wilder ADX/RSI 提成单一标尺，供策略路径复用，并把相位分类器
  接成「衰竭期拒绝追单」的入场门（只收紧，不放宽）。

纪律：
- 纯 numpy，零三方依赖；不读写任何外部状态。
- ADX 数值与 `DonchianBreakoutStrategy._wilder_adx` 原实现逐位一致
  （donchian 已改为委托本模块；parity 由 tests/unit/test_r126_trend_phase_gate.py 钉死）。
- 数据不足/含 NaN 一律 fail-open：返回哨兵（ADX=-1.0 / RSI=None），相位门放行。
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

import numpy as np

from analysis.trend_phase import TrendPhase, classify_trend_phase


def wilder_adx(highs, lows, closes, period: int = 14) -> Dict[str, Optional[float]]:
    """标准 Wilder ADX 指标组。

    返回 dict：
      ok: bool — 数据是否足量（len > 2*period 且无 NaN）
      adx: float — 最新 ADX（ok=False 时为 -1.0 哨兵，与 donchian 旧契约一致）
      adx_prev: float|None — 上一根 ADX（用于拐头检测；不足时为 None）
      plus_di / minus_di: float|None — 最新 +DI / -DI
    """
    highs = np.asarray(highs, dtype=float)
    lows = np.asarray(lows, dtype=float)
    closes = np.asarray(closes, dtype=float)
    n = len(closes)
    unavailable: Dict[str, Optional[float]] = {
        "ok": False, "adx": -1.0, "adx_prev": None,
        "plus_di": None, "minus_di": None,
    }
    if n <= 2 * period:
        return unavailable
    if np.any(np.isnan(highs)) or np.any(np.isnan(lows)) or np.any(np.isnan(closes)):
        return unavailable

    tr = np.zeros(n)
    plus_dm = np.zeros(n)
    minus_dm = np.zeros(n)
    for i in range(1, n):
        tr[i] = max(highs[i] - lows[i],
                    abs(highs[i] - closes[i - 1]),
                    abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0

    def _wilder(x: np.ndarray) -> np.ndarray:
        s = np.zeros(n)
        s[period] = float(np.sum(x[1:period + 1]))
        for i in range(period + 1, n):
            s[i] = s[i - 1] - s[i - 1] / period + x[i]
        return s

    atr = _wilder(tr)
    s_plus = _wilder(plus_dm)
    s_minus = _wilder(minus_dm)

    dx = np.zeros(n)
    pdi_series = np.zeros(n)
    mdi_series = np.zeros(n)
    for i in range(period, n):
        if atr[i] <= 0:
            continue
        pdi = 100.0 * s_plus[i] / atr[i]
        mdi = 100.0 * s_minus[i] / atr[i]
        pdi_series[i] = pdi
        mdi_series[i] = mdi
        denom = pdi + mdi
        dx[i] = 100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0

    start = 2 * period
    adx_series = np.zeros(n)
    adx_val = float(np.mean(dx[period + 1:start + 1]))
    adx_series[start] = adx_val
    for i in range(start + 1, n):
        adx_val = (adx_val * (period - 1) + dx[i]) / period
        adx_series[i] = adx_val

    adx_prev: Optional[float] = None
    if n - 2 >= start:
        adx_prev = float(adx_series[n - 2])
    return {
        "ok": True,
        "adx": float(adx_series[n - 1]),
        "adx_prev": adx_prev,
        "plus_di": float(pdi_series[n - 1]),
        "minus_di": float(mdi_series[n - 1]),
    }


def wilder_rsi(closes, period: int = 14) -> Tuple[Optional[float], Optional[float]]:
    """标准 Wilder RSI（最新 / 上一根）。数据不足或含 NaN 返回 (None, None)。

    定义：gains/losses 以 period 根 diff 的算术均值为种子，之后
    avg = (avg*(period-1) + x) / period；avg_loss==0 时 RSI=100（有涨）或 50（无涨无跌）。
    """
    closes = np.asarray(closes, dtype=float)
    n = len(closes)
    if n <= period + 1:
        return None, None
    if np.any(np.isnan(closes)):
        return None, None

    diff = np.diff(closes)  # diff[i] = closes[i+1] - closes[i]
    gains = np.where(diff > 0, diff, 0.0)
    losses = np.where(diff < 0, -diff, 0.0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))

    def _rsi(ag: float, al: float) -> float:
        if al == 0:
            return 100.0 if ag > 0 else 50.0
        rs = ag / al
        return 100.0 - 100.0 / (1.0 + rs)

    rsi_series = np.full(n, np.nan)
    rsi_series[period] = _rsi(avg_gain, avg_loss)
    for i in range(period, n - 1):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rsi_series[i + 1] = _rsi(avg_gain, avg_loss)

    rsi_now = float(rsi_series[n - 1])
    rsi_prev = float(rsi_series[n - 2]) if not np.isnan(rsi_series[n - 2]) else None
    return rsi_now, rsi_prev


def classify_entry_phase(highs, lows, closes, direction: str,
                         adx_period: int = 14, rsi_period: int = 14) -> Dict[str, object]:
    """用同一把标尺算出「入场相位」，复用 analysis.trend_phase 分类器。

    返回 dict：phase（TrendPhase）、adx/adx_prev/plus_di/minus_di/rsi/rsi_prev
    （不可得时为 None）。任何数据缺口 → phase=UNKNOWN（fail-open，调用方放行）。
    """
    adx_info = wilder_adx(highs, lows, closes, adx_period)
    rsi_now, rsi_prev = wilder_rsi(closes, rsi_period)
    closes_arr = np.asarray(closes, dtype=float)

    if not adx_info["ok"] or rsi_now is None:
        return {
            "phase": TrendPhase.UNKNOWN,
            "adx": None, "adx_prev": None, "plus_di": None, "minus_di": None,
            "rsi": rsi_now, "rsi_prev": rsi_prev,
        }

    adx_now = float(adx_info["adx"])
    adx_prev = adx_info["adx_prev"]
    if adx_prev is None:
        adx_prev = adx_now  # 无前值 → 视为不拐头（fail-open 方向）
    rsi_prev_eff = rsi_prev if rsi_prev is not None else rsi_now  # 无前值 → 视为无背离

    phase = classify_trend_phase(
        adx_now=adx_now,
        adx_prev=float(adx_prev),
        plus_di=float(adx_info["plus_di"] or 0.0),
        minus_di=float(adx_info["minus_di"] or 0.0),
        rsi_now=rsi_now,
        rsi_prev=float(rsi_prev_eff),
        price_now=float(closes_arr[-1]),
        price_prev=float(closes_arr[-2]),
        direction=direction,
    )
    return {
        "phase": phase,
        "adx": adx_now, "adx_prev": float(adx_prev),
        "plus_di": adx_info["plus_di"], "minus_di": adx_info["minus_di"],
        "rsi": rsi_now, "rsi_prev": rsi_prev,
    }
