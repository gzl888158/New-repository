"""对账回填的伪策略来源（bill_backfill / sync）不得被当成真实策略学习。

实盘表现：`trade_records.strategy_name` 里混着对账/回填写入的归因标签，智能体学习循环
把它们当策略做暂停/恢复/参数热更新，于是 `core.strategy_manager` 每轮打
「Strategy 'bill_backfill' not registered」ERROR，并把 `sync_position_multiplier`
这类假参数持久化进 learned_params，反过来再触发 hot_reload ERROR 噪声。
"""
import inspect

from core._agent_learning import AgentLearningMixin
from decision.churn_budget import PSEUDO_SOURCES


def _stats(count=60, wins=0, pnl=-5.0):
    return {"wins": wins, "losses": count - wins, "total_pnl": pnl, "count": count,
            "gross_profit": 0.0, "gross_loss": abs(pnl)}


class _StubAgent(AgentLearningMixin):
    """只实现 `_learn_strategy_adjustments` 依赖的属性与方法。"""

    def __init__(self):
        self._config = {"total_capital": 500.0}
        self._strategy_performance = {}
        self._strategy_pause = {}
        self._strategy_exit = {}
        self._auto_pause_hours = 24
        self._learned_params = {}
        self._adaptive_conf_cap = 0.6
        self._learning_epoch = 1
        self._consecutive_loss_small_account = 8
        self._consecutive_loss_medium_account = 6
        self._consecutive_loss_large_account = 5
        self.paused = []
        self.reinstituted = []

    def _get_dynamic_consecutive_loss_threshold(self, strategy_name):
        return 5

    def pause_strategy(self, strategy, reason, hours=24):
        self.paused.append(strategy)
        self._strategy_pause[strategy] = True

    def resume_strategy(self, strategy):
        return True

    def record_recovery_attempt(self, strategy):
        return None

    def _maybe_auto_reinstate(self, strategy):
        self.reinstituted.append(strategy)

    def is_in_reinstate_grace(self, strategy):
        return False

    def _make_blacklist_key(self, symbol, strategy_name):
        return f"{symbol}|{strategy_name}"

    def check_exit_conditions(self, *args, **kwargs):
        return False


class TestPseudoSourceExclusion:
    def test_pseudo_sources_never_reach_pause(self):
        """胜率 0%、60 笔——真实策略会被暂停，伪来源必须被跳过。"""
        agent = _StubAgent()
        stats = {name: _stats() for name in PSEUDO_SOURCES}
        agent._learn_strategy_adjustments(stats)
        assert agent.paused == []

    def test_real_strategy_still_pauses(self):
        """闸门不能把真实策略一起放过：同样条件的 trend 必须被暂停。"""
        agent = _StubAgent()
        agent._learn_strategy_adjustments({"trend": _stats()})
        assert agent.paused == ["trend"]

    def test_aggregation_still_counts_pseudo_rows(self):
        """币种维度统计不受影响（回填的盈亏确实发生在该币种上）。"""
        agent = _StubAgent()
        rows = [{"strategy_name": "sync", "symbol": "ETH-USDT", "pnl_usdt": -1.0,
                 "timestamp": "2026-11-14T10:00:00"}]
        strategy_stats, symbol_stats, _, _ = agent._aggregate_learning_stats(rows)
        assert strategy_stats["sync"]["count"] == 1
        assert symbol_stats["ETH-USDT"]["count"] == 1

    def test_learned_params_apply_skips_pseudo(self):
        """已持久化的 sync_position_multiplier 之类假键不得再走热更新。"""
        import orchestration.scheduler._decision_loops as dl
        src = inspect.getsource(dl.DecisionLoopsMixin._apply_learned_params)
        assert "PSEUDO_SOURCES" in src
        # #54 后键解析下沉到 split_learned_param_key；伪源跳过仍由 PSEUDO_SOURCES 守卫保证
        assert "strategy_name in PSEUDO_SOURCES" in src
        assert "split_learned_param_key" in src
