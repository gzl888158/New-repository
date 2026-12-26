"""r262 震荡市深化：AGI 策略活动感知 / 震荡过滤自适应 / 冷启动进攻 / 感知-决策策略选择。"""
import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
from orchestration.quant_agi_orchestrator._range_strategy import (
    apply_range_bound_selection,
    build_strategy_activity,
    select_cold_start_candidates,
)
from strategies._oscillation_filter_adaptive import OscillationFilterAdapter
from strategies.oscillation_harvest_strategy import OscillationHarvestStrategy


# ── 过滤自适应适配器 ─────────────────────────────────────────────

def test_filter_adapter_neutral_below_min_samples():
    adapter = OscillationFilterAdapter(min_samples=20)
    for _ in range(19):
        adapter.record("range_untested")
    eff = adapter.effective_params(2, 0.0015)
    assert eff["mode"] == "neutral"
    assert eff["min_band_touch_count"] == 2
    assert eff["touch_proximity_pct"] == pytest.approx(0.0015)
    assert eff["samples"] == 19


def test_filter_adapter_relax_touch_and_ignores_trend_noise():
    adapter = OscillationFilterAdapter(min_samples=20, relax_ratio=0.6)
    for _ in range(100):
        adapter.record("higher_tf_trending")
    for _ in range(20):
        adapter.record("range_untested(touches=1)")
    eff = adapter.effective_params(2, 0.0015)
    assert eff["mode"] == "relax_touch"
    assert eff["min_band_touch_count"] == 1
    assert eff["touch_proximity_pct"] == pytest.approx(0.00225)
    assert eff["samples"] == 20
    assert eff["range_untested_ratio"] == pytest.approx(1.0)


def test_filter_adapter_proximity_capped():
    adapter = OscillationFilterAdapter(min_samples=20, proximity_mult=5.0, proximity_cap=0.004)
    for _ in range(20):
        adapter.record("range_untested")
    eff = adapter.effective_params(2, 0.0015)
    assert eff["touch_proximity_pct"] == pytest.approx(0.004)


def test_filter_adapter_tight_range_quality_no_relax():
    adapter = OscillationFilterAdapter(min_samples=20, relax_ratio=0.6)
    for _ in range(15):
        adapter.record("low_range_quality")
    for _ in range(5):
        adapter.record("range_untested")
    eff = adapter.effective_params(2, 0.0015)
    assert eff["mode"] == "tight_range_quality"
    assert eff["min_band_touch_count"] == 2
    assert eff["touch_proximity_pct"] == pytest.approx(0.0015)
    snap = adapter.snapshot()
    assert snap["samples"] == 20
    assert snap["low_range_quality_ratio"] == pytest.approx(0.75)


def test_filter_adapter_ignores_non_eval_reasons():
    adapter = OscillationFilterAdapter(min_samples=20)
    for reason in ("higher_tf_trending", "position_exists", "cooldown", "low_confidence"):
        adapter.record(reason)
    assert adapter.snapshot()["samples"] == 0


# ── 震荡策略集成（自适应触及参数 / 区间质量 EMA / health） ──────────

def _make_eval_target(adapter=None):
    s = object.__new__(OscillationHarvestStrategy)
    s._strategy_name = "oscillation_harvest"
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
    s._range_quality_ema = None
    s._last_range_quality = None
    s._safe_float = lambda v, d=0.0: float(v) if v is not None else d
    s._is_range_bound = lambda symbol: True
    s._get_symbol_regime = lambda symbol: {"confidence": 0.5, "range_quality": 0.6}
    if adapter is not None:
        s._filter_adapter = adapter
    return s


def _sr_with_touch(touch_count=1):
    def _sr(highs, lows, volumes=None, touch_proximity_pct=None):
        return {
            "support": 85.0, "resistance": 100.0, "mid": 92.5,
            "range_pct": 0.16, "touch_count": touch_count,
            "vp_confirmed": True,
        }
    return _sr


def _oversold_closes():
    n = 50
    closes = np.zeros(n)
    closes[:35] = 100.0
    closes[35:] = 100.0 - np.arange(15) * 1.2
    highs = closes + 0.3
    lows = closes - 0.3
    return closes, highs, lows


