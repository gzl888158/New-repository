"""r274: regime-conditional performance feedback + trend-phase strategy adjustment tests."""
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from kernel.regime_performance_feedback import (
    attribute_and_group,
    clear_regime_performance_cache,
    compute_performance_stats,
    get_regime_performance_multiplier,
    load_regime_performance,
)
from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
from core.intelligent_agent import IntelligentTradingAgent as IntelligentAgent
from kernel.regime_adaptation import (
    apply_trend_phase_to_weights,
    blend_regime_fit,
    trend_phase_strategy_factor,
)
from kernel.strategy_switch_matrix import extended_target_weights, regime_fit
from risk.adaptive_controller import AdaptiveController

ROOT = Path(__file__).resolve().parents[2]


def _repo_config():
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


# ── regime-conditional performance feedback ───────────────────────

def test_compute_performance_stats_bounds_and_min_samples():
    low_sample = compute_performance_stats({("grid", "range_bound"): [1.0, 1.0]},
                                           min_samples=5, prior_weight=5, max_adjust=0.12)
    assert low_sample[("grid", "range_bound")]["multiplier"] == pytest.approx(1.0)
    good = compute_performance_stats({("ema_trend", "range_bound"): [1.0] * 12},
                                     min_samples=5, prior_weight=5, max_adjust=0.12)
    assert good[("ema_trend", "range_bound")]["multiplier"] > 1.0
    assert good[("ema_trend", "range_bound")]["multiplier"] <= 1.12
    bad = compute_performance_stats({("grid", "range_bound"): [-1.0] * 12},
                                    min_samples=5, prior_weight=5, max_adjust=0.12)
    assert bad[("grid", "range_bound")]["multiplier"] < 1.0
    assert bad[("grid", "range_bound")]["multiplier"] >= 0.88


def test_attribute_and_group_uses_symbol_then_global_fallback():
    switches = [
        ("BTC-USDT-SWAP", "regime=range_bound confidence=0.7", "2026-12-26T10:00:00"),
        ("BTC-USDT-SWAP", "regime=trend_bullish confidence=0.8", "2026-12-26T11:00:00"),
        ("ETH-USDT-SWAP", "regime=breakout confidence=0.8", "2026-12-26T10:00:00"),
    ]
    trades = [
        ("ema_trend", "BTC-USDT-SWAP", 1.0, "2026-12-26 10:30:00.000000"),
        ("ema_trend", "BTC-USDT-SWAP", -1.0, "2026-12-26 11:30:00.000000"),
        ("grid", "SOL-USDT-SWAP", 0.5, "2026-12-26 11:15:00.000000"),
    ]
    grouped = attribute_and_group(switches, trades)
    assert grouped[("ema_trend", "range_bound")] == [1.0]
    assert grouped[("ema_trend", "trend_bullish")] == [-1.0]
    # SOL has no symbol switch -> global latest before 11:15 is BTC trend_bullish
    assert grouped[("grid", "trend_bullish")] == [0.5]


def _make_db(path):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE order_attempts (event_type TEXT, symbol TEXT, reason TEXT, created_at TEXT)")
    con.execute("CREATE TABLE trade_records (strategy_name TEXT, symbol TEXT, pnl REAL, status TEXT, close_time TEXT)")
    con.executemany(
        "INSERT INTO order_attempts VALUES (?,?,?,?)",
        [("REGIME_SWITCH", "BTC-USDT-SWAP", "regime=range_bound confidence=0.8", "2026-12-26T10:00:00"),
         ("REGIME_SWITCH", "BTC-USDT-SWAP", "regime=trend_bullish confidence=0.8", "2026-12-26T11:00:00")],
    )
    con.executemany(
        "INSERT INTO trade_records VALUES (?,?,?,?,?)",
        [("grid", "BTC-USDT-SWAP", -0.1, "closed", "2026-12-26 10:30:00.000000")] * 10
        + [("ema_trend", "BTC-USDT-SWAP", 0.1, "closed", "2026-12-26 11:30:00.000000")] * 10,
    )
    con.commit()
    con.close()


