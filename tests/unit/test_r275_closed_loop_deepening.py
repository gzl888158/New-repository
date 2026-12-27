"""r275: closed-loop deepening tests — feedback across P32/focus + audit snapshot."""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
from core.intelligent_agent import IntelligentTradingAgent as IntelligentAgent
from kernel.regime_performance_feedback import (
    apply_feedback_to_weights,
    clear_regime_performance_cache,
    feedback_multiplier_map,
    load_regime_performance,
    make_regime_performance_provider,
    resolve_feedback_stats,
)

ROOT = Path(__file__).resolve().parents[2]


def _repo_config():
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


def _make_db(path):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE order_attempts (event_type TEXT, symbol TEXT, reason TEXT, created_at TEXT)")
    con.execute("CREATE TABLE trade_records (strategy_name TEXT, symbol TEXT, pnl REAL, status TEXT, close_time TEXT)")
    con.execute("INSERT INTO order_attempts VALUES (?,?,?,?)",
                ("REGIME_SWITCH", "BTC-USDT-SWAP", "regime=range_bound confidence=0.8", "2026-12-26T10:00:00"))
    con.executemany(
        "INSERT INTO trade_records VALUES (?,?,?,?,?)",
        [("grid", "BTC-USDT-SWAP", -0.1, "closed", "2026-12-26 10:30:00.000000")] * 10
        + [("ema_trend", "BTC-USDT-SWAP", 0.1, "closed", "2026-12-26 10:40:00.000000")] * 10,
    )
    con.commit()
    con.close()


def test_apply_feedback_pure_helpers():
    stats = {("grid", "range_bound"): {"multiplier": 0.9},
             ("ema_trend", "range_bound"): {"multiplier": 1.1}}
    m = feedback_multiplier_map(stats, ["grid", "ema_trend", "other"], "range_bound")
    assert m == {"grid": 0.9, "ema_trend": 1.1, "other": 1.0}
    w = apply_feedback_to_weights({"grid": 0.2, "ema_trend": 0.1, "other": 0.3}, stats, "range_bound")
    assert w["grid"] == pytest.approx(0.18)
    assert w["ema_trend"] == pytest.approx(0.11)
    assert w["other"] == pytest.approx(0.3)


def test_load_writes_closed_loop_snapshot(tmp_path):
    clear_regime_performance_cache()
    db = tmp_path / "trading.db"
    snap = tmp_path / "feedback.json"
    _make_db(db)
    now = datetime(2026, 12, 27, 0, 0, 0).timestamp()
    stats = load_regime_performance(str(db), min_samples=5, prior_weight=5,
                                    now_ts=now, snapshot_path=str(snap))
    assert stats
    data = json.loads(snap.read_text(encoding="utf-8"))
    assert data["count"] == len(stats)
    assert data["lookback_days"] == 30
    assert "grid|range_bound" in data["entries"]
    assert data["entries"]["grid|range_bound"]["multiplier"] < 1.0
    clear_regime_performance_cache()


def test_resolve_feedback_stats_provider_precedence_and_disabled(tmp_path):
    db = tmp_path / "trading.db"
    snap = tmp_path / "feedback.json"
    _make_db(db)
    clear_regime_performance_cache()
    cfg = {"regime_performance_feedback_enabled": True,
           "regime_performance_db": str(db), "regime_performance_min_samples": 5,
           "regime_performance_prior_weight": 5, "regime_performance_snapshot_path": str(snap)}
    assert resolve_feedback_stats(None, {"regime_performance_feedback_enabled": False}) == {}
    auto = resolve_feedback_stats(None, cfg)
    assert ("grid", "range_bound") in auto
    assert snap.exists()
    provider = lambda: {("grid", "range_bound"): {"multiplier": 0.5}}
    assert resolve_feedback_stats(provider, cfg) == {("grid", "range_bound"): {"multiplier": 0.5}}
    clear_regime_performance_cache()


def test_make_provider_uses_config(tmp_path):
    db = tmp_path / "trading.db"
    snap = tmp_path / "feedback.json"
    _make_db(db)
    clear_regime_performance_cache()
    provider = make_regime_performance_provider({
        "regime_performance_db": str(db), "regime_performance_min_samples": 5,
        "regime_performance_prior_weight": 5, "regime_performance_snapshot_path": str(snap),
    })
    stats = provider()
    assert ("ema_trend", "range_bound") in stats
    assert snap.exists()
    clear_regime_performance_cache()


def test_p32_target_weights_apply_performance_feedback():
    agent = IntelligentAgent.__new__(IntelligentAgent)
    agent._config = {}
    active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
    baseline = agent._select_regime_target_weights(
        "BTC-USDT-SWAP", "trend_bullish", 0.5, {"trend_strength": 0.5}, active)
    agent._config = {"adaptive_strategy": {"regime_performance_feedback_enabled": True}}
    agent._regime_performance_provider = lambda: {
        ("grid", "trend_bullish"): {"multiplier": 0.9},
        ("trend", "trend_bullish"): {"multiplier": 1.12},
    }
    active2 = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
    target = agent._select_regime_target_weights(
        "BTC-USDT-SWAP", "trend_bullish", 0.5, {"trend_strength": 0.5}, active2)
    assert target["grid"] == pytest.approx(baseline["grid"] * 0.9)
    assert target["trend"] == pytest.approx(baseline["trend"] * 1.12)
    assert target["scalping"] == pytest.approx(baseline["scalping"])


def test_p32_feedback_skips_emergency_and_disabled():
    agent = IntelligentAgent.__new__(IntelligentAgent)
    agent._config = {}
    agent._log_emergency_switch = lambda *a, **k: None
    active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
    baseline_emer = agent._select_regime_target_weights(
        "BTC-USDT-SWAP", "high_volatility", 0.0, {"trend_strength": 0.0}, active)
    agent._config = {"adaptive_strategy": {"regime_performance_feedback_enabled": True}}
    agent._regime_performance_provider = lambda: {("grid", "extreme_volatility"): {"multiplier": 0.5}}
    active2 = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
    emer = agent._select_regime_target_weights(
        "BTC-USDT-SWAP", "high_volatility", 0.0, {"trend_strength": 0.0}, active2)
    assert emer == baseline_emer
    active3 = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
    normal = agent._select_regime_target_weights(
        "BTC-USDT-SWAP", "range_bound", 0.0, {"trend_strength": 0.0}, active3)
    assert normal["grid"] == pytest.approx(0.50)  # extreme key doesn't affect range_bound


def test_focus_sorting_uses_performance_provider():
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
        lambda: {"regime": "range_bound", "confidence": 0.8, "trend_phase": "stable"})
    assert alloc._enabled_strategies()[0] == "grid"
    alloc.set_regime_performance_provider(
        lambda: {("grid", "range_bound"): {"multiplier": 0.5},
                 ("ema_trend", "range_bound"): {"multiplier": 1.1}})
    assert alloc._enabled_strategies()[0] == "ema_trend"
    alloc.set_regime_performance_provider(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert alloc._enabled_strategies()[0] == "grid"  # provider failure fail-open


def test_r275_config_pins():
    cfg = _repo_config()
    ac = cfg["adaptive_strategy"]
    assert ac["regime_performance_snapshot_path"] == "data/regime_performance_feedback.json"