def test_strategy_relaxed_touch_allows_verified_entry_and_tracks_rq():
    adapter = OscillationFilterAdapter(min_samples=20)
    for _ in range(20):
        adapter.record("range_untested")
    s = _make_eval_target(adapter=adapter)
    captured = {}

    def _sr(highs, lows, volumes=None, touch_proximity_pct=None):
        captured["prox"] = touch_proximity_pct
        return _sr_with_touch(1)(highs, lows, volumes)

    s._compute_support_resistance = _sr
    closes, highs, lows = _oversold_closes()
    result = s._evaluate("ARB-USDT-SWAP", closes, highs, lows)
    assert captured["prox"] == pytest.approx(0.00225)
    assert result is not None
    assert result["signal"] == "long"
    assert result["boll_only"] is False  # touch_count=1 在自适应 min_touch=1 下已验证
    assert s._range_quality_ema == pytest.approx(0.6)
    assert s._last_range_quality == pytest.approx(0.6)


def test_strategy_static_touch_falls_back_to_bollinger():
    s = _make_eval_target(adapter=OscillationFilterAdapter(min_samples=20))
    captured = {}

    def _sr(highs, lows, volumes=None, touch_proximity_pct=None):
        captured["prox"] = touch_proximity_pct
        return _sr_with_touch(1)(highs, lows, volumes)

    s._compute_support_resistance = _sr
    closes, highs, lows = _oversold_closes()
    result = s._evaluate("ARB-USDT-SWAP", closes, highs, lows)
    assert captured.get("prox") is None  # 参数未变化 → 沿用原 3 参调用路径
    # 静态 min_touch=2 未验证 → 布林带兜底（boll_only=True）
    assert result is not None
    assert result["signal"] == "long"
    assert result["boll_only"] is True


def test_strategy_range_quality_ema_update():
    s = _make_eval_target()
    s._compute_support_resistance = _sr_with_touch(2)
    closes, highs, lows = _oversold_closes()
    s._evaluate("ARB-USDT-SWAP", closes, highs, lows)
    assert s._range_quality_ema == pytest.approx(0.6)
    s._get_symbol_regime = lambda symbol: {"confidence": 0.5, "range_quality": 0.8}
    s._evaluate("ARB-USDT-SWAP", closes, highs, lows)
    assert s._range_quality_ema == pytest.approx(0.3 * 0.8 + 0.7 * 0.6)
    assert s._last_range_quality == pytest.approx(0.8)


def test_strategy_record_filter_records_adapter_and_stats():
    s = object.__new__(OscillationHarvestStrategy)
    s._strategy_name = "oscillation_harvest"
    s._filter_stats = {}
    s._filter_adapter = OscillationFilterAdapter(min_samples=20)
    s._increment_metric = lambda *a, **k: None
    s._record_filter("BTC-USDT-SWAP", "higher_tf_trending")
    assert s._filter_stats["higher_tf_trending"] == 1
    assert s._filter_adapter.snapshot()["samples"] == 0
    s._record_filter("ARB-USDT-SWAP", "range_untested(touches=1)")
    assert s._filter_stats["range_untested(touches=1)"] == 1
    assert s._filter_adapter.snapshot()["samples"] == 1


# ── 感知：策略活动 + 震荡策略排序选择 ────────────────────────────

def _fake_activity_host(enabled=None, range_strategies=None):
    host = SimpleNamespace(
        _offensive_range_bound_strategies=set(range_strategies or {"grid", "oscillation_harvest"}),
        _offensive_quality_score_enabled=True,
        _offense_quality_score=lambda c: 0.7,
        _strategy_health_provider=lambda: {
            "oscillation_harvest": {
                "enabled": True,
                "filter_stats": {"range_untested": 30, "higher_tf_trending": 100},
                "range_quality_avg": 0.55,
                "adaptive_filter": {"mode": "relax_touch", "samples": 30},
                "range_positions": 0,
            },
            "grid": {
                "enabled": True,
                "filter_stats": {},
                "range_quality_avg": None,
            },
        },
    )
    if enabled is not None:
        host._deployable_strategy_names_provider = lambda: list(enabled)
    return host


def _activity_perception():
    return {
        "contribution": {
            "strategies": {
                "grid": {"health_grade": "A", "health_score": 90.0, "total_pnl": 12.0},
                "ema_trend": {"health_grade": "B", "health_score": 70.0},
            }
        }
    }


