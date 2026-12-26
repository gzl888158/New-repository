# -*- coding: utf-8 -*-
"""r89 A案签字件（#391：把 `spot_grid` 接进仲裁，只在 breakout/breakdown/reversal 降 0）。

运营者签字的口径逐条钉住：
1. 仲裁词表里有 `spot_grid`，且**映射到 `grid` 的同一判定**（不新增独立权重键＝不动归一化）；
2. 只有**当前 regime 读数**落在 `BREAKOUT_REGIMES` 时才把 spot_grid 的可部署性降 0；
3. 退出该 regime 后**自动恢复**（不引入任何需要人工复位的状态）；
4. **无 regime 证据 ⇒ 不拦**（否则 cold start / 未取证 symbol 会变成永久零放行，
   那比现状更糟，正是 r87 记下的 `enabled:'auto'` 禁忌的翻版）；
5. 不动任何阈值/超时/配置项。

**r89c 更正（#405）**：本文件初版把数据源写成 `_regime_confirmed`，而该 dict 在实盘永远为空
（`_apply_regime_hysteresis:293` 的缺键默认值＝比较对象本身 ⇒ 唯一写点 `:313` 不可达）
⇒ 谓词恒 False＝门禁是空的。数据源改为 agent 已持有的 `MarketRegimeEngine` 读数，
回退链与 `services/regime_gate.py:_resolve_regime_info` 一致（币种级可用则用，否则退全局），
归一化用同模块的 `REGIME_ALIASES`（一把尺，不另立词表）。`TestHysteresisDeadCode405`
把这条缺陷**按现状钉住**，将来真去修 #405 时该测试会红，逼改动者回看 A案数据源。
"""
from datetime import datetime

import pytest
from unittest.mock import MagicMock

from core.intelligent_agent import IntelligentTradingAgent as IntelligentAgent
from risk.adaptive_controller import AdaptiveController


class _Engine:
    """`MarketRegimeEngine` 替身：只提供谓词需要的两个纯内存读数（`get_symbol_regime`／`get_regime`）。

    语义按真引擎复刻：跟踪币 ⇒ `symbol_specific=True`；未跟踪币 ⇒ 回退全局基准且
    `symbol_specific=False`；`stale` 集合模拟 `is_symbol_data_fresh` 过期。
    """

    def __init__(self, symbol_regimes=None, global_regime="range_bound", stale=(),
                 no_symbol_api=False, raise_on_symbol=False, global_stale=False):
        self._symbol_regimes = dict(symbol_regimes or {})
        self._global = global_regime
        self._stale = set(stale)
        self._no_symbol_api = no_symbol_api
        self._raise_on_symbol = raise_on_symbol
        self._global_stale = global_stale
        self.symbol_calls = []
        self.global_calls = 0

    def get_symbol_regime(self, symbol, include_fusion=True):
        self.symbol_calls.append(symbol)
        if self._raise_on_symbol:
            raise RuntimeError("engine exploded")
        regime = self._symbol_regimes.get(symbol)
        if regime is None:
            return {"regime": self._global, "symbol_specific": False,
                    "data_stale": symbol in self._stale}
        return {"regime": regime, "symbol_specific": True, "data_stale": symbol in self._stale}

    def get_regime(self):
        self.global_calls += 1
        return {"regime": self._global, "data_stale": self._global_stale}


class _GlobalOnlyEngine:
    """老/降级引擎形状：没有 per-symbol API ⇒ 只能走全局尺，且不得把异常抛穿到 sizing。"""

    def __init__(self, global_regime="breakout"):
        self._global = global_regime
        self.global_calls = 0

    def get_regime(self):
        self.global_calls += 1
        return {"regime": self._global}


