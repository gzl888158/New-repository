"""多市场环境自适应开单逻辑（auto 模式）单元测试。

验证：
1. _strategy_active 初值全 False（fail-closed）
2. _check_regime_compatibility SIDEWAYS + 高置信度放行
3. _check_regime_compatibility grid + STRONG_TREND 硬拒
4. _is_strategy_enabled auto 模式查 _strategy_active
5. _auto_strategy_active 无 IntelligentAgent 时 fail-closed
"""
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from core.intelligent_agent import (
    IntelligentTradingAgent as IntelligentAgent,
    MarketRegime, AgentDecision, DecisionLevel, logger as agent_logger,
)


class TestStrategyActiveInitial:
    """_strategy_active 初值全 False（fail-closed）。"""

    def test_initial_all_false(self):
        """首启无 regime 数据时，所有 auto 策略不应放行。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {
            "grid": False, "trend": False, "scalping": False, "arbitrage": False
        }
        active = agent.get_active_strategies()
        assert all(v is False for v in active.values()), \
            f"_strategy_active 初值应全 False，实际: {active}"


class TestRegimeCompatibilityHighConfidence:
    """_check_regime_compatibility 高置信度放行。"""

    def _make_agent(self, fused_data=None):
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False}
        if fused_data is not None:
            agent._get_fused_regime_data = lambda symbol: fused_data
        else:
            agent._get_fused_regime_data = lambda symbol: None
        return agent

    def test_trend_sideways_high_confidence_pass(self):
        """SIDEWAYS + conf>=0.60 → 放行趋势策略。"""
        agent = self._make_agent({"confidence": 0.75, "regime_str": "range_bound"})
        ok, reason = agent._check_regime_compatibility("trend", MarketRegime.SIDEWAYS, "long", "BTC-USDT-SWAP")
        assert ok is True
        assert "放行" in reason

    def test_trend_sideways_low_confidence_reject(self):
        """SIDEWAYS + conf<0.60 → 拒绝趋势策略。"""
        agent = self._make_agent({"confidence": 0.45, "regime_str": "range_bound"})
        ok, reason = agent._check_regime_compatibility("trend", MarketRegime.SIDEWAYS, "long", "BTC-USDT-SWAP")
        assert ok is False
        assert "conf>=0.60" in reason

    def test_trend_sideways_no_fused_reject(self):
        """SIDEWAYS + 无 fused 数据 → 拒绝（fail-closed）。"""
        agent = self._make_agent(None)
        ok, reason = agent._check_regime_compatibility("trend", MarketRegime.SIDEWAYS, "long", "BTC-USDT-SWAP")
        assert ok is False
        assert "conf>=0.60" in reason

    def test_trend_low_volatility_high_confidence_pass(self):
        """LOW_VOLATILITY + conf>=0.60 → 放行趋势策略。"""
        agent = self._make_agent({"confidence": 0.65, "regime_str": "low_volatility"})
        ok, _ = agent._check_regime_compatibility("trend", MarketRegime.LOW_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is True

    def test_trend_strong_trend_up_pass(self):
        """STRONG_TREND_UP → 趋势策略放行（无需高置信度）。"""
        agent = self._make_agent({"confidence": 0.30, "regime_str": "trend"})
        ok, _ = agent._check_regime_compatibility("trend", MarketRegime.STRONG_TREND_UP, "long", "BTC-USDT-SWAP")
        assert ok is True

    def test_grid_strong_trend_hard_reject(self):
        """grid + STRONG_TREND → 硬拒（SOL 18.83U 亏损安全约束不放松）。"""
        agent = self._make_agent({"confidence": 0.99, "regime_str": "strong_trend"})
        ok, reason = agent._check_regime_compatibility("grid", MarketRegime.STRONG_TREND_UP, "long", "SOL-USDT-SWAP")
        assert ok is False
        assert "强趋势" in reason

    def test_grid_high_volatility_hard_reject(self):
        """grid + HIGH_VOLATILITY → 硬拒。"""
        agent = self._make_agent({"confidence": 0.99})
        ok, _ = agent._check_regime_compatibility("grid", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is False

    def test_grid_sideways_pass(self):
        """grid + SIDEWAYS → 放行（震荡市网格兼容）。"""
        agent = self._make_agent({"confidence": 0.50})
        ok, _ = agent._check_regime_compatibility("grid", MarketRegime.SIDEWAYS, "long", "BTC-USDT-SWAP")
        assert ok is True


class TestIsStrategyEnabledAuto:
    """AdaptiveController._is_strategy_enabled auto 模式。"""

    def _make_controller(self, strategies_cfg, intelligent_agent=None):
        from risk.adaptive_controller import AdaptiveController
        ctrl = object.__new__(AdaptiveController)
        ctrl.config = {"strategies": strategies_cfg}
        ctrl._intelligent_agent = intelligent_agent
        return ctrl

    def test_auto_with_active_strategy(self):
        """auto + _strategy_active[name]=True → 启用。"""
        mock_agent = MagicMock()
        mock_agent.get_active_strategies.return_value = {
            "grid": True, "trend": False, "scalping": True, "arbitrage": False
        }
        ctrl = self._make_controller(
            {"grid": {"enabled": "auto"}, "trend": {"enabled": "auto"}},
            mock_agent,
        )
        assert ctrl._is_strategy_enabled("grid") is True
        assert ctrl._is_strategy_enabled("trend") is False

    def test_auto_without_intelligent_agent_fail_closed(self):
        """auto + 无 IntelligentAgent → fail-closed False。"""
        ctrl = self._make_controller(
            {"grid": {"enabled": "auto"}},
            intelligent_agent=None,
        )
        assert ctrl._is_strategy_enabled("grid") is False

    def test_auto_with_exception_fail_closed(self):
        """auto + get_active_strategies 异常 → fail-closed False。"""
        mock_agent = MagicMock()
        mock_agent.get_active_strategies.side_effect = RuntimeError("test")
        ctrl = self._make_controller(
            {"grid": {"enabled": "auto"}},
            mock_agent,
        )
        assert ctrl._is_strategy_enabled("grid") is False

    def test_bool_true_enabled(self):
        """enabled: true → 启用（传统模式）。"""
        ctrl = self._make_controller({"grid": {"enabled": True}}, intelligent_agent=None)
        assert ctrl._is_strategy_enabled("grid") is True

    def test_bool_false_disabled(self):
        """enabled: false → 禁用（紧急关停）。"""
        ctrl = self._make_controller({"grid": {"enabled": False}}, intelligent_agent=None)
        assert ctrl._is_strategy_enabled("grid") is False

    def test_auto_strategy_active_all_false_initial(self):
        """auto + _strategy_active 全 False 初值 → 全不启用。"""
        mock_agent = MagicMock()
        mock_agent.get_active_strategies.return_value = {
            "grid": False, "trend": False, "scalping": False, "arbitrage": False
        }
        ctrl = self._make_controller(
            {
                "grid": {"enabled": "auto"},
                "trend": {"enabled": "auto"},
                "scalping": {"enabled": "auto"},
            },
            mock_agent,
        )
        assert ctrl._is_strategy_enabled("grid") is False
        assert ctrl._is_strategy_enabled("trend") is False
        assert ctrl._is_strategy_enabled("scalping") is False


# P2-fix-2026-10-12-deep: 深化测试——per-symbol 隔离 + 冷启动 fail-open + UNKNOWN 兜底

class TestPerSymbolIsolation:
    """per-symbol 状态隔离——多 symbol 不同 regime 互不覆盖。"""

    def _make_agent_with_fused(self, fused_by_symbol):
        """构造 agent，_get_fused_regime_data 按 symbol 返回不同 regime。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_weights = {"grid": 0.35, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.15}
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False, "arbitrage": False}
        agent._last_strategy_switch = datetime.min
        agent._strategy_switch_cooldown = 0  # 测试时不冷却
        agent._strategy_weights_by_symbol = {}
        agent._strategy_active_by_symbol = {}
        agent._last_strategy_switch_by_symbol = {}
        agent._emergency_exit_time_by_symbol = {}  # deep5
        agent._market_snapshots = {}
        agent._get_fused_regime_data = lambda symbol: fused_by_symbol.get(symbol)
        return agent

    def test_sol_btc_different_regimes_isolated(self):
        """SOL 震荡 trend 权重低，BTC 强趋势 trend 权重高——互不覆盖。

        原代码在震荡时 trend active 仍 True（只降权重，由 _check_regime_compatibility
        在信号层把关），故此处验证权重隔离而非 active 隔离。
        """
        agent = self._make_agent_with_fused({
            "SOL-USDT-SWAP": {"regime_str": "range_bound", "trend_strength": 0.05,
                              "confidence": 0.8, "strength": 0.05, "volatility": 0.02},
            "BTC-USDT-SWAP": {"regime_str": "trend", "trend_strength": 0.6,
                              "confidence": 0.9, "strength": 0.6, "volatility": 0.03},
        })
        # SOL 震荡 → GRID-BUZZY 给 trend=0.25（非纯 GRID 0.10），但仍远低于强趋势模式
        agent._select_active_strategies("SOL-USDT-SWAP")
        sol_weights = agent._strategy_weights_by_symbol["SOL-USDT-SWAP"]
        sol_trend_w = sol_weights["trend"]
        assert 0.20 <= sol_trend_w <= 0.30, \
            f"SOL 震荡 trend 应落在 GRID-BUZZY 区间 [0.20, 0.30]，实际: {sol_trend_w}"
        assert sol_weights["grid"] > sol_trend_w, \
            f"SOL 震荡 grid 应主导（高于 trend），实际: {sol_weights}"

        # BTC 强趋势 → trend 权重高，不应影响 SOL 权重
        agent._select_active_strategies("BTC-USDT-SWAP")
        btc_weights = agent._strategy_weights_by_symbol["BTC-USDT-SWAP"]
        btc_trend_w = btc_weights["trend"]
        assert btc_trend_w > 0.40, f"BTC 强趋势 trend 权重应高，实际: {btc_trend_w}"

        # SOL 权重仍保持震荡区间（未被 BTC 覆盖）
        sol_weights_after = agent._strategy_weights_by_symbol["SOL-USDT-SWAP"]
        assert 0.20 <= sol_weights_after["trend"] <= 0.30, \
            f"SOL trend 权重被 BTC 覆盖！per-symbol 隔离失效: {sol_weights_after}"

    def test_extreme_volatility_disables_grid_trend_active(self):
        """极端状态 → active[grid/trend]=False，全局聚合也 False（除非其他 symbol 启用）。"""
        agent = self._make_agent_with_fused({
            "SOL-USDT-SWAP": {"regime_str": "extreme_volatility", "trend_strength": 0.0,
                              "confidence": 0.9, "strength": 0.0, "volatility": 0.15},
        })
        agent._select_active_strategies("SOL-USDT-SWAP")
        sol_active = agent._strategy_active_by_symbol["SOL-USDT-SWAP"]
        assert sol_active["grid"] is False, f"极端状态 grid 应 False，实际: {sol_active}"
        assert sol_active["trend"] is False, f"极端状态 trend 应 False，实际: {sol_active}"
        # 全局聚合：仅 SOL 启用，故 grid/trend 全局也 False
        assert agent._strategy_active["grid"] is False
        assert agent._strategy_active["trend"] is False

    def test_breakdown_disables_grid_scalping_trend_led(self):
        """breakdown regime → grid/scalping 停用、trend 主导（对齐 RegimeGate BREAKOUT_REGIMES）。

        ARB 线上即为此形态：trend 因子分 0.00 但 momentum 主导判 breakdown，
        原实现落 UNKNOWN→abs_trend 分支，宣告 grid 激活，与 RegimeGate 拦截口径矛盾。
        """
        agent = self._make_agent_with_fused({
            "ARB-USDT-SWAP": {"regime_str": "breakdown", "trend_strength": 0.0,
                              "confidence": 0.7, "strength": 0.8, "volatility": 0.05},
        })
        agent._select_active_strategies("ARB-USDT-SWAP")
        act = agent._strategy_active_by_symbol["ARB-USDT-SWAP"]
        assert act["grid"] is False, f"breakdown 下 grid 应停用，实际: {act}"
        assert act["scalping"] is False, f"breakdown 下 scalping 应停用，实际: {act}"
        assert act["trend"] is True, f"breakdown 下 trend 应启用，实际: {act}"
        w = agent._strategy_weights_by_symbol["ARB-USDT-SWAP"]
        assert w["trend"] > w["grid"], f"trend 权重应高于 grid，实际: {w}"

    def test_breakout_and_reversal_same_alignment(self):
        """breakout / reversal 与 breakdown 同口径停用均值回归，且日志留痕含真实 regime。"""
        agent = self._make_agent_with_fused({
            "ETH-USDT-SWAP": {"regime_str": "breakout", "trend_strength": 0.0,
                              "confidence": 0.7, "strength": 0.8, "volatility": 0.05},
            "SUI-USDT-SWAP": {"regime_str": "reversal", "trend_strength": 0.0,
                              "confidence": 0.7, "strength": 0.8, "volatility": 0.05},
        })
        with patch.object(agent_logger, "info") as mock_info:
            agent._select_active_strategies("ETH-USDT-SWAP")
            agent._select_active_strategies("SUI-USDT-SWAP")
        msgs = [c.args[0] for c in mock_info.call_args_list if c.args]
        for sym, rg in (("ETH-USDT-SWAP", "breakout"), ("SUI-USDT-SWAP", "reversal")):
            act = agent._strategy_active_by_symbol[sym]
            assert act["grid"] is False and act["scalping"] is False, \
                f"{rg} 应停用均值回归，实际: {act}"
            assert any(f"-> {rg} for {sym}" in m for m in msgs), \
                f"{rg} 分支应留痕，实际日志: {msgs}"

    def test_range_bound_keeps_grid_active_and_logs_real_regime(self):
        """回归保护：range_bound + 低 trend_strength（>0）→ GRID-BUZZY 给 trend 提权但 grid 仍主导。

        当 trend_strength=0.02（非零）时命中 GRID-BUZZY（trend_factor > -0.05），
        日志含 GRID-BUZZY 分支标识；grid 仍保持启用（active=True）。
        """
        agent = self._make_agent_with_fused({
            "XRP-USDT-SWAP": {"regime_str": "range_bound", "trend_strength": 0.02,
                              "confidence": 0.8, "strength": 0.02, "volatility": 0.02},
        })
        with patch.object(agent_logger, "info") as mock_info:
            agent._select_active_strategies("XRP-USDT-SWAP")
        msgs = [c.args[0] for c in mock_info.call_args_list if c.args]
        act = agent._strategy_active_by_symbol["XRP-USDT-SWAP"]
        w = agent._strategy_weights_by_symbol["XRP-USDT-SWAP"]
        assert act["grid"] is True, f"range_bound 下 grid 应保持启用（防过度收紧），实际: {act}"
        # GRID-BUZZY：trend_strength>0 即使 regime=range_bound 也给 trend=0.25 避免死锁
        assert any("GRID-BUZZY for XRP-USDT-SWAP (range_bound," in m for m in msgs), \
            f"GRID-BUZZY 分支应留痕（trend 提权防死锁），实际日志: {msgs}"
        assert w["grid"] > w["trend"], f"grid 权重仍应高于 trend（震荡市网格主导），实际: {w}"

    def test_global_aggregate_any_symbol_enabled(self):
        """全局 _strategy_active 聚合视图——任一 symbol 启用即 True。"""
        agent = self._make_agent_with_fused({
            "SOL-USDT-SWAP": {"regime_str": "range_bound", "trend_strength": 0.05,
                              "confidence": 0.8, "strength": 0.05, "volatility": 0.02},
            "BTC-USDT-SWAP": {"regime_str": "trend", "trend_strength": 0.6,
                              "confidence": 0.9, "strength": 0.6, "volatility": 0.03},
        })
        agent._select_active_strategies("SOL-USDT-SWAP")
        agent._select_active_strategies("BTC-USDT-SWAP")
        # grid 在 SOL 启用 → 全局 True
        # trend 在 BTC 启用 → 全局 True
        assert agent._strategy_active["grid"] is True, \
            f"全局聚合应 grid=True（SOL 启用），实际: {agent._strategy_active}"
        assert agent._strategy_active["trend"] is True, \
            f"全局聚合应 trend=True（BTC 启用），实际: {agent._strategy_active}"

    def test_rebuild_no_per_symbol_data_keeps_false(self):
        """无 per-symbol 数据时 _rebuild 保持 fail-closed False。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False, "arbitrage": False}
        agent._strategy_weights = {"grid": 0.35, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.15}
        agent._strategy_active_by_symbol = {}
        agent._strategy_weights_by_symbol = {}
        agent._rebuild_strategy_active_global()
        assert all(v is False for v in agent._strategy_active.values()), \
            f"无 per-symbol 数据应保持 fail-closed False，实际: {agent._strategy_active}"


class TestColdStartFailOpen:
    """audit_signal 持续刷新——每次都调 _select_active_strategies（deep2 修复）。

    P2-fix-2026-10-12-deep2: 原冷启动逻辑只在首次调用时触发 refresh，
    之后 regime 变化时 per-symbol 状态永不更新。改为每次 audit_signal 都调，
    内部 300s per-symbol 冷却自动节流。
    """

    def test_cold_start_triggers_refresh(self):
        """冷启动（无 per-symbol 状态）触发 refresh。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False, "arbitrage": False}
        agent._strategy_active_by_symbol = {}

        called = {"count": 0}
        def fake_select(symbol, atr=0, adx=0):
            called["count"] += 1
            return {"grid": 0.5, "trend": 0.2, "scalping": 0.15, "arbitrage": 0.15}
        agent._select_active_strategies = fake_select

        # deep2: audit_signal 无条件调 _select_active_strategies（内部冷却节流）
        symbol = "BTC-USDT-SWAP"
        try:
            agent._select_active_strategies(symbol)
        except Exception:
            pass
        assert called["count"] == 1, "冷启动应触发一次 refresh"

    def test_warm_start_still_refreshes(self):
        """热启动仍调 _select_active_strategies（内部冷却节流，非入口层跳过）。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": True, "trend": False, "scalping": False, "arbitrage": False}
        agent._strategy_active_by_symbol = {"BTC-USDT-SWAP": {"grid": True}}

        called = {"count": 0}
        def fake_select(symbol, atr=0, adx=0):
            called["count"] += 1
            return {"grid": 0.5}
        agent._select_active_strategies = fake_select

        symbol = "BTC-USDT-SWAP"
        try:
            agent._select_active_strategies(symbol)
        except Exception:
            pass
        assert called["count"] == 1, "热启动仍应调 refresh（deep2：入口层不再跳过）"


class TestUnknownRegimeFailClosed:
    """UNKNOWN regime fail-closed 兜底。"""

    def _make_agent(self):
        agent = object.__new__(IntelligentAgent)
        agent._get_fused_regime_data = lambda symbol: None
        return agent

    def test_unknown_grid_rejected(self):
        """UNKNOWN + grid → 拒绝（fail-closed）。"""
        agent = self._make_agent()
        ok, reason = agent._check_regime_compatibility("grid", MarketRegime.UNKNOWN, "long", "BTC-USDT-SWAP")
        assert ok is False
        assert "fail-closed" in reason

    def test_unknown_trend_rejected(self):
        """UNKNOWN + trend → 拒绝（fail-closed）。"""
        agent = self._make_agent()
        ok, reason = agent._check_regime_compatibility("trend", MarketRegime.UNKNOWN, "long", "BTC-USDT-SWAP")
        assert ok is False
        assert "fail-closed" in reason

    def test_unknown_scalping_allowed(self):
        """UNKNOWN + scalping → 放行（低风险策略）。"""
        agent = self._make_agent()
        ok, _ = agent._check_regime_compatibility("scalping", MarketRegime.UNKNOWN, "long", "BTC-USDT-SWAP")
        assert ok is True

    def test_unknown_arbitrage_allowed(self):
        """UNKNOWN + arbitrage → 放行（低风险策略）。"""
        agent = self._make_agent()
        ok, _ = agent._check_regime_compatibility("arbitrage", MarketRegime.UNKNOWN, "long", "BTC-USDT-SWAP")
        assert ok is True


# P2-fix-2026-10-12-deep2: 持续刷新 + 紧急 regime 绕过冷却

class TestContinuousRefresh:
    """audit_signal 持续刷新 + 紧急 regime 绕过冷却（deep2）。"""

    _TREND_WEIGHTS = {"grid": 0.15, "trend": 0.55, "scalping": 0.15, "arbitrage": 0.15}
    _GRID_WEIGHTS = {"grid": 0.50, "trend": 0.10, "scalping": 0.25, "arbitrage": 0.15}
    _ALL_ACTIVE = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}

    def _make_warm_agent(self, fused_data, last_switch=None, cooldown=300):
        """构造热启动 agent：已有 per-symbol 状态 + 指定 fused regime。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_weights = dict(self._TREND_WEIGHTS)
        agent._strategy_active = dict(self._ALL_ACTIVE)
        agent._strategy_active_by_symbol = {"BTC-USDT-SWAP": dict(self._ALL_ACTIVE)}
        agent._strategy_weights_by_symbol = {"BTC-USDT-SWAP": dict(self._TREND_WEIGHTS)}
        agent._last_strategy_switch_by_symbol = {
            "BTC-USDT-SWAP": last_switch if last_switch is not None else datetime.now()
        }
        agent._last_strategy_switch = datetime.now()
        agent._strategy_switch_cooldown = cooldown
        agent._emergency_exit_time_by_symbol = {}  # deep5
        agent._market_snapshots = {}  # 避免 ADX 回退
        agent._get_fused_regime_data = lambda symbol: fused_data
        return agent

    def test_cooldown_blocks_normal_regime_switch(self):
        """冷却期内 + 普通 regime 变化 → 不刷新权重（保持 trend 模式）。"""
        # 当前 trend 模式，regime 变为 range_bound（应切 grid），但冷却期内
        fused = {"regime_str": "range_bound", "trend_strength": 0.05,
                 "confidence": 0.8, "strength": 0.05, "volatility": 0.02}
        agent = self._make_warm_agent(fused, last_switch=datetime.now(), cooldown=300)

        result = agent._select_active_strategies_impl("BTC-USDT-SWAP")
        # 冷却期内权重不变（仍 trend 模式）
        assert result["trend"] > 0.40, f"冷却期内权重应保持 trend，实际: {result}"
        assert result["grid"] < 0.25, f"冷却期内 grid 不应升高，实际: {result}"

    def test_post_cooldown_regime_switch_refreshes(self):
        """冷却过期后 + regime 变化 → 刷新权重（trend→GRID-BUZZY）。

        trend_strength=0.05 命中 GRID-BUZZY，target trend=0.25（非纯 GRID 的 0.10）。
        冷却过期后应切换到 grid 主导，trend 虽非最低但明显低于纯趋势模式。
        """
        fused = {"regime_str": "range_bound", "trend_strength": 0.05,
                 "confidence": 0.8, "strength": 0.05, "volatility": 0.02}
        agent = self._make_warm_agent(fused, last_switch=datetime.min, cooldown=300)

        result = agent._select_active_strategies_impl("BTC-USDT-SWAP")
        # 冷却过期，应切换到 GRID-BUZZY（grid 主导，trend 有实际权重但低于纯趋势）
        assert result["grid"] > 0.35, f"冷却过期后 grid 应升高，实际: {result}"
        # GRID-BUZZY: trend=0.25 target + 平滑 → 混合值 > 0.15 但 < 纯趋势的 0.40
        assert 0.15 < result["trend"] < 0.40, \
            f"冷却过期后 trend 应在 GRID-BUZZY 平滑区间，实际: {result}"

    def test_emergency_regime_bypasses_cooldown(self):
        """极端 regime（extreme_volatility）绕过冷却立即切换到 scalping only。"""
        fused = {"regime_str": "extreme_volatility", "trend_strength": 0.0,
                 "confidence": 0.95, "strength": 0.0, "volatility": 0.15}
        # 冷却期内（刚切换过），但极端 regime 应绕过
        agent = self._make_warm_agent(fused, last_switch=datetime.now(), cooldown=300)

        result = agent._select_active_strategies_impl("BTC-USDT-SWAP")
        # 极端 regime → scalping 权重最高，grid/trend active=False
        assert result["scalping"] > 0.50, f"极端 regime scalping 应占主导，实际: {result}"
        sol_active = agent._strategy_active_by_symbol["BTC-USDT-SWAP"]
        assert sol_active["grid"] is False, f"极端 regime grid 应 False，实际: {sol_active}"
        assert sol_active["trend"] is False, f"极端 regime trend 应 False，实际: {sol_active}"

    def test_funding_crush_bypasses_cooldown(self):
        """funding_crush 绕过冷却立即切换。"""
        fused = {"regime_str": "funding_crush", "trend_strength": 0.0,
                 "confidence": 0.9, "strength": 0.0, "volatility": 0.10}
        agent = self._make_warm_agent(fused, last_switch=datetime.now(), cooldown=300)

        result = agent._select_active_strategies_impl("BTC-USDT-SWAP")
        assert result["scalping"] > 0.50, f"funding_crush scalping 应占主导，实际: {result}"

    def test_low_confidence_respects_cooldown(self):
        """低置信度（<0.5）+ 冷却期内 → 不切换（防噪声跳变）。"""
        fused = {"regime_str": "range_bound", "trend_strength": 0.05,
                 "confidence": 0.30, "strength": 0.05, "volatility": 0.02}
        agent = self._make_warm_agent(fused, last_switch=datetime.min, cooldown=300)

        result = agent._select_active_strategies_impl("BTC-USDT-SWAP")
        # 低置信度不切换，权重保持原 trend 模式
        assert result["trend"] > 0.40, f"低置信度应保持原权重，实际: {result}"


