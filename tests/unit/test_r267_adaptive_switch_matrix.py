"""r267: 交易策略自适应转换矩阵/词表/聚焦轮换/regime 兼容性测试。"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from core._agent_shared import MarketRegime
from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
from core.intelligent_agent import IntelligentTradingAgent as IntelligentAgent
from kernel.strategy_switch_matrix import (
    EXTENDED_SWITCH_STRATEGIES,
    extended_position_adjustments,
    extended_target_weights,
    regime_fit,
)
from risk.adaptive_controller import AdaptiveController
from services.market_regime_engine import (
    MarketRegime as EngineRegime,
    MarketRegimeEngine,
    MarketSubtype,
)


class TestSwitchMatrix:
    def test_regime_fit_ranking(self):
        assert regime_fit("oscillation_harvest", "range_bound") > regime_fit("oscillation_harvest", "trend_bullish")
        assert regime_fit("donchian_breakout", "breakout") > regime_fit("donchian_breakout", "range_bound")
        assert regime_fit("ema_trend", "trend_bullish") > regime_fit("ema_trend", "range_bound")
        assert regime_fit("unknown_strategy", "range_bound") == 1.0
        assert regime_fit("ema_trend", "trend_up") == regime_fit("ema_trend", "trend_bullish")

    def test_extended_position_adjustments(self):
        range_adj = extended_position_adjustments("range_bound")
        assert range_adj["oscillation_harvest"] == pytest.approx(1.15)
        assert range_adj["ema_trend"] == pytest.approx(0.75)
        assert range_adj["donchian_breakout"] == pytest.approx(0.65)
        emergency = extended_position_adjustments("extreme_volatility", overall=0.5)
        assert all(v < 0.5 for v in emergency.values())

    def test_extended_target_weights_gating(self):
        ext = extended_target_weights("range_bound", 0.05, enabled=EXTENDED_SWITCH_STRATEGIES)
        assert ext["weights"]["oscillation_harvest"] == pytest.approx(0.20)
        assert ext["weights"]["donchian_breakout"] == 0.0
        assert ext["active"]["oscillation_harvest"] is True
        assert ext["active"]["donchian_breakout"] is False
        partial = extended_target_weights("trend_bullish", 0.5, enabled=("ema_trend",))
        assert partial["weights"]["ema_trend"] == pytest.approx(0.20)
        assert partial["weights"]["oscillation_harvest"] == 0.0
        assert partial["active"]["oscillation_harvest"] is False
        emerg = extended_target_weights("liquidity_crisis", 0.5, enabled=EXTENDED_SWITCH_STRATEGIES)
        assert all(v == 0.0 for v in emerg["weights"].values())
        assert not any(emerg["active"].values())


class TestRegimeEngineExtendedAdjustment:
    def test_position_adjustment_includes_extended_without_changing_legacy(self):
        engine = MarketRegimeEngine.__new__(MarketRegimeEngine)
        engine._current_regime = EngineRegime.REVERSAL
        engine._current_strength = 0.9
        engine._current_subtype = MarketSubtype.STRONG
        engine._regime_confidence = 0.8
        engine.set_regime_arbiter(SimpleNamespace(arbitrate=lambda symbol=None: {
            "regime": "reversal", "strength": 0.9, "confidence": 0.8}))
        adj = engine.get_position_adjustment()
        assert adj["overall"] == pytest.approx(0.6)
        assert adj["grid"] == pytest.approx(0.5)
        assert adj["ema_trend"] == pytest.approx(0.70)
        assert adj["oscillation_harvest"] == pytest.approx(0.65)

    def test_range_bound_adjustment_new_keys(self):
        engine = MarketRegimeEngine.__new__(MarketRegimeEngine)
        engine._current_regime = EngineRegime.RANGE_BOUND
        engine._current_strength = 0.5
        engine._current_subtype = MarketSubtype.MODERATE
        engine._regime_confidence = 0.7
        engine.set_regime_arbiter(SimpleNamespace(arbitrate=lambda symbol=None: {
            "regime": "range_bound", "strength": 0.5, "confidence": 0.7}))
        adj = engine.get_position_adjustment()
        assert adj["grid"] == pytest.approx(1.2)
        assert adj["oscillation_harvest"] == pytest.approx(1.15)
        assert adj["ema_trend"] == pytest.approx(0.75)


class TestAdaptiveControllerRegimeScores:
    def test_extended_strategies_get_regime_fit_scores(self):
        ctrl = AdaptiveController.__new__(AdaptiveController)
        ctrl._base_allocations = {
            "grid": 0.30, "ema_trend": 0.25,
            "oscillation_harvest": 0.20, "donchian_breakout": 0.25,
        }
        ctrl._regime_engine = type("Engine", (), {
            "get_position_adjustment": lambda self: {
                "overall": 1.0, "grid": 1.2, "trend": 0.7, "scalping": 1.1, "arbitrage": 1.0},
            "get_regime": lambda self: {"regime": "range_bound"},
        })()
        scores = ctrl._calculate_regime_scores()
        assert scores["grid"] == pytest.approx(1.0)
        assert scores["oscillation_harvest"] == pytest.approx(1.0)  # 1.25 capped
        assert scores["ema_trend"] == pytest.approx(0.75)
        assert scores["donchian_breakout"] == pytest.approx(0.65)


class TestP32ExtendedVocabulary:
    def _agent(self, with_config=True):
        agent = IntelligentAgent.__new__(IntelligentAgent)
        agent._emergency_exit_time_by_symbol = {}
        agent._strategy_weights = {"grid": 0.25, "trend": 0.25, "scalping": 0.25, "arbitrage": 0.25}
        agent._strategy_active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
        agent._strategy_weights_by_symbol = {}
        agent._strategy_active_by_symbol = {}
        agent._last_strategy_switch_by_symbol = {}
        agent._last_strategy_switch = datetime.min
        if with_config:
            agent._config = {"strategies": {
                "ema_trend": {"enabled": True},
                "oscillation_harvest": {"enabled": True},
                "donchian_breakout": {"enabled": True},
            }}
        return agent

    def test_target_weights_include_enabled_extended_only_with_config(self):
        agent = self._agent(with_config=True)
        active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
        # r268: trend_strength=0.05 触发趋势萌芽 bypass（与 legacy GRID-BUZZY 同口径），
        # 新策略偏向 ema_trend/donchian、降低 oscillation_harvest。
        target = agent._select_regime_target_weights(
            "BTC-USDT-SWAP", "range_bound", 0.05, {"trend_strength": 0.05}, active)
        assert target["grid"] == pytest.approx(0.40)
        assert target["oscillation_harvest"] == pytest.approx(0.06)
        assert target["ema_trend"] == pytest.approx(0.14)
        assert target["donchian_breakout"] == pytest.approx(0.05)
        assert active["oscillation_harvest"] is True
        assert active["donchian_breakout"] is True

        # 无萌芽（trend_strength=-0.30、momentum=0）→ 震荡策略主导、donchian 不激活
        calm_active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
        calm_target = agent._select_regime_target_weights(
            "BTC-USDT-SWAP", "range_bound", 0.05,
            {"trend_strength": -0.30, "momentum": 0.0}, calm_active)
        assert calm_target["oscillation_harvest"] == pytest.approx(0.20)
        assert calm_target["ema_trend"] == pytest.approx(0.05)
        assert "donchian_breakout" not in calm_target
        assert calm_active["donchian_breakout"] is False

        legacy = self._agent(with_config=False)
        legacy_active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
        legacy_target = legacy._select_regime_target_weights(
            "BTC-USDT-SWAP", "range_bound", 0.05, {"trend_strength": 0.05}, legacy_active)
        assert set(legacy_target) == {"grid", "trend", "scalping", "arbitrage"}

    def test_commit_and_global_aggregation_keep_extended_keys(self):
        agent = self._agent(with_config=True)
        weights = {"grid": 0.2, "trend": 0.2, "scalping": 0.1, "arbitrage": 0.1,
                   "ema_trend": 0.2, "oscillation_harvest": 0.1, "donchian_breakout": 0.1}
        active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True,
                  "ema_trend": True, "oscillation_harvest": True, "donchian_breakout": False}
        agent._commit_strategy_weights("BTC-USDT-SWAP", datetime.now(), weights, active)
        gw = agent.get_strategy_weights()
        assert gw["ema_trend"] == pytest.approx(0.2)
        assert gw["oscillation_harvest"] == pytest.approx(0.1)
        assert gw["donchian_breakout"] == pytest.approx(0.1)
        assert sum(gw.values()) == pytest.approx(1.0)
        assert agent.get_active_strategies()["donchian_breakout"] is False
        assert agent.get_active_strategies_for_symbol("BTC-USDT-SWAP")["oscillation_harvest"] is True

    def test_per_symbol_active_exact_key_and_emergency_recovery(self):
        agent = self._agent(with_config=True)
        active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True,
                  "ema_trend": False, "oscillation_harvest": False, "donchian_breakout": False}
        agent._commit_strategy_weights("BTC-USDT-SWAP", datetime.now(), {
            "grid": 0.3, "trend": 0.2, "scalping": 0.2, "arbitrage": 0.1,
            "ema_trend": 0.1, "oscillation_harvest": 0.05, "donchian_breakout": 0.05}, active)
        ok, reason = agent._check_per_symbol_active("BTC-USDT-SWAP", "ema_trend")
        assert ok is False and "ema_trend" in reason
        ok2, _ = agent._check_per_symbol_active("BTC-USDT-SWAP", "oscillation_harvest")
        assert ok2 is False
        ok3, _ = agent._check_per_symbol_active("BTC-USDT-SWAP", "grid")
        assert ok3 is True

        agent._strategy_active_by_symbol["BTC-USDT-SWAP"]["grid"] = False
        agent._strategy_active_by_symbol["BTC-USDT-SWAP"]["trend"] = False
        agent._strategy_active_by_symbol["BTC-USDT-SWAP"]["ema_trend"] = True
        agent._strategy_active_by_symbol["BTC-USDT-SWAP"]["donchian_breakout"] = True
        rec_active = {"trend": True, "ema_trend": True, "donchian_breakout": True}
        agent._apply_emergency_recovery("BTC-USDT-SWAP", datetime.now(), False, rec_active)
        assert rec_active["ema_trend"] is False and rec_active["donchian_breakout"] is False


class TestRegimeCompatibilityExtended:
    def _agent(self, fused=None):
        agent = IntelligentAgent.__new__(IntelligentAgent)
        agent._config = {}
        agent._get_fused_regime_data = lambda symbol: fused
        return agent

    def test_oscillation_only_range(self):
        agent = self._agent()
        assert agent._check_regime_compatibility(
            "oscillation_harvest", MarketRegime.SIDEWAYS, "long", "ARB-USDT-SWAP")[0] is True
        assert agent._check_regime_compatibility(
            "oscillation_harvest", MarketRegime.STRONG_TREND_UP, "long", "ARB-USDT-SWAP")[0] is False
        assert agent._check_regime_compatibility(
            "oscillation_harvest", MarketRegime.HIGH_VOLATILITY, "long", "ARB-USDT-SWAP")[0] is False
        assert agent._check_regime_compatibility(
            "oscillation_harvest", MarketRegime.UNKNOWN, "long", "ARB-USDT-SWAP")[0] is False

    def test_donchian_breakout_regime(self):
        agent = self._agent()
        assert agent._check_regime_compatibility(
            "donchian_breakout", MarketRegime.SIDEWAYS, "long", "BTC-USDT-SWAP")[0] is False
        assert agent._check_regime_compatibility(
            "donchian_breakout", MarketRegime.STRONG_TREND_UP, "long", "BTC-USDT-SWAP")[0] is True
        agent_unknown = self._agent(fused={"regime_str": "breakout", "confidence": 0.8})
        assert agent_unknown._check_regime_compatibility(
            "donchian_breakout", MarketRegime.UNKNOWN, "long", "BTC-USDT-SWAP")[0] is True
        agent_emerg = self._agent(fused={"regime_str": "extreme_volatility", "confidence": 0.8})
        assert agent_emerg._check_regime_compatibility(
            "donchian_breakout", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")[0] is False


class TestFocusRegimeOrdering:
    def _allocator(self, oscillation_enabled=True, provider=None):
        cfg = {
            "focused_allocation": {
                "enabled": True, "nano_equity_threshold": 500.0,
                "focus_strategy": "auto", "focus_symbol": "BTC-USDT-SWAP",
                "strategy_priority": ["ema_trend", "grid", "trend"],
                "symbol_priority": ["BTC-USDT-SWAP"],
                "single_position": True, "focus_switch_unproductive_sec": 0.0,
            },
            "currencies": {"tier1_symbols": ["BTC-USDT-SWAP"]},
            "strategies": {
                "ema_trend": {"enabled": True}, "grid": {"enabled": True},
                "trend": {"enabled": True},
                "oscillation_harvest": {"enabled": oscillation_enabled},
                "donchian_breakout": {"enabled": True},
            },
            "trading": {"total_capital": 241.0},
        }
        alloc = CapitalAdaptiveAllocator(cfg, account_manager=None)
        if provider is not None:
            alloc.set_focus_regime_provider(provider)
        return alloc

    def test_auto_focus_includes_extended_and_orders_by_regime(self):
        alloc = self._allocator(provider=lambda: {"regime": "range_bound"})
        assert "oscillation_harvest" in alloc._enabled_strategies()
        assert alloc.get_focused_strategy() == "oscillation_harvest"
        alloc.set_focus_regime_provider(lambda: {"regime": "trend_bullish"})
        assert alloc.get_focused_strategy() == "ema_trend"

    def test_disabled_extended_excluded_and_provider_failure_fails_safe(self):
        alloc = self._allocator(oscillation_enabled=False,
                                provider=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        enabled = alloc._enabled_strategies()
        assert "oscillation_harvest" not in enabled
        assert enabled[0] == "ema_trend"
        assert alloc.get_focused_strategy() == "ema_trend"
