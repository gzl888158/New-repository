"""r286 (P0-1): 占位策略（sync/manual_override/unknown/空）不得进入 AGI 指标链路。

实盘 2026-12-28 证据：sync 1 笔 -2.4756 进入 contribution → total_pnl=-2.4707、
total_trades=2，projection base case -0.9188/cycle、decision_memory total_pnl=-2.4707
全部被外部同步仓污染；learning_state 仍保留 sync 的峰值/健康度历史键。
"""
import json
from datetime import datetime, timedelta

from analysis.contribution_analyzer import ContributionAnalyzer
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


class _FakeSQLite:
    def __init__(self, records):
        self._records = records

    def get_trade_records_checked(self, limit=5000):
        return list(self._records), None

    def get_trade_records(self, limit=1000):
        return list(self._records)


class _FakeJournal:
    def get_active_positions(self):
        return [
            {"strategy_name": "sync", "unrealized_pnl": 5.0},
            {"strategy_name": "grid", "unrealized_pnl": 0.2},
            {"strategy_name": "manual_override", "unrealized_pnl": 3.0},
        ]


def _trade(tid, strategy, pnl, minutes_ago=5):
    return {
        "id": tid,
        "strategy_name": strategy,
        "pnl": pnl,
        "fee": 0.01,
        "status": "closed",
        "close_time": (datetime.now() - timedelta(minutes=minutes_ago)).isoformat(),
        "direction": "long",
        "exit_reason": "take_profit",
    }


def test_contribution_excludes_placeholder_strategies_from_pnl_and_timeline():
    records = [
        _trade("1", "sync", -2.4756),
        _trade("2", "manual_override", 1.0),
        _trade("3", "unknown", 0.5),
        _trade("4", "", 0.7),
        _trade("5", "grid", 0.0049),
        _trade("6", "ema_trend", -0.1),
    ]
    analyzer = ContributionAnalyzer(sqlite_storage=_FakeSQLite(records))
    snap = analyzer.analyze(window="24h")

    assert set(snap.strategies) == {"grid", "ema_trend"}
    assert "sync" not in snap.strategies and "manual_override" not in snap.strategies
    assert snap.total_pnl == round(0.0049 - 0.1, 4)
    assert snap.total_trades == 2
    assert snap.total_pnl > -2.0, "sync -2.4756 不得再污染策略总 PnL"

    timeline = analyzer.get_contribution_timeline(hours=24)
    names = {k for entry in timeline for k in entry["strategies"]}
    assert names == {"grid", "ema_trend"}
    assert all(abs(entry["total_pnl"]) < 2.0 for entry in timeline)


def test_unrealized_pnl_excludes_placeholder_strategies():
    analyzer = ContributionAnalyzer(trade_journal=_FakeJournal())
    upl = analyzer._get_unrealized_pnl_by_strategy()
    assert "sync" not in upl and "manual_override" not in upl
    assert upl == {"grid": 0.2}


def test_legacy_learning_state_clears_placeholder_history_and_pnl_baseline(tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({
        "learning_state": {
            "last_decision_total_pnl": -2.4707,
            "strategy_pnl_peak": {"sync": 0.02, "grid": 0.05},
            "param_adapt_last_cycle": {"sync": 7466, "grid": 7460},
            "strategy_health_history": {"sync": [50.0], "grid": [60.0]},
        },
        "decision_memory": [
            {"cycle": 7477, "total_pnl": -2.4707, "health_score": 0.0,
             "cycle_pnl": 0.0, "equity": 274.0, "regime": "range_bound"},
        ],
    }), encoding="utf-8")

    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(state_file),
        "learning": {"enabled": True},
    }})

    assert len(orch._decision_memory) == 0, "旧口径 decision_memory 不得带 -2.4707 进入新周期"
    assert orch._last_decision_total_pnl is None, "污染基线不得让首周期产生 +2.47 假跳升"
    assert "sync" not in orch._strategy_pnl_peak and "grid" in orch._strategy_pnl_peak
    assert "sync" not in orch._param_adapt_last_cycle
    assert "sync" not in orch._strategy_health_history

    ls = orch._serialize_learning_state()
    assert ls["strategy_scope_version"] == 2
    assert "sync" not in ls["strategy_pnl_peak"]


def test_version2_learning_state_roundtrip_restores_clean_memory(tmp_path):
    state_file = tmp_path / "state.json"
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(state_file),
        "learning": {"enabled": True},
    }})
    orch._last_decision_total_pnl = 12.3
    ls = orch._serialize_learning_state()
    state_file.write_text(json.dumps({
        "learning_state": ls,
        "decision_memory": [
            {"cycle": 10, "total_pnl": 12.3, "health_score": 70.0,
             "cycle_pnl": 1.0, "equity": 300.0, "regime": "range_bound"},
        ],
    }), encoding="utf-8")

    restored = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(state_file),
        "learning": {"enabled": True},
    }})
    assert len(restored._decision_memory) == 1
    assert restored._decision_memory[0]["total_pnl"] == 12.3
    assert restored._last_decision_total_pnl == 12.3
