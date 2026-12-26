"""r269: 自适应策略转换平滑与聚焦稳定测试。

覆盖：
- P32 权重平滑覆盖 target∪old：新策略从 0 淡入、目标移除的键按 alpha 淡出并最终清理；
- 紧急 regime 下新策略 active 立即 False、权重按 alpha 淡出（不瞬时跳变）；
- 配置启用的新策略在 IntelligentTradingAgent 初始化词表中以权重 0 / active False 出现（fail-closed）；
- 聚焦排序 regime 滞回（默认 180s）：普通变更需持续窗口才翻转焦点，紧急进入/退出立即确认；
- 低置信/陈旧/unknown 时保持已确认 regime，不回退默认优先序（新鲜冷启动仍回退）。
"""
from datetime import datetime

import execution.order_attempt_tracker as tracker_mod
from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
from core.intelligent_agent import IntelligentTradingAgent
from kernel.strategy_switch_matrix import EXTENDED_SWITCH_STRATEGIES


class TestP32SmoothingUnion:
    SYMBOL = "BTC-USDT-SWAP"

    def _agent(self, old_weights=None, confirmed="range_bound"):
        agent = IntelligentTradingAgent.__new__(IntelligentTradingAgent)
        agent._config = {"strategies": {s: {"enabled": True} for s in EXTENDED_SWITCH_STRATEGIES}}
        agent._strategy_weights = {"grid": 0.35, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.15}
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False,
                                  "arbitrage": False, "spot_grid": False}
        agent._strategy_weights_by_symbol = {self.SYMBOL: dict(old_weights)} if old_weights else {}
        agent._strategy_active_by_symbol = {}
        agent._last_strategy_switch_by_symbol = {}
        agent._last_strategy_switch = datetime.min
        agent._strategy_switch_cooldown = 0
        agent._emergency_exit_time_by_symbol = {}
        agent._regime_confirmed = {self.SYMBOL: confirmed} if confirmed else {}
        agent._regime_proposed = {}
        agent._regime_proposed_since = {}
        agent._regime_hysteresis_sec = 180
        agent._market_snapshots = {}
        agent._log_emergency_switch = lambda *a, **k: None
        agent._get_fused_regime_data = lambda symbol: {
            "regime_str": "range_bound", "trend_strength": -0.08, "momentum": 0.0,
            "confidence": 0.70, "strength": 0.08, "volatility": 0.02,
        }
        return agent

    def test_new_strategy_fades_in_from_zero_when_old_exists(self, monkeypatch):
        monkeypatch.setattr(tracker_mod, "log_regime_switch", lambda *a, **k: None)
        old = {"grid": 0.50, "trend": 0.10, "scalping": 0.25, "arbitrage": 0.15}
        agent = self._agent(old)
        first = agent._select_active_strategies_impl(self.SYMBOL)
        # 新策略键不再首现即给满 target 份额（旧口径 ema≈0.04 / osc≈0.16），而是从 0 淡入
        assert 0.0 < first["ema_trend"] < 0.04
        assert 0.0 < first["oscillation_harvest"] < 0.16
        assert "donchian_breakout" not in first  # 目标权重 0 且 old 无该键

        second = agent._select_active_strategies_impl(self.SYMBOL)
        assert first["ema_trend"] < second["ema_trend"] < 0.04
        assert first["oscillation_harvest"] < second["oscillation_harvest"] < 0.16

    def test_removed_target_key_fades_out_and_is_cleaned(self, monkeypatch):
        monkeypatch.setattr(tracker_mod, "log_regime_switch", lambda *a, **k: None)
        old = {"grid": 0.40, "trend": 0.15, "scalping": 0.15, "arbitrage": 0.10,
               "ema_trend": 0.10, "donchian_breakout": 0.05, "oscillation_harvest": 0.05}
        agent = self._agent(old)
        first = agent._select_active_strategies_impl(self.SYMBOL)
        # 平静 range_bound 目标不含 donchian（权重 0），旧键按 alpha 淡出而非瞬时清零
        assert "donchian_breakout" in first
        assert 0.0 < first["donchian_breakout"] < 0.05
        assert agent._strategy_active_by_symbol[self.SYMBOL]["donchian_breakout"] is False

        for _ in range(15):
            latest = agent._select_active_strategies_impl(self.SYMBOL)
        assert "donchian_breakout" not in latest, "淡出至 <1e-4 后应清理键，避免永久残留"

    def test_emergency_zeroes_extended_active_and_fades_weights(self, monkeypatch):
        monkeypatch.setattr(tracker_mod, "log_regime_switch", lambda *a, **k: None)
        old = {"grid": 0.40, "trend": 0.15, "scalping": 0.15, "arbitrage": 0.10,
               "ema_trend": 0.10, "donchian_breakout": 0.05, "oscillation_harvest": 0.05}
        agent = self._agent(old)
        agent._get_fused_regime_data = lambda symbol: {
            "regime_str": "extreme_volatility", "trend_strength": 0.0, "momentum": 0.0,
            "confidence": 0.50, "strength": 0.0, "volatility": 0.15,
        }
        result = agent._select_active_strategies_impl(self.SYMBOL)
        active = agent._strategy_active_by_symbol[self.SYMBOL]
        for s in EXTENDED_SWITCH_STRATEGIES:
            assert active[s] is False, f"紧急 regime 下 {s} 必须立即停用"
        assert 0.0 < result["ema_trend"] < 0.02
        assert result["scalping"] > 0.5


