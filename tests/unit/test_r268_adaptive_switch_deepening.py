"""r268: 自适应策略转换深化测试。

覆盖：
- AdaptiveController 紧急/未知 regime 不得用 regime_fit 覆盖引擎已收缩的仓位因子；
- 紧急 regime 退出立即确认（不再被 180s 滞回拖住），恢复窗口计时不被重置；
- 冷却期内仍推进 regime 滞后观察，冷却结束可直接按已确认 regime 切换；
- 聚焦策略排序对低置信/陈旧/unknown regime 不重排，regime 变化使焦点缓存立即失效；
- range_bound 新策略目标权重接入趋势萌芽 bypass（与 legacy GRID-BUZZY 同口径）。
"""
from datetime import datetime, timedelta

import pytest

from core import _agent_market as agent_market_mod
from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
from core.intelligent_agent import IntelligentTradingAgent as IntelligentAgent
from kernel.strategy_switch_matrix import (
    EXTENDED_SWITCH_STRATEGIES,
    extended_target_weights,
)
from risk.adaptive_controller import AdaptiveController


class TestAdaptiveControllerEmergencySafety:
    def _ctrl(self, regime, adjustment):
        ctrl = AdaptiveController.__new__(AdaptiveController)
        ctrl._base_allocations = {
            "grid": 0.30, "ema_trend": 0.25,
            "oscillation_harvest": 0.20, "donchian_breakout": 0.25,
        }
        ctrl._regime_engine = type("Engine", (), {
            "get_position_adjustment": lambda self: dict(adjustment),
            "get_regime": lambda self: {"regime": regime},
        })()
        return ctrl

    def test_emergency_keeps_engine_contraction_not_fit_upgrade(self):
        adj = {"overall": 0.5, "grid": 0.3,
               "ema_trend": 0.25, "donchian_breakout": 0.25, "oscillation_harvest": 0.25}
        scores = self._ctrl("extreme_volatility", adj)._calculate_regime_scores()
        assert scores["ema_trend"] == pytest.approx(0.25)
        assert scores["donchian_breakout"] == pytest.approx(0.25)
        assert scores["oscillation_harvest"] == pytest.approx(0.25)

    def test_unknown_does_not_overwrite_engine_adjustment(self):
        adj = {"overall": 0.4, "grid": 0.4,
               "ema_trend": 0.3, "donchian_breakout": 0.3, "oscillation_harvest": 0.3}
        scores = self._ctrl("unknown", adj)._calculate_regime_scores()
        assert scores["ema_trend"] == pytest.approx(0.3)
        assert scores["oscillation_harvest"] == pytest.approx(0.3)

    def test_range_bound_still_uses_fit(self):
        adj = {"overall": 1.0, "grid": 1.2,
               "ema_trend": 0.75, "donchian_breakout": 0.65, "oscillation_harvest": 1.15}
        scores = self._ctrl("range_bound", adj)._calculate_regime_scores()
        assert scores["oscillation_harvest"] == pytest.approx(1.0)
        assert scores["ema_trend"] == pytest.approx(0.75)
        assert scores["donchian_breakout"] == pytest.approx(0.65)


def _agent(symbol="BTC-USDT-SWAP", confirmed="extreme_volatility"):
    agent = IntelligentAgent.__new__(IntelligentAgent)
    agent._strategy_weights = {"grid": 0.35, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.15}
    agent._strategy_active = {"grid": False, "trend": False, "scalping": True, "arbitrage": True}
    agent._strategy_weights_by_symbol = {}
    agent._strategy_active_by_symbol = {}
    agent._last_strategy_switch_by_symbol = {}
    agent._last_strategy_switch = datetime.min
    agent._strategy_switch_cooldown = 0
    agent._emergency_exit_time_by_symbol = {}
    agent._regime_confirmed = {symbol: confirmed} if confirmed else {}
    agent._regime_proposed = {}
    agent._regime_proposed_since = {}
    agent._regime_hysteresis_sec = 180
    agent._market_snapshots = {}
    agent._log_emergency_switch = lambda *a, **k: None
    return agent