def test_load_regime_performance_readonly_and_cache(tmp_path):
    clear_regime_performance_cache()
    db = tmp_path / "trading.db"
    _make_db(db)
    now = datetime(2026, 12, 27, 0, 0, 0).timestamp()
    stats = load_regime_performance(str(db), lookback_days=30, min_samples=5,
                                    prior_weight=5, max_adjust=0.12, now_ts=now)
    assert get_regime_performance_multiplier(stats, "grid", "range_bound") < 1.0
    assert get_regime_performance_multiplier(stats, "ema_trend", "trend_bullish") > 1.0
    assert get_regime_performance_multiplier(stats, "unknown_strat", "range_bound") == 1.0

    # cache hit ignores DB changes within TTL
    con = sqlite3.connect(str(db))
    con.executemany("INSERT INTO trade_records VALUES (?,?,?,?,?)",
                    [("grid", "BTC-USDT-SWAP", 1.0, "closed", "2026-12-26 10:40:00.000000")] * 20)
    con.commit()
    con.close()
    cached = load_regime_performance(str(db), lookback_days=30, min_samples=5,
                                     prior_weight=5, max_adjust=0.12, now_ts=now + 10)
    assert cached[("grid", "range_bound")]["n"] == 10
    clear_regime_performance_cache()
    fresh = load_regime_performance(str(db), lookback_days=30, min_samples=5,
                                    prior_weight=5, max_adjust=0.12, now_ts=now + 10)
    assert fresh[("grid", "range_bound")]["n"] == 30
    clear_regime_performance_cache()


def test_load_regime_performance_missing_db_fail_open(tmp_path):
    clear_regime_performance_cache()
    assert load_regime_performance(str(tmp_path / "nope.db"), now_ts=1000.0) == {}


# ── AdaptiveController feedback integration ───────────────────────

def _ctrl(regime_info, adjustment):
    ctrl = AdaptiveController.__new__(AdaptiveController)
    ctrl._regime_confidence_gate = 0.5
    ctrl._base_allocations = {
        "grid": 0.30, "trend": 0.20, "ema_trend": 0.25,
        "oscillation_harvest": 0.15, "donchian_breakout": 0.10,
    }
    ctrl._regime_engine = type("Engine", (), {
        "get_position_adjustment": lambda self: dict(adjustment),
        "get_regime": lambda self: dict(regime_info),
    })()
    return ctrl


def test_controller_feedback_disabled_by_default():
    adj = {"overall": 1.0, "grid": 0.9, "trend": 0.8, "ema_trend": 0.8,
           "oscillation_harvest": 0.8, "donchian_breakout": 0.8}
    expected_ema = blend_regime_fit(0.8, regime_fit("ema_trend", "range_bound"), 0.9, 0.5)
    scores = _ctrl({"regime": "range_bound", "confidence": 0.9}, adj)._calculate_regime_scores()
    assert scores["grid"] == pytest.approx(1.0)  # 0.9 + 0.2
    assert scores["ema_trend"] == pytest.approx(expected_ema)


def test_controller_applies_regime_performance_multiplier():
    adj = {"overall": 1.0, "grid": 0.9, "trend": 0.8, "ema_trend": 0.8,
           "oscillation_harvest": 0.8, "donchian_breakout": 0.8}
    ctrl = _ctrl({"regime": "range_bound", "confidence": 0.9}, adj)
    ctrl.config = {"adaptive_strategy": {"regime_performance_feedback_enabled": True}}
    stats = {("grid", "range_bound"): {"multiplier": 0.85},
             ("ema_trend", "range_bound"): {"multiplier": 1.1}}
    ctrl._regime_performance_provider = lambda: stats
    expected_ema = blend_regime_fit(0.8, regime_fit("ema_trend", "range_bound"), 0.9, 0.5)
    scores = ctrl._calculate_regime_scores()
    assert scores["grid"] == pytest.approx(1.0 * 0.85)
    assert scores["ema_trend"] == pytest.approx(expected_ema * 1.1)


def test_controller_feedback_skips_emergency():
    adj = {"overall": 0.5, "grid": 0.3, "ema_trend": 0.25,
           "oscillation_harvest": 0.25, "donchian_breakout": 0.25}
    ctrl = _ctrl({"regime": "extreme_volatility", "confidence": 0.9}, adj)
    ctrl.config = {"adaptive_strategy": {"regime_performance_feedback_enabled": True}}
    ctrl._regime_performance_provider = lambda: {("ema_trend", "extreme_volatility"): {"multiplier": 1.12}}
    scores = ctrl._calculate_regime_scores()
    assert scores["ema_trend"] == pytest.approx(0.25)


# ── trend phase consumption ───────────────────────────────────────

