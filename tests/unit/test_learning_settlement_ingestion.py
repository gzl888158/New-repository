import asyncio
import json
from unittest.mock import AsyncMock, Mock

from app.services.adaptive_learning.strategy_evolver import StrategyEvolver
from orchestration.scheduler._decision_loops import DecisionLoopsMixin


def _run(coro):
    return asyncio.run(coro)


def _loop_host(records):
    host = object.__new__(DecisionLoopsMixin)
    host.sqlite_storage = Mock()
    host.sqlite_storage.get_trade_records_by_status.return_value = records
    host.online_learner = Mock()
    host.online_learner.add_sample = AsyncMock()
    return host


def test_learning_ingests_only_settled_closed_records_once():
    host = _loop_host([
        {
            "id": "closed-1",
            "strategy_name": "grid",
            "symbol": "XRP-USDT-SWAP",
            "side": "short",
            "close_time": "2026-10-26T11:00:00",
            "pnl": 1.25,
            "margin": 5.0,
            "leverage": 3,
            "fees": 0.02,
            "slippage_cost": 0.01,
            "funding_cost": 0.0,
            "spread_cost": 0.01,
        },
        {
            "id": "incomplete",
            "strategy_name": "grid",
            "close_time": None,
            "pnl": 10.0,
        },
    ])

    assert _run(host._ingest_closed_trade_learning_samples()) == 1
    assert host.online_learner.add_sample.await_count == 1
    kwargs = host.online_learner.add_sample.await_args.kwargs
    assert kwargs["actuals"] == {"realized_pnl": 1.25}
    assert kwargs["predictions"] == {}
    assert kwargs["outcome"]["settled"] is True
    assert _run(host._ingest_closed_trade_learning_samples()) == 0


def test_learning_rejects_non_finite_settled_records():
    host = _loop_host([
        {
            "id": "bad",
            "strategy_name": "grid",
            "close_time": "2026-10-26T11:00:00",
            "pnl": float("nan"),
        }
    ])

    assert _run(host._ingest_closed_trade_learning_samples()) == 0
    host.online_learner.add_sample.assert_not_awaited()


def test_strategy_evolution_result_is_candidate_only(tmp_path):
    candidate_path = tmp_path / "candidates.json"
    evolver = StrategyEvolver({
        "strategy_evolver": {
            "evolution_strategy": "gradient",
            "generations": 1,
            "candidate_only": True,
            "candidate_path": str(candidate_path),
        }
    })
    evolver.register_strategy(
        "grid",
        {"spacing": {"min": 0.01, "max": 0.02, "step": 0.001}},
        fitness_function=lambda params: params["spacing"],
    )

    result = _run(evolver.evolve("grid"))

    assert result["status"] == "success"
    assert result["deployment_mode"] == "candidate_only"
    assert result["candidate_status"] == "pending_validation"
    persisted = json.loads(candidate_path.read_text(encoding="utf-8"))
    candidate = persisted["candidates"][0]
    assert candidate["candidate_id"] == result["candidate_id"]
    assert candidate["status"] == "pending_validation"
    assert candidate["fitness_evidence"] == "registered_fitness_function"
    assert candidate["required_validations"] == [
        "historical_replay",
        "shadow_window",
        "risk_cost_drawdown_gate",
        "human_approval",
    ]


def test_strategy_evolution_rejects_missing_replay_fitness(tmp_path):
    candidate_path = tmp_path / "candidates.json"
    evolver = StrategyEvolver({
        "strategy_evolver": {
            "evolution_strategy": "gradient",
            "generations": 1,
            "candidate_only": True,
            "candidate_path": str(candidate_path),
        }
    })
    evolver.register_strategy(
        "grid",
        {"spacing": {"min": 0.01, "max": 0.02, "step": 0.001}},
    )

    result = _run(evolver.evolve("grid"))

    assert result["status"] == "validation_unavailable"
    assert "fitness function" in result["error"]
    assert not candidate_path.exists()


def test_performance_feedback_uses_new_settled_trades_and_equity_curve():
    host = _loop_host([
        {
            "id": "closed-1",
            "strategy_name": "grid",
            "close_time": "2026-10-26T11:00:00",
            "pnl": 1.25,
        }
    ])
    host.performance_feedback = Mock()
    host.performance_feedback.update = AsyncMock()
    host.equity_monitor = Mock()
    host.equity_monitor.get_equity_curve.return_value = [
        {"timestamp": "2026-10-26T10:00:00", "equity": 100.0},
        {"timestamp": "2026-10-26T11:00:00", "equity": 101.0},
    ]

    assert _run(host._update_settled_performance_feedback()) == 1
    kwargs = host.performance_feedback.update.await_args.kwargs
    assert kwargs["strategy"] == "all"
    assert kwargs["trades"][0]["id"] == "closed-1"
    assert kwargs["equity_curve"][-1]["equity"] == 101.0
    assert _run(host._update_settled_performance_feedback()) == 0