class TestEmergencyExitHysteresis:
    def test_exit_emergency_confirms_immediately(self, monkeypatch):
        class _T:
            def time(self):
                return 5000.0

        monkeypatch.setattr(agent_market_mod, "time", _T())
        agent = _agent()
        assert agent._apply_regime_hysteresis("BTC-USDT-SWAP", "trend_bullish", False) == "trend_bullish"
        assert agent._regime_confirmed["BTC-USDT-SWAP"] == "trend_bullish"
        assert "BTC-USDT-SWAP" not in agent._regime_proposed

    def test_normal_switch_still_requires_hysteresis_window(self, monkeypatch):
        clock = {"t": 1000.0}

        class _T:
            def time(self):
                return clock["t"]

        monkeypatch.setattr(agent_market_mod, "time", _T())
        agent = _agent(confirmed="range_bound")
        assert agent._apply_regime_hysteresis("BTC-USDT-SWAP", "breakout", False) == "range_bound"
        clock["t"] += 60.0
        assert agent._apply_regime_hysteresis("BTC-USDT-SWAP", "breakout", False) == "range_bound"
        clock["t"] += 200.0
        assert agent._apply_regime_hysteresis("BTC-USDT-SWAP", "breakout", False) == "breakout"

    def test_emergency_exit_recovery_window_not_reset(self):
        symbol = "BTC-USDT-SWAP"
        agent = _agent(symbol)
        agent._strategy_active_by_symbol = {
            symbol: {"grid": False, "trend": False, "scalping": True, "arbitrage": True}
        }
        old_exit = datetime.now() - timedelta(seconds=30)
        agent._emergency_exit_time_by_symbol[symbol] = old_exit
        agent._get_fused_regime_data = lambda s: {
            "regime_str": "trend_bullish", "trend_strength": 0.5,
            "confidence": 0.9, "strength": 0.5, "volatility": 0.03,
        }

        agent._select_active_strategies_impl(symbol)
        assert agent._emergency_exit_time_by_symbol.get(symbol) == old_exit, \
            "紧急退出后的 60s 恢复窗口计时不得被每拍重置"
        active = agent._strategy_active_by_symbol[symbol]
        assert active["trend"] is False, "恢复窗口内趋势策略仍应暂停"
        assert active["grid"] is True, "非趋势策略应正常恢复"

        # 恢复窗口到期后趋势恢复，并清理退出计时
        agent._emergency_exit_time_by_symbol[symbol] = datetime.now() - timedelta(seconds=90)
        agent._select_active_strategies_impl(symbol)
        active2 = agent._strategy_active_by_symbol[symbol]
        assert active2["trend"] is True
        assert symbol not in agent._emergency_exit_time_by_symbol