def test_trend_phase_strategy_factor_pure():
    assert trend_phase_strategy_factor("ema_trend", "exhausting", "trend_bullish") == pytest.approx(0.70)
    assert trend_phase_strategy_factor("grid", "exhausting", "trend_bullish") == pytest.approx(1.10)
    assert trend_phase_strategy_factor("ema_trend", "accelerating", "trend_bullish") == pytest.approx(1.15)
    assert trend_phase_strategy_factor("ema_trend", "exhausting", "range_bound") == pytest.approx(1.0)
    assert trend_phase_strategy_factor("ema_trend", "", "trend_bullish") == pytest.approx(1.0)
    w = apply_trend_phase_to_weights({"ema_trend": 0.2, "grid": 0.1}, "exhausting", "trend_bullish")
    assert w["ema_trend"] == pytest.approx(0.14)
    assert w["grid"] == pytest.approx(0.11)


def test_extended_target_weights_phase_adjustment():
    enabled = {"ema_trend", "donchian_breakout", "oscillation_harvest"}
    stable = extended_target_weights("trend_bullish", 0.5, enabled)
    exhaust = extended_target_weights("trend_bullish", 0.5, enabled, trend_phase="exhausting")
    assert exhaust["weights"]["ema_trend"] == pytest.approx(stable["weights"]["ema_trend"] * 0.70)
    assert exhaust["weights"]["donchian_breakout"] == pytest.approx(
        stable["weights"]["donchian_breakout"] * 0.70)
    accel = extended_target_weights("trend_bullish", 0.5, enabled, trend_phase="accelerating")
    assert accel["weights"]["ema_trend"] == pytest.approx(stable["weights"]["ema_trend"] * 1.15)


def test_p32_target_weights_apply_trend_phase():
    agent = IntelligentAgent.__new__(IntelligentAgent)
    agent._config = {}
    active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
    target = agent._select_regime_target_weights(
        "BTC-USDT-SWAP", "trend_bullish", 0.5,
        {"trend_strength": 0.5, "trend_phase": "exhausting"}, active)
    assert target["trend"] == pytest.approx(0.55 * 0.70)
    assert target["grid"] == pytest.approx(0.15 * 1.10)


def test_focus_sorting_uses_trend_phase():
    cfg = {
        "focused_allocation": {
            "enabled": True, "focus_strategy": "auto", "focus_symbol": "auto",
            "single_position": True, "focus_switch_unproductive_sec": 0.0,
            "strategy_priority": ["grid", "ema_trend"],
        },
        "currencies": {"tier1_symbols": ["BTC-USDT-SWAP"]},
        "strategies": {"grid": {"enabled": True}, "ema_trend": {"enabled": True}},
        "trading": {"total_capital": 241.0},
    }
    alloc = CapitalAdaptiveAllocator(cfg, account_manager=None)
    alloc.set_focus_regime_provider(
        lambda: {"regime": "trend_bullish", "confidence": 0.8, "trend_phase": "stable"})
    assert alloc._enabled_strategies()[0] == "ema_trend"
    alloc.set_focus_regime_provider(
        lambda: {"regime": "trend_bullish", "confidence": 0.8, "trend_phase": "exhausting"})
    assert alloc._enabled_strategies()[0] == "grid"


def test_controller_phase_adjusts_scores():
    adj = {"overall": 1.0, "grid": 0.5, "trend": 0.8, "ema_trend": 0.8,
           "oscillation_harvest": 0.8, "donchian_breakout": 0.8}
    stable = _ctrl({"regime": "trend_bullish", "confidence": 0.9,
                    "trend_phase": "stable"}, adj)._calculate_regime_scores()
    exhaust = _ctrl({"regime": "trend_bullish", "confidence": 0.9,
                     "trend_phase": "exhausting"}, adj)._calculate_regime_scores()
    assert exhaust["trend"] < stable["trend"]
    assert exhaust["ema_trend"] < stable["ema_trend"]
    assert exhaust["grid"] > stable["grid"]


# ── config pins ───────────────────────────────────────────────────

def test_r274_config_pins():
    cfg = _repo_config()
    ac = cfg["adaptive_strategy"]
    assert ac["regime_performance_feedback_enabled"] is True
    assert ac["regime_performance_min_samples"] == 8
    assert ac["regime_performance_max_adjust"] == 0.12
    assert ac["regime_performance_cache_ttl_sec"] == 300