def test_build_strategy_activity_collects_runtime_fields_and_ranks():
    host = _fake_activity_host(enabled=["grid", "oscillation_harvest", "ema_trend"])
    activity = build_strategy_activity(host, _activity_perception())
    strategies = activity["strategies"]
    assert set(strategies) == {"grid", "oscillation_harvest", "ema_trend"}
    osc = strategies["oscillation_harvest"]
    assert osc["enabled"] is True
    assert osc["range_bound"] is True
    assert osc["has_open_position"] is False
    assert osc["filter_total"] == 130
    assert osc["evaluation_samples"] == 30
    assert osc["range_quality_avg"] == pytest.approx(0.55)
    assert osc["adaptive_filter"]["mode"] == "relax_touch"
    assert osc["in_contribution"] is False
    assert strategies["ema_trend"]["range_bound"] is False
    rb = activity["range_bound"]
    names = [c["name"] for c in rb["candidates"]]
    assert names == ["grid", "oscillation_harvest"]
    # grid: 0.7 + 0 - 0.10 = 0.60；oscillation: 0.5 + 0.02 + 0.05 = 0.57
    assert rb["candidates"][0]["score"] == pytest.approx(0.60)
    assert rb["candidates"][1]["score"] == pytest.approx(0.57)
    assert rb["candidates"][1]["cold_start"] is True
    assert rb["selected"] == "grid"
    assert "震荡策略选择 grid" in rb["reason"]


def test_build_strategy_activity_selects_cold_start_when_better():
    host = _fake_activity_host(enabled=["grid", "oscillation_harvest"])
    perception = {"contribution": {"strategies": {"grid": {"health_grade": "C"}}}}
    # grid 贡献质量分 0.7 + 无评估样本(-0.10)=0.60；让 grid 无评估且质量分更低
    host._offense_quality_score = lambda c: 0.4
    activity = build_strategy_activity(host, perception)
    rb = activity["range_bound"]
    # grid: 0.4 - 0.10 = 0.30；oscillation: 0.57 → 选中冷启动震荡策略
    assert rb["selected"] == "oscillation_harvest"
    assert rb["candidates"][0]["name"] == "oscillation_harvest"
    assert rb["candidates"][0]["cold_start"] is True


def test_build_strategy_activity_empty_enabled_provider_is_authoritative():
    host = _fake_activity_host(enabled=[])
    activity = build_strategy_activity(host, _activity_perception())
    assert activity["strategies"]["oscillation_harvest"]["enabled"] is False
    cand = activity["range_bound"]["candidates"]
    osc = [c for c in cand if c["name"] == "oscillation_harvest"][0]
    assert osc["enabled"] is False


# ── 冷启动候选选择门控 ─────────────────────────────────────────

def _cold_host(**overrides):
    attrs = dict(
        _offensive_range_bound_strategies={"oscillation_harvest"},
        _offensive_range_bound_cold_start_enabled=True,
        _offensive_range_bound_cold_start_min_range_quality=0.5,
        _offensive_range_bound_cold_start_min_evaluations=10,
    )
    attrs.update(overrides)
    return SimpleNamespace(**attrs)


def _cold_candidate(name="oscillation_harvest", **overrides):
    cand = {
        "name": name,
        "score": 0.57,
        "cold_start": True,
        "enabled": True,
        "in_contribution": False,
        "range_quality_avg": 0.55,
        "evaluation_samples": 30,
    }
    cand.update(overrides)
    return cand


def _cold_perception(candidates):
    return {"strategy_activity": {"range_bound": {"candidates": candidates, "selected": None, "reason": ""}}}


def test_select_cold_start_picks_qualified_candidate():
    host = _cold_host()
    quality_scores = {}
    picked = select_cold_start_candidates(
        host, _cold_perception([_cold_candidate()]), [], quality_scores, limit=1)
    assert picked == ["oscillation_harvest"]
    assert quality_scores["oscillation_harvest"] == pytest.approx(0.57)


