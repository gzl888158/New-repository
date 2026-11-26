# -*- coding: utf-8 -*-
"""r89 A案签字件（#391：把 `spot_grid` 接进仲裁，只在 breakout/breakdown/reversal 降 0）。

运营者签字的口径逐条钉住：
1. 仲裁词表里有 `spot_grid`，且**映射到 `grid` 的同一判定**（不新增独立权重键＝不动归一化）；
2. 只有 `_regime_confirmed` 落在 `BREAKOUT_REGIMES` 时才把 spot_grid 的可部署性降 0；
3. 退出该 regime 后**自动恢复**（不引入任何需要人工复位的状态）；
4. **无 regime 证据 ⇒ 不拦**（否则 cold start / 未取证 symbol 会变成永久零放行，
   那比现状更糟，正是 r87 记下的 `enabled:'auto'` 禁忌的翻版）；
5. 不动任何阈值/超时/配置项。
"""
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from core.intelligent_agent import IntelligentTradingAgent as IntelligentAgent
from risk.adaptive_controller import AdaptiveController


def _agent(regime_confirmed=None, active=None):
    agent = object.__new__(IntelligentAgent)
    agent._regime_confirmed = dict(regime_confirmed or {})
    agent._strategy_active = dict(active if active is not None else {
        "grid": False, "trend": False, "scalping": False, "arbitrage": False,
    })
    agent._strategy_active_by_symbol = {}
    agent._strategy_weights_by_symbol = {}
    agent._last_strategy_switch_by_symbol = {}
    agent._last_strategy_switch = datetime.min
    agent._strategy_weights = {"grid": 0.35, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.15}
    return agent


class _LegacyAgent:
    """只实现改动前协议的 agent 替身：谓词方法不存在 ⇒ 接线必须降级为「不拦」。"""

    def is_strategy_exited(self, name):
        return False

    def is_strategy_paused(self, name):
        return False

    def get_blacklisted_strategy_pairs(self):
        return set()


class TestVocabulary:
    def test_initial_vocabulary_contains_spot_grid(self):
        """词表初值必须有 `spot_grid`：`_rebuild_strategy_active_global` 只遍历该字典的键，
        缺键＝仲裁对在焦策略永远取不到值（#391 的关节 b）。"""
        agent = _agent(active=None)
        agent._commit_strategy_weights("SUI-USDT-SWAP", datetime.now(),
                                      {"grid": 0.5, "trend": 0.1, "scalping": 0.2, "arbitrage": 0.2},
                                      {"grid": True, "trend": True, "scalping": True, "arbitrage": True})
        assert "spot_grid" in agent.get_active_strategies(),             f"仲裁词表仍无 spot_grid：{agent.get_active_strategies()}"

    def test_weights_vocabulary_untouched(self):
        """`_strategy_weights` 不得新增 `spot_grid`：加键会让 `_normalize_weights` 重归一化，
        静默改掉其余四个策略的权重＝资金面，超出签字范围。"""
        agent = _agent()
        agent._commit_strategy_weights("SUI-USDT-SWAP", datetime.now(),
                                      {"grid": 0.5, "trend": 0.1, "scalping": 0.2, "arbitrage": 0.2},
                                      {"grid": True, "trend": True, "scalping": True, "arbitrage": True})
        assert set(agent.get_strategy_weights()) == {"grid", "trend", "scalping", "arbitrage"},             f"策略权重表被扩了（会重归一化）：{agent.get_strategy_weights()}"

    def test_commit_mirrors_grid_verdict_onto_spot_grid(self):
        agent = _agent()
        active = {"grid": False, "trend": True, "scalping": False, "arbitrage": True}
        agent._commit_strategy_weights("SUI-USDT-SWAP", datetime.now(),
                                      {"grid": 0.1, "trend": 0.5, "scalping": 0.1, "arbitrage": 0.25},
                                      active)
        view = agent.get_active_strategies_for_symbol("SUI-USDT-SWAP")
        assert view["spot_grid"] == view["grid"] is False
        active2 = {"grid": True, "trend": True, "scalping": True, "arbitrage": True}
        agent._commit_strategy_weights("ETH-USDT-SWAP", datetime.now(),
                                       {"grid": 0.5, "trend": 0.1, "scalping": 0.2, "arbitrage": 0.2},
                                       active2)
        assert agent.get_active_strategies_for_symbol("ETH-USDT-SWAP")["spot_grid"] is True


class TestRegimeBlockPredicate:
    @pytest.mark.parametrize("regime", ["breakout", "breakdown", "reversal"])
    def test_blocks_only_the_three_confirmed_regimes(self, regime):
        agent = _agent({"SUI-USDT-SWAP": regime})
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is True

    @pytest.mark.parametrize("regime", [
        "range_bound", "trend_bullish", "trend_bearish", "low_volatility",
        "extreme_volatility", "funding_crush", "liquidity_crisis",
    ])
    def test_everything_else_does_not_block(self, regime):
        """极端 regime 不在签字范围内：那里 spot_grid 由既有 `regime_gate` 子串规则拦
        （`core/_agent_signal_checks.py:207`），本闸不得重复拦。"""
        agent = _agent({"SUI-USDT-SWAP": regime})
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False

    def test_no_evidence_does_not_block(self):
        """无 `_regime_confirmed` 记录（冷启动／未取证 symbol）⇒ 不拦，行为与改动前一致。"""
        agent = _agent({})
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False
        assert agent.is_spot_grid_regime_blocked() is False
        agent2 = _agent({"ARB-USDT-SWAP": "breakout"})
        assert agent2.is_spot_grid_regime_blocked("ETH-USDT-SWAP") is False

    def test_exit_restores_automatically(self):
        """退出 breakout：`_regime_confirmed` 被下一轮确认覆写即自动恢复，无人工复位。"""
        agent = _agent({"SUI-USDT-SWAP": "breakout"})
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is True
        agent._regime_confirmed["SUI-USDT-SWAP"] = "range_bound"
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False

    def test_global_view_is_per_symbol_not_or_of_others(self):
        """symbol=None 用聚合视图（任一 symbol 处于 breakout 族即视为在焦组合受拦），
        但绝不让「别的币 breakout」把「本币 range_bound」也拦掉。"""
        agent = _agent({"SUI-USDT-SWAP": "range_bound", "ARB-USDT-SWAP": "breakout"})
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False
        assert agent.is_spot_grid_regime_blocked() is True