class TestCooldownAdvancesHysteresis:
    def test_hysteresis_progresses_during_cooldown(self, monkeypatch):
        clock = {"t": 1000.0}

        class _T:
            def time(self):
                return clock["t"]

        monkeypatch.setattr(agent_market_mod, "time", _T())
        symbol = "BTC-USDT-SWAP"
        agent = _agent(symbol, confirmed="range_bound")
        agent._strategy_weights_by_symbol = {symbol: dict(agent._strategy_weights)}
        agent._strategy_active_by_symbol = {
            symbol: {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
        }
        agent._last_strategy_switch_by_symbol = {symbol: datetime.now()}
        agent._strategy_switch_cooldown = 300
        fused = {"regime_str": "breakout", "trend_strength": 0.6, "confidence": 0.85,
                 "strength": 0.6, "volatility": 0.04}
        agent._get_fused_regime_data = lambda s: fused

        # 冷却期内：权重不变，但滞后提议已开始计时
        result = agent._select_active_strategies_impl(symbol)
        assert result["trend"] == pytest.approx(0.30)
        assert agent._regime_proposed.get(symbol) == "breakout"
        assert agent._regime_confirmed.get(symbol) == "range_bound"

        # 冷却结束且提议已满 180s：直接按已确认的 breakout 切换（不必重新等 180s）
        clock["t"] += 200.0
        agent._last_strategy_switch_by_symbol[symbol] = datetime.now() - timedelta(seconds=400)
        result2 = agent._select_active_strategies_impl(symbol)
        assert agent._regime_confirmed.get(symbol) == "breakout"
        active = agent._strategy_active_by_symbol[symbol]
        assert active["grid"] is False and active["scalping"] is False
        assert result2["trend"] > result2["grid"]


class TestFocusRegimeGating:
    def _allocator(self, state):
        cfg = {
            "focused_allocation": {
                "enabled": True, "nano_equity_threshold": 500.0,
                "focus_strategy": "auto", "focus_symbol": "BTC-USDT-SWAP",
                "strategy_priority": ["ema_trend", "grid", "trend"],
                "symbol_priority": ["BTC-USDT-SWAP"],
                "single_position": True, "focus_switch_unproductive_sec": 0.0,
                "focus_cache_ttl_sec": 60.0,
                # r269: 本文件验证「regime 变化即时清缓存」，显式关闭聚焦 regime 滞回；
                # 滞回行为见 test_r269_adaptive_switch_smoothing.py。
                "focus_regime_hysteresis_sec": 0.0,
            },
            "currencies": {"tier1_symbols": ["BTC-USDT-SWAP"]},
            "strategies": {
                "ema_trend": {"enabled": True}, "grid": {"enabled": True},
                "trend": {"enabled": True},
                "oscillation_harvest": {"enabled": True},
                "donchian_breakout": {"enabled": True},
            },
            "trading": {"total_capital": 241.0},
        }
        alloc = CapitalAdaptiveAllocator(cfg, account_manager=None)
        alloc.set_focus_regime_provider(lambda: dict(state))
        return alloc

    def test_low_confidence_or_stale_regime_keeps_priority(self):
        assert self._allocator({"regime": "range_bound", "confidence": 0.3}).get_focused_strategy() == "ema_trend"
        assert self._allocator({"regime": "range_bound", "confidence": 0.9, "data_stale": True}).get_focused_strategy() == "ema_trend"
        assert self._allocator({"regime": "unknown", "confidence": 0.9}).get_focused_strategy() == "ema_trend"

    def test_high_confidence_range_bound_orders_oscillation_first(self):
        alloc = self._allocator({"regime": "range_bound", "confidence": 0.8})
        assert alloc.get_focused_strategy() == "oscillation_harvest"

    def test_regime_change_invalidates_focus_cache_before_ttl(self):
        state = {"regime": "range_bound", "confidence": 0.8}
        alloc = self._allocator(state)
        assert alloc.get_focus()[0] == "oscillation_harvest"
        state["regime"] = "trend_bullish"
        assert alloc.get_focus()[0] == "ema_trend", "regime 变化应使焦点缓存立即失效，不等 TTL"


class TestTrendSproutBypass:
    def test_range_bound_sprout_biases_trend_and_breakout(self):
        ext = extended_target_weights(
            "range_bound", 0.05, enabled=EXTENDED_SWITCH_STRATEGIES,
            momentum=0.0, trend_factor=0.05)
        assert ext["weights"]["ema_trend"] == pytest.approx(0.14)
        assert ext["weights"]["donchian_breakout"] == pytest.approx(0.05)
        assert ext["weights"]["oscillation_harvest"] == pytest.approx(0.06)
        assert ext["active"]["donchian_breakout"] is True

    def test_range_bound_calm_keeps_oscillation(self):
        ext = extended_target_weights(
            "range_bound", 0.05, enabled=EXTENDED_SWITCH_STRATEGIES,
            momentum=0.0, trend_factor=-0.30)
        assert ext["weights"]["oscillation_harvest"] == pytest.approx(0.20)
        assert ext["weights"]["donchian_breakout"] == 0.0
        assert ext["active"]["donchian_breakout"] is False

    def test_momentum_sprout_triggers_even_when_trend_factor_negative(self):
        ext = extended_target_weights(
            "range_bound", 0.05, enabled=EXTENDED_SWITCH_STRATEGIES,
            momentum=0.25, trend_factor=-0.30)
        assert ext["weights"]["ema_trend"] == pytest.approx(0.14)
        assert ext["weights"]["oscillation_harvest"] == pytest.approx(0.06)

    def test_default_call_without_trend_factor_is_backward_compatible(self):
        ext = extended_target_weights("range_bound", 0.05, enabled=EXTENDED_SWITCH_STRATEGIES)
        assert ext["weights"]["oscillation_harvest"] == pytest.approx(0.20)
        assert ext["weights"]["donchian_breakout"] == 0.0
