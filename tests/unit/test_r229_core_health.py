"""r229: scheduler telemetry parsing regressions observed in live logs.

- trend/ema_trend `_last_signal_time` maps symbols to datetime; heartbeat loop skipped it.
- RuleEngine maintenance read `matches` while real `get_rule_stats()` exposes
  `matched_count`, causing KeyError every cycle and silent loss of low-precision alerts.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from loguru import logger

from core.strategy_manager import StrategyLifecycle
from orchestration.scheduler import _decision_loops as loops
from orchestration.scheduler._core_health import (
    latest_strategy_signal_time, low_precision_rules, normalize_signal_time,
)


def test_datetime_dict_is_not_treated_as_empty():
    now = datetime.now()
    raw = {"ETH-USDT-SWAP": now - timedelta(seconds=500),
           "BTC-USDT-SWAP": now - timedelta(seconds=30)}
    assert latest_strategy_signal_time(raw) == now - timedelta(seconds=30)


def test_grid_float_dict_and_backward_compatible_strings():
    ts = 1798000000.0
    assert latest_strategy_signal_time({"SUI-USDT-SWAP": ts - 10, "_heartbeat": ts}) == \
        datetime.fromtimestamp(ts)
    aware = normalize_signal_time("2026-12-23T06:00:00Z")
    assert aware == datetime.fromisoformat("2026-12-23T06:00:00+00:00").astimezone().replace(tzinfo=None)
    assert aware == datetime(2026, 12, 23, 14, 0, 0)
    assert latest_strategy_signal_time({"ETH": None}) is None
    assert latest_strategy_signal_time({}) is None
    assert latest_strategy_signal_time(True) is None
    assert latest_strategy_signal_time("not-a-date") is None


def test_low_precision_rules_accepts_real_matched_count_schema_and_legacy_alias():
    stats = {
        "r1": {"matched_count": 51, "precision": 0.29, "avg_eval_latency_us": 10},
        "r2": {"matches": 60, "precision": 0.2, "avg_eval_latency_us": 10},
        "r3": {"matched_count": 50, "precision": 0.1, "avg_eval_latency_us": 10},
        "r4": {"matched_count": 500, "precision": 0.3, "avg_eval_latency_us": 10},
        "r5": {"matched_count": "bad", "precision": 0.1},
    }
    got = low_precision_rules(stats)
    assert got == [("r1", 0.29, 51), ("r2", 0.2, 60)]
    assert low_precision_rules(None) == []


class _WarnSink:
    def __init__(self):
        self.messages = []

    def __call__(self, message):
        self.messages.append(str(message))


@pytest.mark.asyncio
async def test_strategy_health_loop_checks_trend_datetime_heartbeat():
    class _StrategyManager:
        def __init__(self):
            self.instance = type("TrendLike", (), {
                "_last_signal_time": {"ETH-USDT-SWAP": datetime.now() - timedelta(seconds=500)},
            })()

        async def check_all_health(self):
            return {"summary": {}}

        def get_enabled_strategy_names(self):
            return ["trend"]

        def get_lifecycle_state(self, name):
            return StrategyLifecycle.RUNNING

        def get_instance(self, name):
            return self.instance

        def persist_state(self):
            return None

        async def process_pending_parameter_validations(self, **kwargs):
            return {}

    class _Dummy(loops.DecisionLoopsMixin):
        pass

    obj = _Dummy()
    obj.config = {"strategy_manager": {"health_check_interval_seconds": 0,
                                       "heartbeat_timeout_seconds": 120}}
    obj.strategy_manager = _StrategyManager()
    obj.trade_journal = MagicMock()
    obj.trade_journal.get_strategy_stats.return_value = {"total_trades": 0, "total_pnl": 0.0,
                                                          "win_rate": 0.0}
    real_cancel = asyncio.CancelledError
    calls = {"n": 0}

    async def fake_sleep(_interval):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise real_cancel()

    sink = _WarnSink()
    hid = logger.add(sink, level="WARNING", format="{message}")
    old_sleep = loops.asyncio.sleep
    loops.asyncio.sleep = fake_sleep
    try:
        await obj._strategy_manager_health_loop()
    finally:
        loops.asyncio.sleep = old_sleep
        logger.remove(hid)
    assert any("heartbeat timeout" in m and "trend" in m for m in sink.messages), sink.messages


@pytest.mark.asyncio
async def test_rule_maintenance_reports_low_precision_rules_without_keyerror():
    class _RuleEngine:
        def detect_conflicts(self):
            return []

        def get_cache_stats(self):
            return {"entries": 0}

        def get_rule_stats(self):
            return {"r229-low-precision": {"matched_count": 51, "precision": 0.29,
                                            "avg_eval_latency_us": 10.0}}

        def get_group_summary(self):
            return {"risk": {"total": 1, "enabled": 1, "total_matches": 51,
                             "total_evaluations": 100}}

        def get_engine_stats(self):
            return {"total_rules": 1, "enabled_rules": 1, "total_matches": 51}

    class _Dummy(loops.DecisionLoopsMixin):
        pass

    obj = _Dummy()
    obj.config = {"rule_engine": {"maintenance_interval_seconds": 0}}
    obj.rule_engine = _RuleEngine()
    real_cancel = asyncio.CancelledError
    calls = {"n": 0}

    async def fake_sleep(_interval):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise real_cancel()

    sink = _WarnSink()
    hid = logger.add(sink, level="WARNING", format="{message}")
    old_sleep = loops.asyncio.sleep
    loops.asyncio.sleep = fake_sleep
    try:
        await obj._rule_engine_maintenance_loop()
    finally:
        loops.asyncio.sleep = old_sleep
        logger.remove(hid)
    assert any("low precision" in m for m in sink.messages), sink.messages
    assert not any("RuleEngine stats error" in m for m in sink.messages), sink.messages


def test_quant_agi_orchestrator_accepts_scheduler_okx_client_injection(tmp_path):
    """r229：scheduler自12-08传入okx_client但构造器不接收，导致enabled orchestrator整组未装配。"""
    from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
    sentinel = object()
    orch = QuantAGIOrchestrator(
        config={"agi_orchestrator": {"state_path": str(tmp_path / "agi_state.json"),
                                     "decision_lineage": {"enabled": False}}},
        okx_client=sentinel,
    )
    assert orch.okx_client is sentinel


@pytest.mark.asyncio
async def test_empty_ghost_groups_short_circuit_without_lookup_noise():
    from execution.order_executor import OrderExecutor
    ex = OrderExecutor.__new__(OrderExecutor)
    assert await ex._close_ghosts_with_bill_backfill({}) == 0