class TestDeployabilityWiring:
    def _ctrl(self, regime_confirmed, symbol="SUI-USDT-SWAP"):
        ctrl = AdaptiveController.__new__(AdaptiveController)
        ctrl._deployability_enabled = True
        ctrl._deployability_exited_factor = 0.0
        ctrl._deployability_paused_factor = 0.15
        ctrl._deployability_blacklist_pair_penalty = 0.12
        ctrl._deployability_max_blacklist_penalty = 0.7
        ctrl.config = {"strategies": {"spot_grid": {"enabled": True},
                                      "grid": {"enabled": "auto"},
                                      "trend": {"enabled": True}}}
        ctrl._base_allocations = {"spot_grid": 0.20, "grid": 0.20, "trend": 0.20}
        ctrl._dynamic_allocations = {"spot_grid": 0.20, "grid": 0.20, "trend": 0.20}
        agent = _agent(regime_confirmed, active={"grid": True, "trend": True,
                                                 "scalping": True, "arbitrage": True,
                                                 "spot_grid": True})
        agent.is_strategy_exited = lambda name: False
        agent.is_strategy_paused = lambda name: False
        agent.get_blacklisted_strategy_pairs = lambda: set()
        ctrl._intelligent_agent = agent
        return ctrl

    def test_spot_grid_allocation_zeroed_in_breakout(self):
        ctrl = self._ctrl({"SUI-USDT-SWAP": "breakout"})
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == 0.0

    def test_spot_grid_allocation_kept_outside_breakout(self):
        ctrl = self._ctrl({"SUI-USDT-SWAP": "range_bound"})
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == pytest.approx(0.20)

    def test_no_evidence_keeps_today_behaviour(self):
        """关键回归：仲裁没意见时**必须**与改动前一致（0.20），否则就是新造的永久零放行。"""
        ctrl = self._ctrl({})
        assert ctrl.get_allocation("spot_grid", symbol="ETH-USDT-SWAP") == pytest.approx(0.20)

    def test_other_strategies_unaffected(self):
        """只接 spot_grid：trend 即便在 breakout 也不得被这闸降 0（超出签字范围）。"""
        ctrl = self._ctrl({"SUI-USDT-SWAP": "breakout"})
        assert ctrl.get_allocation("trend", symbol="SUI-USDT-SWAP") == pytest.approx(0.20)

    def test_predicate_failure_does_not_break_sizing(self):
        """仲裁侧异常（缺方法／脏状态）必须降级为「不拦」，不得让 sizing 抛错。"""
        ctrl = self._ctrl({"SUI-USDT-SWAP": "breakout"})
        ctrl._intelligent_agent.is_spot_grid_regime_blocked = MagicMock(side_effect=RuntimeError("x"))
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == pytest.approx(0.20)

    def test_agent_without_predicate_keeps_behaviour(self):
        """老 agent 对象（没有新方法）也不能把 spot_grid 打死。

        注：谓词挂在 mixin 类上，实例 `del` 不掉，所以这里换成「只实现旧协议」的替身，
        这才是热更新/回滚窗口里 agent 端少一个方法的真实形状。
        """
        ctrl = self._ctrl({"SUI-USDT-SWAP": "breakout"})
        ctrl._intelligent_agent = _LegacyAgent()
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == pytest.approx(0.20)

    def test_missing_predicate_on_real_agent_is_reachable(self):
        """谓词必须真的定义在 `AgentMarketMixin` 上（否则上一条替身测试通过＝生产端没接）。"""
        from core._agent_market import AgentMarketMixin

        assert callable(getattr(AgentMarketMixin, "is_spot_grid_regime_blocked", None))


class TestSpotGridPassesSymbol:
    def test_get_allocation_forwards_symbol(self):
        """`spot_grid_strategy` 原先不带 symbol 调 `get_allocation` ⇒ per-symbol 仲裁通道
        被绕开（关节 b 的第二半）。"""
        from strategies.spot_grid_strategy import SpotGridStrategy
        inst = SpotGridStrategy.__new__(SpotGridStrategy)
        calls = {}

        class _AC:
            def get_allocation(self, name, symbol=None):
                calls["name"], calls["symbol"] = name, symbol
                return 0.2

        inst._adaptive_controller = _AC()
        assert inst._get_allocation("SUI-USDT-SWAP") == 0.2
        assert calls == {"name": "spot_grid", "symbol": "SUI-USDT-SWAP"}

    def test_default_symbol_still_supported(self):
        from strategies.spot_grid_strategy import SpotGridStrategy
        inst = SpotGridStrategy.__new__(SpotGridStrategy)
        seen = {}

        class _AC:
            def get_allocation(self, name, symbol=None):
                seen["symbol"] = symbol
                return 0.1

        inst._adaptive_controller = _AC()
        inst._get_allocation()
        assert seen["symbol"] is None