class TestInitVocabulary:
    def test_enabled_extended_strategies_seeded_fail_closed(self, tmp_path):
        cfg = {
            "data_dir": str(tmp_path),
            "strategies": {
                "ema_trend": {"enabled": True},
                "donchian_breakout": {"enabled": "auto"},
                "oscillation_harvest": {"enabled": False},
            },
        }
        agent = IntelligentTradingAgent(cfg)
        assert agent._strategy_weights.get("ema_trend") == 0.0
        assert agent._strategy_weights.get("donchian_breakout") == 0.0
        assert "oscillation_harvest" not in agent._strategy_weights
        assert agent._strategy_active.get("ema_trend") is False
        assert agent._strategy_active.get("donchian_breakout") is False
        # 无 per-symbol 数据时 fail-closed 聚合也保留新策略键
        agent._rebuild_strategy_active_global()
        assert agent._strategy_active["ema_trend"] is False
        assert agent._strategy_active["donchian_breakout"] is False


class TestFocusRegimeHysteresis:
    def _allocator(self, state):
        cfg = {
            "focused_allocation": {
                "enabled": True, "nano_equity_threshold": 500.0,
                "focus_strategy": "auto", "focus_symbol": "BTC-USDT-SWAP",
                "strategy_priority": ["ema_trend", "grid", "trend"],
                "symbol_priority": ["BTC-USDT-SWAP"],
                "single_position": True, "focus_switch_unproductive_sec": 0.0,
                "focus_cache_ttl_sec": 60.0,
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

    def test_focus_regime_change_requires_hysteresis_then_applies(self):
        state = {"regime": "range_bound", "confidence": 0.8}
        alloc = self._allocator(state)
        assert alloc.get_focus()[0] == "oscillation_harvest"

        state["regime"] = "trend_bullish"
        assert alloc.get_focus()[0] == "oscillation_harvest", "未满 180s 滞回窗口不得翻转焦点"
        assert alloc._last_focus_regime == "range_bound"
        assert alloc._focus_regime_proposed == "trend_bullish"

        alloc._focus_regime_proposed_since -= 200.0
        assert alloc.get_focus()[0] == "ema_trend", "regime 持续满窗口后应确认并即时重排"
        assert alloc._last_focus_regime == "trend_bullish"
        assert alloc._focus_regime_proposed == ""

    def test_stale_or_low_confidence_keeps_confirmed_regime(self):
        state = {"regime": "range_bound", "confidence": 0.8}
        alloc = self._allocator(state)
        assert alloc.get_focused_strategy() == "oscillation_harvest"

        state["confidence"] = 0.2
        assert alloc.get_focused_strategy() == "oscillation_harvest"
        state.update({"confidence": 0.8, "data_stale": True})
        assert alloc.get_focused_strategy() == "oscillation_harvest"
        state.update({"data_stale": False, "regime": "unknown"})
        assert alloc.get_focused_strategy() == "oscillation_harvest"

        fresh = self._allocator({"regime": "range_bound", "confidence": 0.2})
        assert fresh.get_focused_strategy() == "ema_trend", "无已确认 regime 时低置信仍回退默认优先序"

    def test_emergency_enter_and_exit_confirm_immediately(self):
        state = {"regime": "range_bound", "confidence": 0.8}
        alloc = self._allocator(state)
        assert alloc.get_focused_strategy() == "oscillation_harvest"

        state["regime"] = "extreme_volatility"
        assert alloc.get_focused_strategy() == "ema_trend"
        assert alloc._last_focus_regime == "extreme_volatility"

        state["regime"] = "range_bound"
        assert alloc.get_focused_strategy() == "oscillation_harvest"
        assert alloc._last_focus_regime == "range_bound"