def test_select_cold_start_gates():
    host = _cold_host()
    # 关闭开关
    assert select_cold_start_candidates(
        _cold_host(_offensive_range_bound_cold_start_enabled=False),
        _cold_perception([_cold_candidate()]), [], {}, limit=1) == []
    # 样本不足
    assert select_cold_start_candidates(
        host, _cold_perception([_cold_candidate(evaluation_samples=5)]), [], {}, limit=1) == []
    # 区间质量不足
    assert select_cold_start_candidates(
        host, _cold_perception([_cold_candidate(range_quality_avg=0.4)]), [], {}, limit=1) == []
    # 分数不足
    assert select_cold_start_candidates(
        host, _cold_perception([_cold_candidate(score=0.4)]), [], {}, limit=1) == []
    # 未启用 / 非震荡集合
    assert select_cold_start_candidates(
        host, _cold_perception([_cold_candidate(enabled=False)]), [], {}, limit=1) == []
    assert select_cold_start_candidates(
        host, _cold_perception([_cold_candidate(name="grid")]), [], {}, limit=1) == []


def test_select_cold_start_no_displacement_and_limit():
    host = _cold_host(_offensive_range_bound_strategies={"oscillation_harvest", "grid"})
    cands = [
        _cold_candidate("oscillation_harvest", score=0.6),
        _cold_candidate("grid", score=0.5),
    ]
    # 真实健康候选已占位：不挤占、不重复
    assert select_cold_start_candidates(
        host, _cold_perception(cands), ["oscillation_harvest"], {}, limit=1) == ["grid"]
    # limit=1 只补一个（按候选顺序）
    quality_scores = {}
    picked = select_cold_start_candidates(
        host, _cold_perception(cands), [], quality_scores, limit=1)
    assert picked == ["oscillation_harvest"]
    assert list(quality_scores) == ["oscillation_harvest"]
    # limit<=0
    assert select_cold_start_candidates(
        host, _cold_perception(cands), [], {}, limit=0) == []


# ── 感知→决策：震荡策略选择带入决策 ─────────────────────────────

def test_apply_range_bound_selection_range_regime():
    decision = {"market_regime": "range_bound"}
    rationale = []
    perception = {"strategy_activity": {"range_bound": {
        "selected": "oscillation_harvest",
        "reason": "震荡策略选择 oscillation_harvest(score=0.57,冷启动=是,评估样本=30)",
        "candidates": [_cold_candidate(), _cold_candidate("grid", score=0.5)],
    }}}
    apply_range_bound_selection(decision, perception, rationale)
    sel = decision["range_bound_selection"]
    assert sel["selected"] == "oscillation_harvest"
    assert len(sel["candidates"]) == 2
    assert any("震荡市策略选择: oscillation_harvest" in line for line in rationale)


def test_apply_range_bound_selection_trend_no_rationale_and_missing_noop():
    decision = {"market_regime": "trend_bullish"}
    rationale = []
    perception = {"strategy_activity": {"range_bound": {
        "selected": "oscillation_harvest", "reason": "r", "candidates": [],
    }}}
    apply_range_bound_selection(decision, perception, rationale)
    assert decision["range_bound_selection"]["selected"] == "oscillation_harvest"
    assert rationale == []
    decision2 = {"market_regime": "range_bound"}
    rationale2 = []
    apply_range_bound_selection(decision2, {}, rationale2)
    assert "range_bound_selection" not in decision2
    assert rationale2 == []


def test_decide_carries_range_bound_selection():
    orch = QuantAGIOrchestrator(config={})
    perception = {
        "equity": 1000.0,
        "total_capital": 1000.0,
        "market_regime": {"regime": "range_bound"},
        "contribution": {"available": True, "strategies": {}},
        "strategy_activity": {"range_bound": {
            "selected": "oscillation_harvest",
            "reason": "震荡策略选择 oscillation_harvest",
            "candidates": [_cold_candidate()],
        }},
    }
    decision = asyncio.run(orch._decide(perception))
    assert decision["range_bound_selection"]["selected"] == "oscillation_harvest"
    assert any("震荡市策略选择" in line for line in decision["rationale"])


def test_perceive_includes_strategy_activity_json_safe():
    import json

    orch = QuantAGIOrchestrator(config={})
    perception = asyncio.run(orch._perceive())
    assert "strategy_activity" in perception
    activity = perception["strategy_activity"]
    assert "strategies" in activity and "range_bound" in activity
    json.dumps(perception, allow_nan=False)


# ── 震荡市进攻决策：冷启动候选 + boost 缩放 ─────────────────────

