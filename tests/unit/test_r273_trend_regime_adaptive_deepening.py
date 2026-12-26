"""r273: market-trend judgment & adaptive strategy adjustment deepening tests.

Covers:
- unified canonical regime aliases (local/detector names) across P32/focus/controller;
- ADX slope trend-phase factor (accelerating vs exhausting) in trend vote/engine;
- AdaptiveController regime confidence/staleness gating + confidence-blended fit;
- allocation-shift throttle/deadband (anti-churn);
- config pins.
"""
import math
from pathlib import Path

import pytest
import yaml

from core._agent_market_regime import fused_regime_data
from core._agent_shared import MarketRegime
from core.intelligent_agent import IntelligentTradingAgent as IntelligentAgent
from kernel.regime_adaptation import (
    apply_adx_slope_factor,
    blend_regime_fit,
    regime_info_trusted,
    trend_phase_from_slope,
)
from kernel.strategy_switch_matrix import canonical_regime, regime_fit
from risk.adaptive_controller import AdaptiveController
from services.market_regime_engine import MarketRegimeEngine

ROOT = Path(__file__).resolve().parents[2]


def _repo_config():
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


# ── canonical regime aliases ──────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("strong_trend_up", "trend_bullish"),
    ("weak_trend_up", "trend_bullish"),
    ("uptrend", "trend_bullish"),
    ("strong_trend_down", "trend_bearish"),
    ("weak_trend_down", "trend_bearish"),
    ("downtrend", "trend_bearish"),
    ("sideways", "range_bound"),
    ("rangebound", "range_bound"),
    ("high_vol", "extreme_volatility"),
    ("volatile", "extreme_volatility"),
])
def test_canonical_regime_aliases(raw, expected):
    assert canonical_regime(raw) == expected


def test_alias_regime_fit_matches_canonical():
    assert regime_fit("grid", "sideways") == regime_fit("grid", "range_bound")
    assert regime_fit("ema_trend", "strong_trend_up") == regime_fit("ema_trend", "trend_bullish")


def test_local_mapping_accepts_aliases():
    assert IntelligentAgent._map_engine_regime_to_local("sideways", 0.0) == MarketRegime.SIDEWAYS
    assert IntelligentAgent._map_engine_regime_to_local(
        "strong_trend_up", 0.0) == MarketRegime.WEAK_TREND_UP


def test_p32_target_weights_canonicalizes_emergency_alias():
    agent = IntelligentAgent.__new__(IntelligentAgent)
    agent._config = {}
    agent._log_emergency_switch = lambda *a, **k: None
    active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
    target = agent._select_regime_target_weights(
        "BTC-USDT-SWAP", "high_volatility", 0.0, {"trend_strength": 0.0}, active)
    assert active["grid"] is False and active["trend"] is False
    assert target["grid"] == pytest.approx(0.10)
    assert target["trend"] == pytest.approx(0.05)


def test_hysteresis_treats_alias_as_same_regime():
    agent = IntelligentAgent.__new__(IntelligentAgent)
    agent._regime_confirmed = {"BTC-USDT-SWAP": "trend_bullish"}
    agent._regime_proposed = {}
    agent._regime_proposed_since = {}
    agent._regime_hysteresis_sec = 180
    out = agent._apply_regime_hysteresis("BTC-USDT-SWAP", "strong_trend_up", False)
    assert out == "trend_bullish"
    assert "BTC-USDT-SWAP" not in agent._regime_proposed


def test_fused_regime_canonicalizes_and_exposes_trend_phase():
    class _Engine:
        def get_symbol_regime(self, symbol):
            return {"regime": "strong_trend_up", "confidence": 0.8,
                    "trend_strength": 0.6, "regime_source": "arbiter"}
        def get_symbol_trend_detail(self, symbol):
            return {"adx": 30.0, "adx_strength": 0.7, "direction": 0.8,
                    "adx_slope": 4.0, "trend_phase": "accelerating"}

    agent = IntelligentAgent.__new__(IntelligentAgent)
    agent._regime_engine = _Engine()
    fused = fused_regime_data(agent, "BTC-USDT-SWAP")
    assert fused is not None
    assert fused["regime_str"] == "trend_bullish"
    assert fused["adx_slope"] == pytest.approx(4.0)
    assert fused["trend_phase"] == "accelerating"
    assert fused["local_regime"] == MarketRegime.STRONG_TREND_UP