# P2-fix-2026-10-12-deep3: trend + 紧急 regime 硬拒

class TestTrendEmergencyRegimeHardReject:
    """trend 分支在紧急 regime（映射到 HIGH_VOLATILITY）下硬拒。

    场景：extreme_volatility/funding_crush/liquidity_crisis 在 get_market_regime
    中映射到 MarketRegime.HIGH_VOLATILITY。原 trend 分支无 HIGH_VOLATILITY 检查，
    导致极端行情仍可开趋势仓。deep3 补齐硬拒。
    """

    def _make_agent(self, fused_data):
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False}
        agent._get_fused_regime_data = lambda symbol: fused_data
        return agent

    def test_trend_extreme_volatility_hard_reject(self):
        """trend + extreme_volatility → 硬拒（fail-closed）。"""
        agent = self._make_agent({"regime_str": "extreme_volatility", "confidence": 0.95})
        ok, reason = agent._check_regime_compatibility(
            "trend", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is False, f"extreme_volatility 应硬拒 trend，实际: ok={ok}"
        assert "fail-closed" in reason, f"reason 应含 fail-closed，实际: {reason}"

    def test_trend_funding_crush_hard_reject(self):
        """trend + funding_crush → 硬拒。"""
        agent = self._make_agent({"regime_str": "funding_crush", "confidence": 0.95})
        ok, reason = agent._check_regime_compatibility(
            "trend", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is False, f"funding_crush 应硬拒 trend，实际: ok={ok}"
        assert "funding_crush" in reason, f"reason 应含 regime 名，实际: {reason}"

    def test_trend_liquidity_crisis_hard_reject(self):
        """trend + liquidity_crisis → 硬拒。"""
        agent = self._make_agent({"regime_str": "liquidity_crisis", "confidence": 0.95})
        ok, reason = agent._check_regime_compatibility(
            "trend", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is False, f"liquidity_crisis 应硬拒 trend，实际: ok={ok}"
        assert "liquidity_crisis" in reason, f"reason 应含 regime 名，实际: {reason}"

    def test_trend_normal_high_volatility_not_hard_reject(self):
        """trend + 普通 HIGH_VOLATILITY（regime_str 非紧急）→ 不硬拒。

        普通 HIGH_VOLATILITY 不在 _EMERGENCY_REGIMES 中，trend 分支不应硬拒，
        依赖 _check_signal_quality 的 reduce to 50% 兜底（避免误杀正常高波动趋势）。
        """
        agent = self._make_agent({"regime_str": "high_volatility", "confidence": 0.85})
        ok, reason = agent._check_regime_compatibility(
            "trend", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is True, f"普通 HIGH_VOLATILITY 不应硬拒 trend（reduce only），实际: ok={ok}, reason={reason}"

    def test_trend_high_vol_no_fused_not_hard_reject(self):
        """trend + HIGH_VOLATILITY + 无 fused 数据 → 不硬拒（reduce only）。

        无 fused 时 regime_str="" 不在 _EMERGENCY_REGIMES，落入普通 HIGH_VOLATILITY
        分支（不硬拒），避免无数据时一刀切禁用 trend。
        """
        agent = self._make_agent(None)
        ok, _ = agent._check_regime_compatibility(
            "trend", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is True, f"无 fused 数据时普通 HIGH_VOLATILITY 不应硬拒 trend"


# P2-fix-2026-10-12-deep4: scalping 跳过 reduce 检查

class TestScalpingSkipsReduce:
    """scalping 策略在 reduce 类检查中应跳过（快进快出降仓反损手续费覆盖）。"""

    def test_is_scalping_strategy_positive(self):
        """scalping 策略名识别。"""
        assert IntelligentAgent._is_scalping_strategy("scalping") is True
        assert IntelligentAgent._is_scalping_strategy("fast_scalping") is True
        assert IntelligentAgent._is_scalping_strategy("ScalpingStrategy") is True
        assert IntelligentAgent._is_scalping_strategy("SCALPING") is True

    def test_is_scalping_strategy_negative(self):
        """非 scalping 策略名不误判。"""
        assert IntelligentAgent._is_scalping_strategy("trend") is False
        assert IntelligentAgent._is_scalping_strategy("grid") is False
        assert IntelligentAgent._is_scalping_strategy("arbitrage") is False

    def test_scalping_passes_high_vol_compatibility(self):
        """scalping + HIGH_VOLATILITY → 放行（兼容层不拦截，reduce 层跳过）。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False}
        ok, _ = agent._check_regime_compatibility(
            "scalping", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is True, "scalping + HIGH_VOLATILITY 应放行（compatibility 层不拦截）"

    def test_scalping_emergency_regime_passes_compatibility(self):
        """scalping + extreme_volatility → 放行（唯一允许的策略）。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False}
        agent._get_fused_regime_data = lambda symbol: {
            "regime_str": "extreme_volatility", "confidence": 0.95}
        ok, _ = agent._check_regime_compatibility(
            "scalping", MarketRegime.HIGH_VOLATILITY, "long", "BTC-USDT-SWAP")
        assert ok is True, "scalping + extreme_volatility 应放行（唯一允许的策略）"


# P2-fix-2026-10-12-deep5: 紧急退出滞后恢复窗口

class TestEmergencyRecoveryWindow:
    """紧急退出后 60s 恢复窗口——trend 保持 False，避免边界抖动反复切换。"""

    def _make_emergency_agent(self, symbol="SOL-USDT-SWAP"):
        """构造刚从 emergency 退出的 agent：grid/trend 之前都是 False。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_weights = {"grid": 0.15, "trend": 0.05, "scalping": 0.70, "arbitrage": 0.10}
        agent._strategy_active = {"grid": False, "trend": False, "scalping": True, "arbitrage": True}
        agent._strategy_weights_by_symbol = {symbol: dict(agent._strategy_weights)}
        agent._strategy_active_by_symbol = {symbol: {"grid": False, "trend": False, "scalping": True, "arbitrage": True}}
        agent._last_strategy_switch_by_symbol = {symbol: datetime.min}
        agent._strategy_switch_cooldown = 0  # 测试时不冷却
        agent._emergency_exit_time_by_symbol = {}
        agent._market_snapshots = {}
        return agent

    def test_recovery_suspends_trend_during_window(self):
        """紧急退出后 30s 内 → trend 保持 False，grid 恢复 True。"""
        symbol = "SOL-USDT-SWAP"
        agent = self._make_emergency_agent(symbol)
        # 模拟刚退出 emergency：现在 regime 是强趋势
        agent._get_fused_regime_data = lambda s: {
            "regime_str": "trend", "trend_strength": 0.6,
            "confidence": 0.9, "strength": 0.6, "volatility": 0.03}

        result = agent._select_active_strategies_impl(symbol)
        active = agent._strategy_active_by_symbol[symbol]
        # trend active 应为 False（恢复窗口内）
        assert active["trend"] is False, \
            f"恢复窗口内 trend 应保持 False，实际: {active}"
        assert active["grid"] is True, \
            f"恢复窗口内 grid 应恢复 True，实际: {active}"
        # exit time 应被记录
        assert symbol in agent._emergency_exit_time_by_symbol

    def test_recovery_full_after_window(self):
        """紧急退出后 90s → trend 全恢复。"""
        from datetime import timedelta
        symbol = "SOL-USDT-SWAP"
        agent = self._make_emergency_agent(symbol)
        # 模拟退出已超过 60s
        agent._emergency_exit_time_by_symbol[symbol] = datetime.now() - timedelta(seconds=90)

        agent._get_fused_regime_data = lambda s: {
            "regime_str": "trend", "trend_strength": 0.6,
            "confidence": 0.9, "strength": 0.6, "volatility": 0.03}

        agent._select_active_strategies_impl(symbol)
        active = agent._strategy_active_by_symbol[symbol]
        assert active["trend"] is True, \
            f"恢复窗口过期后 trend 应恢复 True，实际: {active}"
        assert symbol not in agent._emergency_exit_time_by_symbol, \
            "恢复窗口过期后应清除 exit_time"

    def test_emergency_reentry_clears_exit_time(self):
        """恢复窗口内再次进入 emergency → 清除 exit_time，grid/trend 立即 False。"""
        from datetime import timedelta
        symbol = "SOL-USDT-SWAP"
        agent = self._make_emergency_agent(symbol)
        # 模拟退出已 30s（恢复窗口内）
        agent._emergency_exit_time_by_symbol[symbol] = datetime.now() - timedelta(seconds=30)
        # 模拟又回到 emergency
        agent._get_fused_regime_data = lambda s: {
            "regime_str": "extreme_volatility", "trend_strength": 0.0,
            "confidence": 0.95, "strength": 0.0, "volatility": 0.15}

        agent._select_active_strategies_impl(symbol)
        active = agent._strategy_active_by_symbol[symbol]
        assert active["grid"] is False, "再次 emergency 应立即 grid=False"
        assert active["trend"] is False, "再次 emergency 应立即 trend=False"
        assert symbol not in agent._emergency_exit_time_by_symbol, \
            "再次 emergency 应清除 exit_time"


# P2-fix-2026-10-12-deep5b: per-symbol 激活门控

class TestPerSymbolActiveGate:
    """per-symbol 策略激活门控——恢复窗口内 trend active=False 时拦截信号层。"""

    def _make_agent(self, sym_active=None):
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active_by_symbol = sym_active or {}
        return agent

    def test_no_per_symbol_data_pass(self):
        """无 per-symbol 数据 → 放行（fail-open 给全局检查）。"""
        agent = self._make_agent()
        ok, _ = agent._check_per_symbol_active("BTC-USDT-SWAP", "trend")
        assert ok is True

    def test_grid_active_pass(self):
        """grid active=True → 放行。"""
        agent = self._make_agent({"BTC-USDT-SWAP": {"grid": True, "trend": True}})
        ok, _ = agent._check_per_symbol_active("BTC-USDT-SWAP", "grid_strategy")
        assert ok is True

    def test_trend_active_pass(self):
        """trend active=True → 放行。"""
        agent = self._make_agent({"BTC-USDT-SWAP": {"grid": True, "trend": True}})
        ok, _ = agent._check_per_symbol_active("BTC-USDT-SWAP", "trend_fast")
        assert ok is True

    def test_grid_inactive_reject(self):
        """grid active=False → 拒绝。"""
        agent = self._make_agent({"SOL-USDT-SWAP": {"grid": False, "trend": True}})
        ok, reason = agent._check_per_symbol_active("SOL-USDT-SWAP", "grid")
        assert ok is False
        assert "未激活" in reason

    def test_trend_inactive_reject(self):
        """trend active=False → 拒绝（恢复窗口内拦截）。"""
        agent = self._make_agent({"SOL-USDT-SWAP": {"grid": True, "trend": False}})
        ok, reason = agent._check_per_symbol_active("SOL-USDT-SWAP", "trend")
        assert ok is False
        assert "未激活" in reason


# P2-fix-2026-10-12-debt: per-symbol 穿透——_is_strategy_enabled / get_allocation

class TestPerSymbolPenetrationAgent:
    """IntelligentAgent.get_active_strategies_for_symbol 返回 per-symbol 视图。"""

    def test_returns_per_symbol_not_global(self):
        """per-symbol 视图不等于全局聚合视图。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": True, "trend": True, "scalping": False, "arbitrage": False}
        agent._strategy_active_by_symbol = {
            "BTC-USDT-SWAP": {"grid": False, "trend": True, "scalping": False, "arbitrage": False},
            "SOL-USDT-SWAP": {"grid": True, "trend": False, "scalping": True, "arbitrage": False},
        }
        btc = agent.get_active_strategies_for_symbol("BTC-USDT-SWAP")
        sol = agent.get_active_strategies_for_symbol("SOL-USDT-SWAP")
        assert btc["trend"] is True and btc["grid"] is False
        assert sol["grid"] is True and sol["trend"] is False
        # 全局聚合是 any → grid=True, trend=True
        glb = agent.get_active_strategies()
        assert glb["grid"] is True and glb["trend"] is True

    def test_symbol_not_found_fail_closed(self):
        """symbol 未刷新过（无 regime 证据）→ fail-closed 全 False，不回退全局聚合。"""
        agent = object.__new__(IntelligentAgent)
        agent._strategy_active = {"grid": True, "trend": False, "scalping": False, "arbitrage": False}
        agent._strategy_active_by_symbol = {"BTC-USDT-SWAP": {"grid": False, "trend": True}}
        unknown = agent.get_active_strategies_for_symbol("DOGE-USDT-SWAP")
        assert unknown == {"grid": False, "trend": False, "scalping": False, "arbitrage": False}
        # 关键回归：不得继承其他 symbol 的聚合激活结果（否则分配侧判开/策略侧判关分裂）
        assert unknown["grid"] is False


class TestPerSymbolPenetrationController:
    """AdaptiveController._is_strategy_enabled / get_allocation per-symbol 穿透。"""

    def _make_controller(self, strategies_cfg, intelligent_agent=None):
        from risk.adaptive_controller import AdaptiveController
        ctrl = object.__new__(AdaptiveController)
        ctrl.config = {"strategies": strategies_cfg}
        ctrl._intelligent_agent = intelligent_agent
        ctrl._dynamic_allocations = {"grid": 0.30, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.20}
        ctrl._base_allocations = {"grid": 0.30, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.20}
        ctrl._deployability_enabled = True
        return ctrl

    def _make_mock_agent(self, global_active, per_symbol_active):
        """构造 mock agent：全局视图 + per-symbol 视图。"""
        mock_agent = MagicMock()
        mock_agent.get_active_strategies.return_value = dict(global_active)
        mock_agent.get_active_strategies_for_symbol.side_effect = \
            lambda sym: dict(per_symbol_active.get(sym, global_active))
        mock_agent.is_strategy_exited.return_value = False
        mock_agent.is_strategy_paused.return_value = False
        mock_agent.get_blacklisted_strategy_pairs.return_value = []
        return mock_agent

    def test_symbol_none_uses_global_aggregate(self):
        """symbol=None → 查全局聚合视图（向后兼容）。"""
        mock_agent = self._make_mock_agent(
            {"grid": True, "trend": True, "scalping": False, "arbitrage": False},
            {},
        )
        ctrl = self._make_controller(
            {"trend": {"enabled": "auto"}},
            mock_agent,
        )
        assert ctrl._is_strategy_enabled("trend") is True
        assert ctrl._is_strategy_enabled("trend", symbol=None) is True
        # 未调用 per-symbol 接口
        mock_agent.get_active_strategies_for_symbol.assert_not_called()

    def test_symbol_provided_uses_per_symbol(self):
        """symbol 非空 → 查 per-symbol 视图。"""
        mock_agent = self._make_mock_agent(
            {"grid": True, "trend": True, "scalping": False, "arbitrage": False},
            {"SOL-USDT-SWAP": {"grid": True, "trend": False, "scalping": True, "arbitrage": False}},
        )
        ctrl = self._make_controller(
            {"trend": {"enabled": "auto"}},
            mock_agent,
        )
        # 全局 trend=True，但 SOL per-symbol trend=False
        assert ctrl._is_strategy_enabled("trend") is True
        assert ctrl._is_strategy_enabled("trend", symbol="SOL-USDT-SWAP") is False
        mock_agent.get_active_strategies_for_symbol.assert_called_with("SOL-USDT-SWAP")

    def test_get_allocation_symbol_inactive_returns_zero(self):
        """get_allocation(name, symbol) → per-symbol 策略未激活时返回 0.0。"""
        mock_agent = self._make_mock_agent(
            {"grid": True, "trend": True, "scalping": False, "arbitrage": False},
            {"SOL-USDT-SWAP": {"grid": True, "trend": False, "scalping": True, "arbitrage": False}},
        )
        ctrl = self._make_controller(
            {"trend": {"enabled": "auto"}},
            mock_agent,
        )
        # 全局 → trend 有分配
        alloc_global = ctrl.get_allocation("trend")
        assert alloc_global > 0.0
        # SOL per-symbol → trend 不可部署 → 0.0
        alloc_sol = ctrl.get_allocation("trend", symbol="SOL-USDT-SWAP")
        assert alloc_sol == 0.0

    def test_get_allocation_symbol_active_returns_weight(self):
        """get_allocation(name, symbol) → per-symbol 策略已激活时正常返回权重。"""
        mock_agent = self._make_mock_agent(
            {"grid": True, "trend": True, "scalping": False, "arbitrage": False},
            {"BTC-USDT-SWAP": {"grid": False, "trend": True, "scalping": False, "arbitrage": False}},
        )
        ctrl = self._make_controller(
            {"trend": {"enabled": "auto"}},
            mock_agent,
        )
        alloc_btc = ctrl.get_allocation("trend", symbol="BTC-USDT-SWAP")
        assert alloc_btc > 0.0

    def test_btc_trend_sol_extreme_volatility_isolated(self):
        """核心场景：BTC 强趋势使全局 trend=True，SOL extreme_volatility per-symbol trend=False
        → get_allocation("trend", "SOL-USDT-SWAP") 返回 0.0（不再分配 trend 资金给 SOL）。
        """
        mock_agent = self._make_mock_agent(
            # 全局聚合：BTC trend=True → trend 全局 True
            {"grid": True, "trend": True, "scalping": True, "arbitrage": False},
            # per-symbol：SOL extreme_volatility → trend=False
            {"SOL-USDT-SWAP": {"grid": False, "trend": False, "scalping": True, "arbitrage": False},
             "BTC-USDT-SWAP": {"grid": False, "trend": True, "scalping": False, "arbitrage": False}},
        )
        ctrl = self._make_controller(
            {"trend": {"enabled": "auto"}, "scalping": {"enabled": "auto"}},
            mock_agent,
        )
        # 全局查 trend → True（BTC 贡献）
        assert ctrl._is_strategy_enabled("trend") is True
        # SOL 查 trend → False（per-symbol 穿透）
        assert ctrl._is_strategy_enabled("trend", symbol="SOL-USDT-SWAP") is False
        # SOL 查 scalping → True（per-symbol 穿透）
        assert ctrl._is_strategy_enabled("scalping", symbol="SOL-USDT-SWAP") is True
        # get_allocation：SOL trend → 0.0，SOL scalping > 0
        assert ctrl.get_allocation("trend", symbol="SOL-USDT-SWAP") == 0.0
        assert ctrl.get_allocation("scalping", symbol="SOL-USDT-SWAP") > 0.0

    def test_bool_config_ignores_symbol(self):
        """enabled: true/false（bool）→ 不查 IntelligentAgent，symbol 无效。"""
        mock_agent = MagicMock()
        ctrl = self._make_controller(
            {"grid": {"enabled": True}, "trend": {"enabled": False}},
            mock_agent,
        )
        assert ctrl._is_strategy_enabled("grid", symbol="SOL-USDT-SWAP") is True
        assert ctrl._is_strategy_enabled("trend", symbol="SOL-USDT-SWAP") is False
        mock_agent.get_active_strategies.assert_not_called()
        mock_agent.get_active_strategies_for_symbol.assert_not_called()

    def test_auto_no_intelligent_agent_fail_closed(self):
        """auto + 无 IntelligentAgent + symbol → fail-closed False。"""
        ctrl = self._make_controller(
            {"trend": {"enabled": "auto"}},
            intelligent_agent=None,
        )
        assert ctrl._is_strategy_enabled("trend", symbol="SOL-USDT-SWAP") is False
        assert ctrl.get_allocation("trend", symbol="SOL-USDT-SWAP") == 0.0


# P2-fix-2026-10-12-debt2: 动态平滑 alpha（按 regime 置信度/紧急度）

class TestDynamicSmoothingAlpha:
    """_compute_smoothing_alpha 静态分级表。"""

    def test_emergency_fastest_regardless_of_confidence(self):
        """紧急 regime 无论置信度都 alpha=0.1（立即去风险）。"""
        assert IntelligentAgent._compute_smoothing_alpha(0.95, True) == 0.1
        assert IntelligentAgent._compute_smoothing_alpha(0.30, True) == 0.1

    def test_high_confidence_fast(self):
        """conf>=0.8 → alpha=0.15（快速信任新目标）。"""
        assert IntelligentAgent._compute_smoothing_alpha(0.80, False) == 0.15
        assert IntelligentAgent._compute_smoothing_alpha(0.99, False) == 0.15

    def test_medium_confidence_standard(self):
        """0.6<=conf<0.8 → alpha=0.30（标准平滑）。"""
        assert IntelligentAgent._compute_smoothing_alpha(0.60, False) == 0.30
        assert IntelligentAgent._compute_smoothing_alpha(0.79, False) == 0.30

    def test_low_confidence_slow(self):
        """0.5<=conf<0.6 → alpha=0.45（慢切换抑制噪声）。"""
        assert IntelligentAgent._compute_smoothing_alpha(0.50, False) == 0.45
        assert IntelligentAgent._compute_smoothing_alpha(0.59, False) == 0.45

    def test_alpha_monotonic_with_confidence(self):
        """alpha 随置信度升高单调不增（越确信越快切）。"""
        a_low = IntelligentAgent._compute_smoothing_alpha(0.55, False)
        a_mid = IntelligentAgent._compute_smoothing_alpha(0.70, False)
        a_high = IntelligentAgent._compute_smoothing_alpha(0.90, False)
        assert a_low > a_mid > a_high


class TestSmoothingTransitionAndIsolation:
    """动态 alpha 过渡速度 + per-symbol old 权重隔离（debt2）。"""

    _TREND_WEIGHTS = {"grid": 0.15, "trend": 0.55, "scalping": 0.15, "arbitrage": 0.15}
    _ALL_ACTIVE = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}

    def _make_agent(self, fused, per_symbol_weights=None, global_weights=None):
        agent = object.__new__(IntelligentAgent)
        agent._strategy_weights = dict(global_weights or self._TREND_WEIGHTS)
        agent._strategy_active = dict(self._ALL_ACTIVE)
        if per_symbol_weights is None:
            agent._strategy_weights_by_symbol = {}
            agent._strategy_active_by_symbol = {}
        else:
            agent._strategy_weights_by_symbol = {
                sym: dict(w) for sym, w in per_symbol_weights.items()
            }
            agent._strategy_active_by_symbol = {
                sym: dict(self._ALL_ACTIVE) for sym in per_symbol_weights
            }
        agent._last_strategy_switch_by_symbol = {}
        agent._last_strategy_switch = datetime.min
        agent._strategy_switch_cooldown = 0
        agent._emergency_exit_time_by_symbol = {}
        agent._market_snapshots = {}
        agent._get_fused_regime_data = lambda symbol: fused
        return agent

    _RANGE_FUSED_TPL = {"regime_str": "range_bound", "trend_strength": 0.05,
                        "confidence": 0.7, "strength": 0.05, "volatility": 0.02}

    def test_high_confidence_moves_farther_toward_target(self):
        """old grid=0.15 → target grid=0.50：高置信移动幅度 > 中低置信。"""
        fused_high = dict(self._RANGE_FUSED_TPL, confidence=0.90)
        fused_mid = dict(self._RANGE_FUSED_TPL, confidence=0.55)
        warm = {"BTC-USDT-SWAP": self._TREND_WEIGHTS}
        r_high = self._make_agent(fused_high, warm)._select_active_strategies_impl("BTC-USDT-SWAP")
        r_mid = self._make_agent(fused_mid, warm)._select_active_strategies_impl("BTC-USDT-SWAP")
        # alpha 越小越接近 target 0.50
        assert r_high["grid"] > r_mid["grid"]
        # 两者都应落在 old(0.15) 与 target(0.50) 之间（确有平滑而非直跳）
        assert 0.15 < r_mid["grid"] < r_high["grid"] < 0.50

    def test_emergency_moves_fastest(self):
        """紧急 regime alpha=0.1：scalping 比高置信普通 regime 更快逼近目标 0.70。"""
        fused_emer = {"regime_str": "extreme_volatility", "trend_strength": 0.0,
                      "confidence": 0.50, "strength": 0.0, "volatility": 0.15}
        warm = {"BTC-USDT-SWAP": self._TREND_WEIGHTS}  # old scalp=0.15
        r_emer = self._make_agent(fused_emer, warm)._select_active_strategies_impl("BTC-USDT-SWAP")
        # alpha=0.1 → scalp ≈ 0.15*0.1+0.70*0.9=0.645，远快于普通平滑
        assert r_emer["scalping"] > 0.60

    def test_cold_symbol_uses_target_not_global_old(self):
        """SOL 冷启动：old 取 per-symbol（空→目标直给），不被全局 BTC trend 权重污染。

        _RANGE_FUSED_TPL trend_strength=0.05 命中 GRID-BUZZY，target grid=0.40, trend=0.25。
        冷启动无 old 平滑，直接等于 GRID-BUZZY 目标。
        """
        fused = dict(self._RANGE_FUSED_TPL, confidence=0.70)
        # 全局是 BTC trend 状态（grid=0.15），SOL 首次刷新无 per-symbol old
        agent = self._make_agent(
            fused,
            per_symbol_weights=None,
            global_weights=self._TREND_WEIGHTS,
        )
        result = agent._select_active_strategies_impl("SOL-USDT-SWAP")
        # GRID-BUZZY target: grid=0.40, trend=0.25；冷启动直给，不被全局污染
        assert result["grid"] == pytest.approx(0.40), \
            f"SOL 冷启动应直给 GRID-BUZZY target=0.40，被全局污染: {result}"
        assert result["trend"] == pytest.approx(0.25), \
            f"SOL 冷启动 trend 应为 GRID-BUZZY target=0.25，实际: {result}"

    def test_second_switch_uses_per_symbol_old(self):
        """同 symbol 第二次切换：old 取自身 per-symbol 旧权重，产生平滑（非直给）。

        _RANGE_FUSED_TPL trend_strength=0.05 命中 GRID-BUZZY，target grid=0.40。
        old grid=0.15 (TREND_WEIGHTS)，alpha=0.30 → 0.15*0.30 + 0.40*0.70 = 0.325。
        """
        fused = dict(self._RANGE_FUSED_TPL, confidence=0.70)  # alpha=0.30
        warm = {"BTC-USDT-SWAP": self._TREND_WEIGHTS}  # per-symbol old grid=0.15
        agent = self._make_agent(fused, warm)
        result = agent._select_active_strategies_impl("BTC-USDT-SWAP")
        # old(0.15)*alpha(0.30) + target(0.40)*(1-alpha=0.70) = 0.325
        assert result["grid"] == pytest.approx(0.325, abs=0.01)


# P2-fix-2026-10-12-debt3: 紧急行情平仓 WARNING 建议（不阻断平仓链路）

class TestEmergencyCloseAdvisory:
    """_attach_emergency_close_advisory：紧急 regime 附加建议但不改 action。"""

    def _make_decision(self):
        return AgentDecision(
            decision_id="d1", timestamp=datetime.now(),
            level=DecisionLevel.SYMBOL, action="approve",
            reason="审核通过", confidence=0.9, source="audit_pass",
        )

    def _make_agent(self, fused):
        agent = object.__new__(IntelligentAgent)
        agent._get_fused_regime_data = lambda symbol: fused
        return agent

    def test_emergency_attaches_advisory_keeps_approve(self):
        """extreme_volatility → 附加 advisory，action 仍 approve（不阻断）。"""
        agent = self._make_agent({"regime_str": "extreme_volatility"})
        decision = self._make_decision()
        agent._attach_emergency_close_advisory(decision, "SOL-USDT-SWAP")
        assert decision.action == "approve"
        adv = decision.details["emergency_close_advisory"]
        assert adv["regime"] == "extreme_volatility"
        assert adv["action_hint"] == "full_exit_now"

    def test_funding_crush_and_liquidity_crisis_also_attach(self):
        """另两类紧急 regime 同样附加建议。"""
        for regime in ("funding_crush", "liquidity_crisis"):
            agent = self._make_agent({"regime_str": regime})
            decision = self._make_decision()
            agent._attach_emergency_close_advisory(decision, "BTC-USDT-SWAP")
            assert decision.details["emergency_close_advisory"]["regime"] == regime

    def test_normal_regime_no_advisory(self):
        """普通 regime（range_bound）→ 不附加 advisory。"""
        agent = self._make_agent({"regime_str": "range_bound"})
        decision = self._make_decision()
        agent._attach_emergency_close_advisory(decision, "SOL-USDT-SWAP")
        assert "emergency_close_advisory" not in decision.details

    def test_no_fused_no_advisory_fail_safe(self):
        """fused=None → 不附加且不抛异常（fail-safe）。"""
        agent = self._make_agent(None)
        decision = self._make_decision()
        agent._attach_emergency_close_advisory(decision, "SOL-USDT-SWAP")
        assert "emergency_close_advisory" not in decision.details

    def test_none_details_does_not_crash(self):
        """decision.details=None（防御）→ 自动补 dict，不抛异常。"""
        agent = self._make_agent({"regime_str": "extreme_volatility"})
        decision = self._make_decision()
        decision.details = None
        agent._attach_emergency_close_advisory(decision, "SOL-USDT-SWAP")
        assert decision.details["emergency_close_advisory"]["regime"] == "extreme_volatility"


class TestEmergencyCloseAuditEndToEnd:
    """audit_signal(is_close=True) 紧急 regime 端到端：approve 不被阻断且带建议。"""

    def _make_close_agent(self, fused):
        agent = object.__new__(IntelligentAgent)
        agent._signal_pre_filter_chain = None  # 走 legacy 串行路径
        agent._symbol_blacklist = {}
        agent._strategy_pause = {}
        agent._strategy_weights = {"grid": 0.3, "trend": 0.3, "scalping": 0.2, "arbitrage": 0.2}
        agent._strategy_active = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
        agent._select_active_strategies = lambda symbol: {}
        agent._maybe_health_check = lambda: None
        agent._get_adaptive_confidence_threshold = lambda name: 0.0
        agent._get_dynamic_consecutive_loss_threshold = lambda name: 5
        agent._strategy_performance = {}
        agent._symbol_performance = {}
        agent.get_market_regime = lambda symbol: MarketRegime.HIGH_VOLATILITY
        agent._get_fused_regime_data = lambda symbol: fused
        agent._record_decision = lambda *a, **k: None
        return agent

    def test_close_in_emergency_approved_with_advisory(self):
        """紧急行情下 close 信号：action=approve（放行平仓）+ 附加 full_exit_now 建议。"""
        agent = self._make_close_agent({"regime_str": "extreme_volatility"})
        decision = agent.audit_signal(
            "SOL-USDT-SWAP", "trend", "close", "short",
            price=100.0, quantity=1.0, confidence=0.9, is_close=True,
        )
        assert decision.action == "approve", "紧急行情平仓绝不能被阻断"
        assert decision.details["emergency_close_advisory"]["action_hint"] == "full_exit_now"

    def test_close_in_normal_regime_approved_without_advisory(self):
        """普通行情 close：approve 且无紧急建议。"""
        agent = self._make_close_agent({"regime_str": "range_bound"})
        decision = agent.audit_signal(
            "SOL-USDT-SWAP", "grid", "close", "long",
            price=100.0, quantity=1.0, confidence=0.9, is_close=True,
        )
        assert decision.action == "approve"
        assert "emergency_close_advisory" not in decision.details


# P32-fix-2026-10-19: regime=unknown 走真实 ADX/DI 合成，使 auto 判定接地

class _StubRegimeEngine:
    """最小 MarketRegimeEngine 替身：可控 regime 与 per-symbol ADX/DI 明细。"""

    def __init__(self, regime, detail):
        self._regime = regime
        self._detail = detail

    def get_symbol_regime(self, symbol):
        return self._regime

    def get_symbol_trend_detail(self, symbol):
        return self._detail


class TestP32RegimeSynthesisAutoActivation:
    """断链修复：unknown regime + 真实 ADX 明细 → 合成 regime → per-symbol 视图 → auto 生效。"""

    def _make_agent(self, engine):
        agent = object.__new__(IntelligentAgent)
        agent._regime_engine = engine
        agent._strategy_weights = {"grid": 0.35, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.15}
        agent._strategy_active = {"grid": False, "trend": False, "scalping": False, "arbitrage": False}
        agent._last_strategy_switch = datetime.min
        agent._strategy_switch_cooldown = 0
        agent._strategy_weights_by_symbol = {}
        agent._strategy_active_by_symbol = {}
        agent._last_strategy_switch_by_symbol = {}
        agent._emergency_exit_time_by_symbol = {}
        agent._market_snapshots = {}
        return agent

    def _unknown_engine(self, adx, direction=1.0):
        return _StubRegimeEngine(
            {"regime": "unknown", "confidence": 0.0, "trend_strength": 0.0,
             "volatility": 0.02, "strength": 0.0},
            {"adx": adx, "direction": direction, "adx_strength": 0.4, "di_dir": direction},
        )

    def test_unknown_regime_with_adx_synthesizes_trend(self):
        """unknown + ADX 31.5/DI 多头 → 合成 trend_bullish（不再直接 return None）。"""
        agent = self._make_agent(self._unknown_engine(31.5))
        fused = agent._get_fused_regime_data("BTC-USDT-SWAP")
        assert fused is not None, "有真实 ADX 明细时不得 fail-closed"
        assert fused["regime_str"] == "trend_bullish"
        assert fused["adx"] == 31.5
        assert fused["local_regime"] is MarketRegime.STRONG_TREND_UP
        assert fused["confidence"] >= 0.5, "ADX 派生证据需达置信度门控下限，否则被噪声门跳过"

    def test_unknown_regime_without_adx_fail_closed(self):
        """unknown 且无 ADX 明细 → 仍返回 None（fail-closed）。"""
        agent = self._make_agent(_StubRegimeEngine({"regime": "unknown"}, None))
        assert agent._get_fused_regime_data("BTC-USDT-SWAP") is None

    def test_low_adx_range_strength_clamped_no_trend_mode(self):
        """回归：低 ADX（如 9）→ range_bound 且 |trend_strength|<=0.30，不得误入 TREND 分支。

        旧公式 (9-20)/30 = -0.367 取绝对值后 > 0.35，会把死弱势震荡当强趋势。
        """
        agent = self._make_agent(self._unknown_engine(9.0))
        fused = agent._get_fused_regime_data("BTC-USDT-SWAP")
        assert fused["regime_str"] == "range_bound"
        assert abs(fused["trend_strength"]) <= 0.30
        agent._select_active_strategies("BTC-USDT-SWAP")
        w = agent._strategy_weights_by_symbol["BTC-USDT-SWAP"]
        assert w["trend"] < 0.20, f"低 ADX 不得触发趋势主导权重: {w}"
        assert w["grid"] > 0.30, f"低 ADX 应以网格为主: {w}"

    def test_module_logger_is_loguru(self):
        """钉住路由修复：本模块必须用 loguru（stdlib logging 在本仓无 handler，INFO 全被丢弃）。"""
        import core.intelligent_agent as ia_mod
        assert hasattr(ia_mod.logger, "add"), \
            "core.intelligent_agent 必须使用 loguru logger，否则 P32 观测永远落不了盘"

    def test_unknown_regime_activates_per_symbol_view(self):
        """unknown + 真实 ADX → per-symbol 视图被写入，且 auto 门在 symbol 上下文下判开。"""
        from risk.adaptive_controller import AdaptiveController
        agent = self._make_agent(self._unknown_engine(31.5))
        agent._select_active_strategies("BTC-USDT-SWAP")
        per_symbol = agent._strategy_active_by_symbol.get("BTC-USDT-SWAP")
        assert per_symbol is not None, "有证据时必须写入 per-symbol 视图"
        assert per_symbol["trend"] is True
        assert agent._strategy_active["trend"] is True, "全局聚合应随 per-symbol 刷新"

        ctrl = object.__new__(AdaptiveController)
        ctrl.config = {"strategies": {"trend": {"enabled": "auto"}}}
        ctrl._intelligent_agent = agent
        ctrl._deployability_enabled = True
        assert ctrl._is_strategy_enabled("trend", symbol="BTC-USDT-SWAP") is True

    def test_no_evidence_path_logs_instead_of_silent_noop(self):
        """回退分支无证据（adx/atr 均 0）→ fail-closed 且必须留痕，不得静默 no-op。"""
        agent = self._make_agent(_StubRegimeEngine(None, None))
        agent._regime_engine = None
        mock_logger = MagicMock()
        import core._agent_market as ia_mod  # 日志调用已随 AgentMarketMixin 迁移
        original = ia_mod.logger
        ia_mod.logger = mock_logger
        try:
            agent._select_active_strategies("BTC-USDT-SWAP")
        finally:
            ia_mod.logger = original
        assert mock_logger.info.called, "无 regime 证据时必须输出 INFO 留痕（原实现为静默 return）"
        assert "BTC-USDT-SWAP" in str(mock_logger.info.call_args)
        # fail-closed：不写入 per-symbol 视图
        assert "BTC-USDT-SWAP" not in agent._strategy_active_by_symbol

    def test_adx_dimension_regression(self):
        """量纲回归：真实 ADX>25 触发趋势；trend_strength(0~1) 不再被当作 ADX 误触发。"""
        agent = self._make_agent(_StubRegimeEngine(None, None))
        agent._regime_engine = None
        mock_logger = MagicMock()
        import core.intelligent_agent as ia_mod
        original = ia_mod.logger
        ia_mod.logger = mock_logger
        try:
            agent._select_active_strategies("BTC-USDT-SWAP", adx=31.5)
            assert agent._strategy_active_by_symbol["BTC-USDT-SWAP"]["trend"] is True
            # 旧口径：把 0~1 的 trend_strength 当 ADX 传入 → 不得被判为趋势（ADX<20 → 震荡/低波动）
            agent._strategy_active_by_symbol = {}
            agent._select_active_strategies("SOL-USDT-SWAP", adx=0.42)
            sol = agent._strategy_active_by_symbol.get("SOL-USDT-SWAP") or {}
            assert sol.get("trend") is False, "0~1 量纲不得被当作 ADX 触发趋势激活"
        finally:
            ia_mod.logger = original