def _range_offense_orch(**overrides):
    oa = {
        "enabled": True,
        "min_regime_strength": 0.6,
        "max_drawdown_pct": 0.05,
        "boost_step": 0.05,
        "max_target": 0.4,
        "range_bound_enabled": True,
        "range_bound_min_strength": 0.3,
        "range_bound_strategies": "oscillation_harvest",
        "range_bound_boost_step": 0.03,
        "range_bound_max_target": 0.25,
        "range_bound_max_offensive_strategies": 1,
        "max_offensive_strategies": 2,
        "range_bound_buckets_enabled": True,
        "range_bound_buckets": {
            "grid": {"strategies": "oscillation_harvest", "boost_step": 0.02},
        },
        "range_bound_cold_start_enabled": True,
        "range_bound_cold_start_scale": 0.5,
        "range_bound_cold_start_min_range_quality": 0.5,
        "range_bound_cold_start_min_evaluations": 10,
        "offense_quality_score_enabled": False,
        "trend_confirmation_cycles": 0,
        "adaptive_risk": {"enabled": False},
        "streak_acceleration_enabled": False,
        "rl_feedback_enabled": False,
        "win_rate_scaling_enabled": False,
        "hard_gate_enabled": False,
        "entry_price_snapshot_enabled": False,
        "natural_hedging_enabled": False,
        "min_boost_delta": 0.0,
    }
    oa.update(overrides)
    return QuantAGIOrchestrator(config={"agi_orchestrator": {"offensive_allocation": oa}})


def _range_perception(strategies=None, candidates=None):
    return {
        "equity": 1000.0,
        "total_capital": 1000.0,
        "unrealized_pnl": 0.0,
        "used_margin": 0.0,
        "market_regime": {"regime": "range_bound", "strength": 0.5, "confidence": 0.8},
        "contribution": {"strategies": strategies or {}},
        "strategy_activity": {"range_bound": {
            "candidates": candidates if candidates is not None else [_cold_candidate()],
            "selected": "oscillation_harvest",
            "reason": "震荡策略选择 oscillation_harvest",
        }},
        "freeze_state": {},
    }


def test_offensive_range_cold_start_selected_and_scaled():
    orch = _range_offense_orch()
    alerts = orch._diagnose(_range_perception())
    opp = [a for a in alerts if a["type"] == "offensive_opportunity"]
    assert len(opp) == 1
    assert opp[0]["strategies"] == ["oscillation_harvest"]
    assert opp[0]["cold_start"] == ["oscillation_harvest"]
    assert "oscillation_harvest" in opp[0]["quality_scores"]
    assert "冷启动试探" in opp[0]["message"]

    decision = {"allocation_plan": {"strategy_allocations": {}}, "strategy_metrics": {}}
    actions = orch._offensive_allocation_actions(decision, opp)
    inc = [a for a in actions if a.get("strategy") == "oscillation_harvest"]
    assert len(inc) == 1
    # 分桶 boost 0.02 × 冷启动缩放 0.5 = 0.01
    assert inc[0]["target_allocation"] == pytest.approx(0.01)


def test_offensive_range_non_cold_start_uses_bucket_boost():
    orch = _range_offense_orch()
    alerts = [{
        "type": "offensive_opportunity", "strategies": ["oscillation_harvest"],
        "mode": "range_bound", "boost_step": 0.03, "cold_start": [], "quality_scores": {},
    }]
    decision = {"allocation_plan": {"strategy_allocations": {}}, "strategy_metrics": {}}
    actions = orch._offensive_allocation_actions(decision, alerts)
    inc = [a for a in actions if a.get("strategy") == "oscillation_harvest"]
    assert len(inc) == 1
    assert inc[0]["target_allocation"] == pytest.approx(0.02)


def test_offensive_range_real_healthy_not_displaced_by_cold_start():
    orch = _range_offense_orch(range_bound_strategies="oscillation_harvest,grid")
    orch._offensive_quality_score_enabled = False
    strategies = {"grid": {"health_grade": "A", "health_score": 90.0}}
    alerts = orch._diagnose(_range_perception(strategies=strategies))
    opp = [a for a in alerts if a["type"] == "offensive_opportunity"]
    assert len(opp) == 1
    assert opp[0]["strategies"] == ["grid"]
    assert opp[0]["cold_start"] == []