# ── ADX slope trend phase ─────────────────────────────────────────

def test_trend_phase_and_slope_factor_pure():
    assert trend_phase_from_slope(5.0) == "accelerating"
    assert trend_phase_from_slope(-5.0) == "exhausting"
    assert trend_phase_from_slope(0.2) == "stable"
    base = 0.6
    assert apply_adx_slope_factor(base, 8.0, 0.15) > base
    assert apply_adx_slope_factor(base, -8.0, 0.15) < base
    assert apply_adx_slope_factor(base, -8.0, 0.0) == pytest.approx(base)
    assert apply_adx_slope_factor(-0.6, 8.0, 0.15) <= -0.6


def _engine_with_bars(slope_weight=0.15):
    cfg = {"market_regime": {"trend_adx_slope_weight": slope_weight,
                             "trend_adx_slope_scale": 10.0}}
    eng = MarketRegimeEngine(cfg)
    eng._kline_cache["BTC-USDT-SWAP_4H"] = [
        {"close": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i} for i in range(30)
    ]
    eng._calc_timeframe_alignment = lambda symbol, direction: 1.0
    return eng


@pytest.mark.asyncio
async def test_engine_trend_score_dampens_exhausted_trend(monkeypatch):
    import services.market_regime_engine as mre

    def fake_vote(closes, highs, lows, **kwargs):
        return {"direction": 0.8, "adx": 30.0, "adx_strength": 0.8,
                "adx_slope": 0.0, "votes": {"di": 0.8, "ema": 1.0, "slope": 1.0, "structure": 1.0}}

    monkeypatch.setattr(mre, "compute_trend_vote", fake_vote)
    eng = _engine_with_bars(0.15)
    base = await eng._calculate_trend_score("BTC-USDT-SWAP")
    assert eng._symbol_trend_detail["BTC-USDT-SWAP"]["trend_phase"] == "stable"

    fake_vote_up = lambda *a, **k: {**fake_vote(*a, **k), "adx_slope": 8.0}
    monkeypatch.setattr(mre, "compute_trend_vote", fake_vote_up)
    up = await eng._calculate_trend_score("BTC-USDT-SWAP")
    assert up > base
    assert eng._symbol_trend_detail["BTC-USDT-SWAP"]["trend_phase"] == "accelerating"

    fake_vote_dn = lambda *a, **k: {**fake_vote(*a, **k), "adx_slope": -8.0}
    monkeypatch.setattr(mre, "compute_trend_vote", fake_vote_dn)
    dn = await eng._calculate_trend_score("BTC-USDT-SWAP")
    assert dn < base
    assert eng._symbol_trend_detail["BTC-USDT-SWAP"]["trend_phase"] == "exhausting"


# ── AdaptiveController gating/blending ────────────────────────────

def _ctrl(regime_info, adjustment, gate=0.5):
    ctrl = AdaptiveController.__new__(AdaptiveController)
    ctrl._regime_confidence_gate = gate
    ctrl._base_allocations = {
        "grid": 0.30, "trend": 0.20, "ema_trend": 0.25,
        "oscillation_harvest": 0.15, "donchian_breakout": 0.10,
    }
    ctrl._regime_engine = type("Engine", (), {
        "get_position_adjustment": lambda self: dict(adjustment),
        "get_regime": lambda self: dict(regime_info),
    })()
    return ctrl


def test_controller_low_confidence_or_stale_skips_regime_tilt():
    adj = {"overall": 1.0, "grid": 0.9, "trend": 0.8,
           "ema_trend": 0.8, "oscillation_harvest": 0.8, "donchian_breakout": 0.8}
    low = _ctrl({"regime": "trend_bullish", "confidence": 0.2}, adj)._calculate_regime_scores()
    assert low["grid"] == pytest.approx(0.9)
    assert low["trend"] == pytest.approx(0.8)
    assert low["ema_trend"] == pytest.approx(0.8)
    stale = _ctrl({"regime": "trend_bullish", "confidence": 0.9, "data_stale": True},
                  adj)._calculate_regime_scores()
    assert stale["grid"] == pytest.approx(0.9)
    assert stale["ema_trend"] == pytest.approx(0.8)