def _agent(engine=None, regime_confirmed=None, active=None):
    agent = object.__new__(IntelligentAgent)
    agent._regime_engine = engine
    agent._regime_confirmed = dict(regime_confirmed or {})
    agent._regime_proposed = {}
    agent._regime_proposed_since = {}
    agent._regime_hysteresis_sec = 180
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
    def test_blocks_only_the_three_regimes(self, regime):
        agent = _agent(_Engine({"SUI-USDT-SWAP": regime}))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is True

    @pytest.mark.parametrize("regime", [
        "range_bound", "trend_bullish", "trend_bearish", "low_volatility",
        "extreme_volatility", "funding_crush", "liquidity_crisis",
    ])
    def test_everything_else_does_not_block(self, regime):
        """极端 regime 不在签字范围内：那里 spot_grid 由既有 `regime_gate` 子串规则拦
        （`core/_agent_signal_checks.py:207`），本闸不得重复拦。"""
        agent = _agent(_Engine({"SUI-USDT-SWAP": regime}))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False

    def test_vocabulary_is_shared_with_regime_gate(self):
        """词表与归一化必须取自 `services/regime_gate`（一把尺），不得在 core 里另写一套。"""
        from services import regime_gate
        from core import _agent_market

        src = open(_agent_market.__file__, encoding="utf-8").read()
        body = src[src.index("def is_spot_grid_regime_blocked"):]
        body = body[:body.index("\n    def ") if "\n    def " in body else len(body)]
        assert "from services.regime_gate import" in body, "谓词未复用 regime_gate 词表"
        assert "BREAKOUT_REGIMES" in body and "REGIME_ALIASES" in body
        assert regime_gate.BREAKOUT_REGIMES == {"breakout", "breakdown", "reversal"}

    def test_alias_and_case_normalized_before_compare(self):
        """引擎给出别名口径（`trending_down`）或大写时，须先经 `REGIME_ALIASES` 归一再比。"""
        assert _agent(_Engine({"SUI-USDT": "BREAKOUT"})).is_spot_grid_regime_blocked("SUI-USDT") is True
        assert _agent(_Engine({"SUI-USDT": "trending_down"})).is_spot_grid_regime_blocked("SUI-USDT") is False
        assert _agent(_Engine({"SUI-USDT": "high_vol"})).is_spot_grid_regime_blocked("SUI-USDT") is False

    def test_untracked_symbol_falls_back_to_global_ruler(self):
        """现货对不在引擎跟踪列表（今日 `watching 7 symbols` 全是 -SWAP）⇒ 必须能退到全局尺，
        否则 A案对在焦组合 `spot_grid × SUI-USDT` 永远看不见 regime。"""
        agent = _agent(_Engine({"SUI-USDT-SWAP": "range_bound"}, global_regime="breakout"))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT") is True

    def test_stale_symbol_reading_is_not_used_as_symbol_evidence(self):
        """币种级读数 `data_stale=True` 时不得当作该币的证据（与 Hygiene-1 同向），退全局。"""
        agent = _agent(_Engine({"SUI-USDT-SWAP": "breakout"}, global_regime="range_bound",
                              stale={"SUI-USDT-SWAP"}))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False

    def test_fresh_symbol_reading_used_even_when_global_differs(self):
        agent = _agent(_Engine({"SUI-USDT-SWAP": "reversal"}, global_regime="range_bound"))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is True
        assert agent.is_spot_grid_regime_blocked("ARB-USDT-SWAP") is False

    def test_no_engine_does_not_block(self):
        """尺子缺失（未注入／降级）＝与改动前逐字节一致：不拦。"""
        agent = _agent(None)
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False
        assert agent.is_spot_grid_regime_blocked() is False

    def test_engine_without_symbol_api_degrades_to_global(self):
        """老引擎形状（没有 `get_symbol_regime`）不得抛穿；退全局尺后照常判定。"""
        agent = _agent(_GlobalOnlyEngine("breakout"))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT") is True
        agent2 = _agent(_GlobalOnlyEngine("range_bound"))
        assert agent2.is_spot_grid_regime_blocked("SUI-USDT") is False

    def test_engine_exception_degrades_to_not_blocked(self):
        agent = _agent(_Engine({"SUI-USDT-SWAP": "breakout"}, global_regime="range_bound",
                              raise_on_symbol=True))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False

    def test_stale_global_reading_is_not_evidence(self):
        """全局读数 `data_stale=True` 时同样不算证据（与币种级同口径）：宁可退回改动前行为，
        也不拿过期 regime 去归零可部署性。"""
        agent = _agent(_Engine({}, global_regime="breakout", global_stale=True))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT") is False
        assert agent.is_spot_grid_regime_blocked() is False

    def test_no_evidence_does_not_block(self):
        """既无币种级读数也无全局 regime（`unknown`）⇒ 不拦。"""
        agent = _agent(_Engine({}, global_regime="unknown"))
        assert agent.is_spot_grid_regime_blocked("SUI-USDT") is False
        assert agent.is_spot_grid_regime_blocked() is False

    def test_exit_restores_automatically(self):
        """退出 breakout：引擎下一轮读数变了即自动恢复，无人工复位、无残留状态。"""
        engine = _Engine({"SUI-USDT": "breakout"}, global_regime="breakout")
        agent = _agent(engine)
        assert agent.is_spot_grid_regime_blocked("SUI-USDT") is True
        engine._symbol_regimes["SUI-USDT"] = "range_bound"
        engine._global = "range_bound"
        assert agent.is_spot_grid_regime_blocked("SUI-USDT") is False

    def test_symbol_none_uses_global_ruler_only(self):
        """不带 symbol 的调用（allocator 侧）只看全局尺，不去猜任一币种级读数。"""
        agent = _agent(_Engine({"ARB-USDT-SWAP": "breakout"}, global_regime="range_bound"))
        assert agent.is_spot_grid_regime_blocked() is False
        agent2 = _agent(_Engine({}, global_regime="reversal"))
        assert agent2.is_spot_grid_regime_blocked() is True

    def test_predicate_reads_only_engine_caches(self):
        """谓词不得开 REST／不得轮询多币：一次调用最多碰一次引擎读数（sizing 在热路径上）。"""
        engine = _Engine({"SUI-USDT-SWAP": "breakout"})
        agent = _agent(engine)
        agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP")
        assert len(engine.symbol_calls) <= 1 and engine.global_calls <= 1

    def test_predicate_ignores_the_dead_confirmed_dict(self):
        """#405 反向钉：`_regime_confirmed` 里有 breakout 也不算证据——
        该 dict 全仓无可达写点，读它＝门禁恒假（初版 A案的真实缺陷，本测试改前必红）。"""
        agent = _agent(_Engine({"SUI-USDT-SWAP": "range_bound"}, global_regime="range_bound"),
                       regime_confirmed={"SUI-USDT-SWAP": "breakout"})
        assert agent.is_spot_grid_regime_blocked("SUI-USDT-SWAP") is False


