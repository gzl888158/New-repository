# -*- coding: utf-8 -*-
"""r260: 震荡行情质量分析 + 震荡策略消费 range_quality。

覆盖：
- 合成区间质量：正弦震荡 → 高质量；单边趋势 → 低质量；数据不足/异常 → None
- get_range_snapshot：5s TTL 缓存 + 新 K 线时间戳失效 + 无数据 None
- MarketRegimeEngine.get_symbol_regime 附加 range_quality/range_metrics（不改 regime 判据）
- AGI fused_regime_data 透传 range_quality
- OscillationHarvestStrategy：低区间质量拦截、质量提升置信度、质量崩塌主动离场
"""
import math
from types import SimpleNamespace

import numpy as np
import pytest

from services.range_analysis import analyze_range, get_range_snapshot
from services.market_regime_engine import MarketRegimeEngine
from core._agent_market_regime import fused_regime_data
from strategies.oscillation_harvest_strategy import OscillationHarvestStrategy


def _oscillating_series(n=60, base=100.0, amp=2.0, period=8.0):
    closes, highs, lows = [], [], []
    for i in range(n):
        c = base + amp * math.sin(2.0 * math.pi * i / period)
        closes.append(c)
        highs.append(c + 0.2)
        lows.append(c - 0.2)
    return highs, lows, closes


def _trending_series(n=60, base=100.0, step=0.005):
    closes, highs, lows = [], [], []
    for i in range(n):
        c = base * ((1.0 + step) ** i)
        closes.append(c)
        highs.append(c * 1.001)
        lows.append(c * 0.999)
    return highs, lows, closes


def _klines_from_series(highs, lows, closes):
    return [
        {"timestamp": i * 3600000, "high": str(h), "low": str(l), "close": str(c)}
        for i, (h, l, c) in enumerate(zip(highs, lows, closes))
    ]


# ── 区间质量分析 ───────────────────────────────────────────────────────────

def test_oscillating_series_scores_high_range_quality():
    highs, lows, closes = _oscillating_series()
    snap = analyze_range(highs, lows, closes, adx=16.0)
    assert snap is not None
    assert snap["range_quality"] >= 0.85
    m = snap["range_metrics"]
    assert m["touch_count"] >= 3
    assert m["efficiency_ratio"] < 0.2
    assert m["components"]["efficiency"] == 1.0
    assert m["components"]["adx"] == 1.0
    assert 0.0 <= m["price_position"] <= 1.0


def test_trending_series_scores_low_range_quality():
    highs, lows, closes = _trending_series()
    snap = analyze_range(highs, lows, closes, adx=35.0)
    assert snap is not None
    assert snap["range_quality"] < 0.3
    m = snap["range_metrics"]
    assert m["efficiency_ratio"] > 0.8
    assert m["components"]["efficiency"] == 0.0
    assert m["components"]["adx"] == 0.0


def test_insufficient_or_invalid_data_returns_none():
    highs, lows, closes = _oscillating_series(n=10)
    assert analyze_range(highs, lows, closes) is None
    flat = ([100.0] * 40, [100.0] * 40, [100.0] * 40)
    assert analyze_range(*flat) is None
    zeros = ([1.0] * 40, [0.5] * 40, [0.0] * 40)
    assert analyze_range(*zeros) is None


# ── 快照缓存 ───────────────────────────────────────────────────────────────

def test_snapshot_cache_ttl_and_new_kline_invalidation():
    highs, lows, closes = _oscillating_series()
    klines = _klines_from_series(highs, lows, closes)
    kline_cache = {"SUI-USDT-SWAP_1H": klines}
    cache = {}
    first = get_range_snapshot(kline_cache, {}, "SUI-USDT-SWAP", cache)
    second = get_range_snapshot(kline_cache, {}, "SUI-USDT-SWAP", cache)
    assert first is not None and first is second  # 命中缓存
    klines.append({"timestamp": 999 * 3600000, "high": "100.2", "low": "99.8", "close": "100.0"})
    third = get_range_snapshot(kline_cache, {}, "SUI-USDT-SWAP", cache)
    assert third is not None and third is not first  # 新 K 线时间戳 → 重算
    assert get_range_snapshot({}, {}, "SUI-USDT-SWAP", {}) is None


# ── 引擎与 AGI 透传 ────────────────────────────────────────────────────────

def test_engine_symbol_regime_attaches_range_snapshot():
    eng = MarketRegimeEngine({"market_regime": {"watched_symbols": ["BTC-USDT-SWAP"]}})
    highs, lows, closes = _oscillating_series()
    eng._kline_cache["BTC-USDT-SWAP_1H"] = _klines_from_series(highs, lows, closes)
    eng._symbol_trend_detail["BTC-USDT-SWAP"] = {"adx": 16.0}
    eng._symbol_regimes["BTC-USDT-SWAP"] = {
        "regime": "range_bound", "strength": 0.4, "confidence": 0.56,
        "factor_scores": {"volatility": 0.02, "momentum": 0.0, "trend": 0.0},
    }
    data = eng.get_symbol_regime("BTC-USDT-SWAP", include_fusion=False)
    assert data["regime"] == "range_bound"
    assert data["range_quality"] >= 0.85
    assert "range_metrics" in data and "touch_count" in data["range_metrics"]