def test_controller_confidence_blends_engine_and_fit():
    adj = {"overall": 1.0, "grid": 0.9, "trend": 0.8,
           "ema_trend": 0.8, "oscillation_harvest": 0.8, "donchian_breakout": 0.8}
    # alias + conf 0.75 => w=(0.75-0.5)/0.5=0.5; ema: 0.8*.5 + 1.15*.5 = 0.975
    scores = _ctrl({"regime": "strong_trend_up", "confidence": 0.75},
                   adj)._calculate_regime_scores()
    assert scores["grid"] == pytest.approx(0.7)   # 0.9 - 0.2 legacy tilt
    assert scores["trend"] == pytest.approx(1.0)  # 0.8 + 0.2
    assert scores["ema_trend"] == pytest.approx(0.975)
    assert scores["donchian_breakout"] == pytest.approx(0.925)  # 0.8*.5 + 1.05*.5


def test_controller_missing_confidence_keeps_pure_fit_legacy():
    assert regime_info_trusted({"regime": "range_bound"}, 0.5) is True
    assert blend_regime_fit(1.0, 0.75, None, 0.5) == pytest.approx(0.75)


def test_map_market_regime_aliases():
    from risk.dynamic_allocator import MarketRegime as DynRegime

    ctrl = AdaptiveController.__new__(AdaptiveController)
    ctrl._regime_engine = type("Engine", (), {
        "get_regime": lambda self: {"regime": "sideways"}})()
    assert ctrl._map_market_regime() == DynRegime.RANGING
    ctrl._regime_engine = type("Engine", (), {
        "get_regime": lambda self: {"regime": "strong_trend_up"}})()
    assert ctrl._map_market_regime() == DynRegime.TRENDING_UP
    ctrl._regime_engine = type("Engine", (), {
        "get_regime": lambda self: {"regime": "volatile"}})()
    assert ctrl._map_market_regime() == DynRegime.HIGH_VOLATILITY


# ── allocation shift anti-churn ───────────────────────────────────

def _shift_ctrl(min_interval=300, min_delta=0.01):
    ctrl = AdaptiveController.__new__(AdaptiveController)
    ctrl.config = {"risk_budget": {"reallocation": {
        "max_shift_ratio": 0.15, "min_interval_sec": min_interval,
        "min_delta": min_delta, "new_strategy_grace_sec": 0,
    }}}
    ctrl._dynamic_allocations = {"grid": 0.5, "ema_trend": 0.5}
    ctrl._allocation_history = []
    ctrl._allocation_grace_until = {}
    ctrl._is_strategy_enabled = lambda s: True
    return ctrl


def test_allocation_shift_min_interval_and_force_bypass():
    ctrl = _shift_ctrl()
    ctrl._apply_allocation_shift({"grid": 0.05}, force=False)
    assert len(ctrl._allocation_history) == 1
    first = dict(ctrl._dynamic_allocations)
    ctrl._apply_allocation_shift({"grid": -0.05}, force=False)
    assert len(ctrl._allocation_history) == 1
    assert ctrl._dynamic_allocations == first
    ctrl._apply_allocation_shift({"grid": -0.05}, force=True)
    assert len(ctrl._allocation_history) == 2


def test_allocation_shift_deadband_skips_tiny_shift():
    ctrl = _shift_ctrl(min_interval=0, min_delta=0.01)
    ctrl._apply_allocation_shift({"grid": 0.005}, force=False)
    assert len(ctrl._allocation_history) == 0
    assert ctrl._dynamic_allocations == {"grid": 0.5, "ema_trend": 0.5}
    ctrl._apply_allocation_shift({"grid": 0.05}, force=False)
    assert len(ctrl._allocation_history) == 1


# ── config pins ───────────────────────────────────────────────────

def test_r273_config_pins():
    cfg = _repo_config()
    mr = cfg["market_regime"]
    assert mr["trend_adx_slope_weight"] == 0.15
    assert mr["trend_adx_slope_scale"] == 10.0
    assert cfg["adaptive_strategy"]["regime_confidence_gate"] == 0.5
    realloc = cfg["risk_budget"]["reallocation"]
    assert realloc["min_interval_sec"] == 300
    assert realloc["min_delta"] == 0.01