class TestHysteresisSeeded405:
    def test_hysteresis_confirms_after_window(self, monkeypatch):
        """r267 修复 #405：首次见到 symbol 播种已确认 regime，新 regime 需持续满 180s 才确认；
        紧急 regime 立即确认并清理提议。A案谓词仍只读引擎即时读数，不受滞后影响。"""
        from core import _agent_market as mod

        clock = {"t": 1000.0}

        class _T:
            def time(self):
                return clock["t"]

        monkeypatch.setattr(mod, "time", _T())
        agent = _agent(_Engine({"SUI-USDT-SWAP": "range_bound"}))
        assert agent._apply_regime_hysteresis("SUI-USDT-SWAP", "range_bound", False) == "range_bound"
        assert agent._regime_confirmed["SUI-USDT-SWAP"] == "range_bound"

        clock["t"] += 10.0
        assert agent._apply_regime_hysteresis("SUI-USDT-SWAP", "breakout", False) == "range_bound"
        assert agent._regime_confirmed["SUI-USDT-SWAP"] == "range_bound"

        clock["t"] += 400.0
        assert agent._apply_regime_hysteresis("SUI-USDT-SWAP", "breakout", False) == "breakout"
        assert agent._regime_confirmed["SUI-USDT-SWAP"] == "breakout"

        assert agent._apply_regime_hysteresis("SUI-USDT-SWAP", "extreme_volatility", True) == "extreme_volatility"
        assert agent._regime_confirmed["SUI-USDT-SWAP"] == "extreme_volatility"
        assert "SUI-USDT-SWAP" not in agent._regime_proposed