def test_fused_regime_data_passes_range_quality():
    class _Engine:
        def get_symbol_regime(self, symbol):
            return {"regime": "range_bound", "confidence": 0.56, "trend_strength": 0.1,
                    "strength": 0.4, "volatility": 0.02, "range_quality": 0.72}

        def get_symbol_trend_detail(self, symbol):
            return {"adx": 16.0, "adx_strength": 0.2, "direction": 0.0, "di_dir": 0.0}

    agent = SimpleNamespace(_regime_engine=_Engine(),
                            _map_engine_regime_to_local=lambda regime, strength: "RANGE")
    fused = fused_regime_data(agent, "BTC-USDT-SWAP")
    assert fused is not None
    assert fused["range_quality"] == 0.72
    assert fused["regime_str"] == "range_bound"


# ── 震荡策略消费 ───────────────────────────────────────────────────────────

def _make_strategy(regime_quality=None):
    s = object.__new__(OscillationHarvestStrategy)
    s._min_band_width_pct = 0.003
    s._min_band_touch_count = 2
    s._support_band_pct = 0.01
    s._mid_tp_ratio = 1.0
    s._rsi_period = 14
    s._rsi_oversold = 30.0
    s._rsi_overbought = 70.0
    s._atr_sl_mult = 1.5
    s._max_stop_loss_pct = 0.02
    s._use_bollinger_confirm = True
    s._boll_period = 20
    s._boll_std_mult = 2.0
    s._lookback_bars = 96
    s._touch_proximity_pct = 0.0015
    s._vp_confirm_enabled = False
    s._vp_bins = 20
    s._vp_hvn_ratio = 1.2
    s._min_range_quality = 0.45
    s._exit_range_quality = 0.25
    s._safe_float = lambda v, d=0.0: float(v) if v is not None else d
    s._is_range_bound = lambda symbol: True
    regime = {"confidence": 0.55}
    if regime_quality is not None:
        regime["range_quality"] = regime_quality
    s._get_symbol_regime = lambda symbol: regime
    s._compute_support_resistance = lambda highs, lows, volumes=None: {
        "support": 85.0, "resistance": 100.0, "mid": 92.5,
        "range_pct": 0.16, "touch_count": 3,
    }
    return s


def _declining_bars():
    n = 50
    closes = np.zeros(n)
    closes[:35] = 100.0
    closes[35:] = 100.0 - np.arange(15) * 1.2
    return closes, closes + 0.3, closes - 0.3


def test_evaluate_blocks_low_range_quality():
    s = _make_strategy(regime_quality=0.20)
    closes, highs, lows = _declining_bars()
    result = s._evaluate("BTC-USDT-SWAP", closes, highs, lows)
    assert result["signal"] is None
    assert result["reason"].startswith("low_range_quality(")
    assert result["range_quality"] == pytest.approx(0.20)


def test_evaluate_confidence_boosted_by_range_quality():
    closes, highs, lows = _declining_bars()
    base = _make_strategy(regime_quality=None)._evaluate("BTC-USDT-SWAP", closes, highs, lows)
    good = _make_strategy(regime_quality=0.90)._evaluate("BTC-USDT-SWAP", closes, highs, lows)
    assert base["signal"] == "long" and good["signal"] == "long"
    assert good["confidence"] == pytest.approx(min(0.85, base["confidence"] + 0.04), abs=1e-6)


@pytest.mark.asyncio
async def test_manage_positions_exits_on_range_quality_collapse():
    s = _make_strategy(regime_quality=0.10)
    s._position_state = {"BTC-USDT-SWAP": {
        "status": "open", "direction": "long", "current_quantity": 1.0, "entry_price": 100.0}}
    closes, highs, lows = _declining_bars()
    klines = [{} for _ in range(150)]
    s._fetch_klines = lambda symbol, limit=0: _async_value(klines)
    s._klines_to_arrays = lambda kl: (None, highs, lows, closes, None)
    s._evaluate = lambda symbol, c, h, l, v=None: {
        "signal": None, "reason": "low_range_quality(0.10)", "range_quality": 0.10}
    exits, metrics = [], []
    s._publish_exit_signal = lambda *a, **kw: exits.append(kw.get("reason"))
    s._record_exit_metrics = lambda *a: metrics.append(a)
    await s._manage_positions()
    assert exits == ["range_quality_exit"]
    assert len(metrics) == 1

    # 质量未跌破 exit 阈值（0.35 > 0.25）→ 不离场
    s2 = _make_strategy(regime_quality=0.35)
    s2._position_state = {"BTC-USDT-SWAP": {
        "status": "open", "direction": "long", "current_quantity": 1.0, "entry_price": 100.0}}
    s2._fetch_klines = lambda symbol, limit=0: _async_value(klines)
    s2._klines_to_arrays = lambda kl: (None, highs, lows, closes, None)
    s2._evaluate = lambda symbol, c, h, l, v=None: {
        "signal": None, "reason": "low_range_quality(0.35)", "range_quality": 0.35}
    exits2 = []
    s2._publish_exit_signal = lambda *a, **kw: exits2.append(kw.get("reason"))
    s2._record_exit_metrics = lambda *a: None
    await s2._manage_positions()
    assert exits2 == []


async def _async_value(value):
    return value