class TestDeployabilityWiring:
    def _ctrl(self, engine, symbol="SUI-USDT-SWAP"):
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
        agent = _agent(engine, active={"grid": True, "trend": True,
                                       "scalping": True, "arbitrage": True,
                                       "spot_grid": True})
        agent.is_strategy_exited = lambda name: False
        agent.is_strategy_paused = lambda name: False
        agent.get_blacklisted_strategy_pairs = lambda: set()
        ctrl._intelligent_agent = agent
        return ctrl

    def test_spot_grid_allocation_zeroed_in_breakout(self):
        ctrl = self._ctrl(_Engine({"SUI-USDT-SWAP": "breakout"}))
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == 0.0

    def test_spot_grid_allocation_zeroed_via_global_fallback(self):
        """在焦组合的真实形状：`spot_grid × SUI-USDT`（现货，引擎未跟踪）⇒ 靠全局尺拦住。"""
        ctrl = self._ctrl(_Engine({}, global_regime="breakdown"), symbol="SUI-USDT")
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT") == 0.0

    def test_spot_grid_allocation_kept_outside_breakout(self):
        ctrl = self._ctrl(_Engine({"SUI-USDT-SWAP": "range_bound"}))
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == pytest.approx(0.20)

    def test_no_evidence_keeps_today_behaviour(self):
        """关键回归：仲裁没意见时**必须**与改动前一致（0.20），否则就是新造的永久零放行。"""
        ctrl = self._ctrl(_Engine({}, global_regime="unknown"))
        assert ctrl.get_allocation("spot_grid", symbol="ETH-USDT-SWAP") == pytest.approx(0.20)

    def test_no_agent_wiring_keeps_today_behaviour(self):
        ctrl = self._ctrl(_Engine({"SUI-USDT-SWAP": "breakout"}))
        ctrl._intelligent_agent = None
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == pytest.approx(0.20)

    def test_other_strategies_unaffected(self):
        """只接 spot_grid：其余策略在 breakout 与 range 两个对照下取值必须一字不差。"""
        hot = self._ctrl(_Engine({"SUI-USDT-SWAP": "breakout"}))
        calm = self._ctrl(_Engine({"SUI-USDT-SWAP": "range_bound"}))
        for name in ("trend", "grid", "scalping", "arbitrage"):
            assert hot.get_allocation(name, symbol="SUI-USDT-SWAP") ==                 calm.get_allocation(name, symbol="SUI-USDT-SWAP"), f"{name} 被这闸改变了取值＝超出签字范围"

    def test_predicate_failure_does_not_break_sizing(self):
        """仲裁侧异常（缺方法／脏状态）必须降级为「不拦」，不得让 sizing 抛错。"""
        ctrl = self._ctrl(_Engine({"SUI-USDT-SWAP": "breakout"}))
        ctrl._intelligent_agent.is_spot_grid_regime_blocked = MagicMock(side_effect=RuntimeError("x"))
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == pytest.approx(0.20)

    def test_agent_without_predicate_keeps_behaviour(self):
        """老 agent 对象（没有新方法）也不能把 spot_grid 打死。

        注：谓词挂在 mixin 类上，实例 `del` 不掉，所以这里换成「只实现旧协议」的替身，
        这才是热更新/回滚窗口里 agent 端少一个方法的真实形状。
        """
        ctrl = self._ctrl(_Engine({"SUI-USDT-SWAP": "breakout"}))
        ctrl._intelligent_agent = _LegacyAgent()
        assert ctrl.get_allocation("spot_grid", symbol="SUI-USDT-SWAP") == pytest.approx(0.20)

    def test_missing_predicate_on_real_agent_is_reachable(self):
        """谓词必须真的定义在 `AgentMarketMixin` 上（否则上一条替身测试通过＝生产端没接）。"""
        from core._agent_market import AgentMarketMixin

        assert callable(getattr(AgentMarketMixin, "is_spot_grid_regime_blocked", None))

    def test_block_evidence_line_is_not_funnel(self):
        """证据行不得写 `[FUNNEL]`（漏斗唯一写主是 `services/signal_processor`，加第二个写主＝重复计数）。"""
        from risk.adaptive_controller import AdaptiveController as AC
        import inspect

        src = inspect.getsource(AC._spot_grid_regime_blocked)
        assert "[SPOT_GRID_REGIME_BLOCK]" in src and '"[FUNNEL]' not in src, "证据行不得走 [FUNNEL] 前缀"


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
