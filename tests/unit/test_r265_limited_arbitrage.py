"""r265 有限套利（Limits to Arbitrage）约束层测试。

覆盖：净收益估算（资金费率/基差）、有限仓位预算、机会排序、健康快照、
信号层有限约束与过滤、资金费率候选排序执行、配置热更新。
"""
import asyncio
from collections import deque
from unittest.mock import AsyncMock, MagicMock

import pytest

from strategies.arbitrage._limited import (
    compute_limited_position,
    current_arbitrage_notional,
    estimate_basis_net,
    estimate_funding_net,
    evaluate_position_budget,
    limited_budget_snapshot,
    rank_limited_candidates,
)
from strategies.arbitrage_strategy import ArbitrageStrategy


# ── 净收益估算 ────────────────────────────────────────────────

def test_estimate_funding_net_uses_holding_settlements_and_costs():
    est = estimate_funding_net(
        0.003, 0.003, 1000.0,
        taker_fee=0.0005, slippage_pct=0.0005,
        max_hold_hours=16, min_net_profit_pct=0.0008,
    )
    # 16h / 8h = 2 次结算；预测同向再加 0.5 期
    assert est["settlements"] == 2
    assert est["gross"] == pytest.approx(0.003 * 1000 * 2 + 0.003 * 1000 * 0.5)
    assert est["cost_pct"] == pytest.approx(0.0005 * 4 + 0.0005 * 2)
    assert est["cost"] == pytest.approx(1000 * 0.003)
    assert est["net"] == pytest.approx(est["gross"] - est["cost"])
    assert est["net_pct"] == pytest.approx(est["net"] / 1000.0)
    assert est["passes"] is True


def test_estimate_funding_net_threshold_and_opposite_forecast():
    est = estimate_funding_net(
        0.0002, -0.0002, 1000.0,
        taker_fee=0.0005, slippage_pct=0.0005,
        max_hold_hours=16, min_net_profit_pct=0.0008,
    )
    # 反向预测不计 bonus；gross=0.0004*1000=0.4，cost=3.0 → 净负
    assert est["gross"] == pytest.approx(0.4)
    assert est["net"] < 0
    assert est["passes"] is False


def test_estimate_funding_net_fail_closed_on_bad_inputs():
    est = estimate_funding_net(float("nan"), 0.001, 1000.0, min_net_profit_pct=0.0)
    assert est["gross"] == 0.0
    assert est["passes"] is False
    assert estimate_funding_net(0.001, 0.001, 0.0)["passes"] is False


def test_estimate_basis_net_applies_convergence_haircut_and_costs():
    est = estimate_basis_net(
        0.01, 1000.0,
        taker_fee=0.0005, slippage_pct=0.0005,
        min_net_profit_pct=0.0008, convergence_ratio=0.7,
    )
    assert est["convergence_ratio"] == 0.7
    assert est["gross"] == pytest.approx(0.01 * 1000 * 0.7)
    assert est["cost"] == pytest.approx(3.0)
    assert est["net"] == pytest.approx(7.0 - 3.0)
    assert est["passes"] is True

    tiny = estimate_basis_net(
        0.001, 1000.0,
        taker_fee=0.0005, slippage_pct=0.0005,
        min_net_profit_pct=0.0008, convergence_ratio=0.7,
    )
    # 0.0007 gross_pct < 0.003 cost_pct → 拦截
    assert tiny["net"] < 0
    assert tiny["passes"] is False


def test_estimate_basis_net_clamps_convergence_ratio():
    assert estimate_basis_net(0.01, 1000.0, convergence_ratio=2.0)["convergence_ratio"] == 1.0
    assert estimate_basis_net(0.01, 1000.0, convergence_ratio=-1.0)["convergence_ratio"] == 0.0


# ── 有限仓位预算 ──────────────────────────────────────────────

def test_compute_limited_position_caps_by_symbol_and_total():
    # 单标的 cap=1000*0.25=250，总 cap=1000*0.6=600，已用 500 → 剩余 100
    res = compute_limited_position(
        400.0, total_capital=1000.0,
        max_symbol_notional_pct=0.25, max_total_notional_pct=0.60,
        current_total_notional=500.0, open_positions=1, max_concurrent=5,
        min_notional=5.0,
    )
    assert res["position"] == pytest.approx(100.0)
    assert res["blocked_reason"] is None
    assert res["caps"]["per_symbol_cap"] == pytest.approx(250.0)
    assert res["caps"]["total_cap"] == pytest.approx(600.0)
    assert res["caps"]["remaining_total"] == pytest.approx(100.0)
    assert res["utilization_after"] == pytest.approx(1.0)

    # 单标的 cap 生效
    res2 = compute_limited_position(
        400.0, total_capital=1000.0,
        max_symbol_notional_pct=0.25, max_total_notional_pct=0.60,
        current_total_notional=0.0, open_positions=0, max_concurrent=5,
        min_notional=5.0,
    )
    assert res2["position"] == pytest.approx(250.0)


def test_compute_limited_position_blocked_reasons():
    assert compute_limited_position(
        100.0, total_capital=1000.0, open_positions=5, max_concurrent=5,
    )["blocked_reason"] == "max_concurrent"
    assert compute_limited_position(
        100.0, total_capital=0.0,
    )["blocked_reason"] == "invalid_capital"
    assert compute_limited_position(
        100.0, total_capital=1000.0,
        max_total_notional_pct=0.60, current_total_notional=599.0,
        min_notional=5.0,
    )["blocked_reason"] == "total_notional_cap"
    assert compute_limited_position(
        100.0, total_capital=1000.0,
        max_symbol_notional_pct=0.004, min_notional=5.0,
    )["blocked_reason"] == "symbol_notional_cap"
    assert compute_limited_position(
        3.0, total_capital=1000.0, min_notional=5.0,
    )["blocked_reason"] == "below_min_notional"


def test_evaluate_position_budget_counts_only_open_positions():
    positions = {
        "A": {"status": "open", "quantity": 2.0, "entry_price": 100.0},
        "B": {"status": "closed", "quantity": 9.0, "entry_price": 100.0},
        "C": {"status": "open", "quantity_a": 1.0, "entry_price_a": 50.0},
        "bad": "not-a-dict",
    }
    assert current_arbitrage_notional(positions) == pytest.approx(250.0)
    res = evaluate_position_budget(
        1000.0, total_capital=1000.0, positions=positions,
        max_symbol_notional_pct=0.25, max_total_notional_pct=0.60,
        max_concurrent=5, min_notional=5.0,
    )
    assert res["open_positions"] == 2
    assert res["caps"]["remaining_total"] == pytest.approx(350.0)
    assert res["position"] == pytest.approx(250.0)


# ── 机会排序 ──────────────────────────────────────────────────

def test_rank_limited_candidates_orders_by_net_pct_then_score():
    candidates = [
        {"symbol": "CCC-USDT-SWAP", "net_pct": 0.002, "opportunity_score": 0.7, "passes": True},
        {"symbol": "AAA-USDT-SWAP", "net_pct": 0.004, "opportunity_score": 0.7, "passes": True},
        {"symbol": "BBB-USDT-SWAP", "net_pct": 0.004, "opportunity_score": 0.8, "passes": True},
        {"symbol": "BAD-USDT-SWAP", "net_pct": 0.01, "opportunity_score": 0.9, "passes": False},
        "not-a-dict",
    ]
    original_order = [c["symbol"] for c in candidates[:3]]
    ranked = rank_limited_candidates(candidates, 2)
    assert [r["symbol"] for r in ranked] == ["BBB-USDT-SWAP", "AAA-USDT-SWAP"]
    assert [c["symbol"] for c in candidates[:3]] == original_order  # 不修改输入顺序
    assert rank_limited_candidates(candidates, 0) == []


# ── 健康快照 ──────────────────────────────────────────────────

def test_limited_budget_snapshot_reports_budget_and_utilization():
    snap = limited_budget_snapshot(
        total_capital=1000.0,
        positions={
            "A": {"status": "open", "quantity": 2.0, "entry_price": 100.0},
            "B": {"status": "closed", "quantity": 5.0, "entry_price": 100.0},
        },
        max_symbol_notional_pct=0.25, max_total_notional_pct=0.60,
        max_concurrent=5, min_net_profit_pct=0.0008,
        slippage_pct=0.0005, basis_convergence_ratio=0.7,
    )
    assert snap["current_notional"] == pytest.approx(200.0)
    assert snap["total_notional_cap"] == pytest.approx(600.0)
    assert snap["per_symbol_notional_cap"] == pytest.approx(250.0)
    assert snap["remaining_notional"] == pytest.approx(400.0)
    assert snap["utilization"] == pytest.approx(200.0 / 600.0, abs=1e-4)
    assert snap["open_positions"] == 1
    assert snap["min_net_profit_pct"] == 0.0008
    assert snap["slippage_pct"] == 0.0005
    assert snap["basis_convergence_ratio"] == 0.7

    zero = limited_budget_snapshot(total_capital=0.0, positions={})
    assert zero["total_notional_cap"] == 0.0
    assert zero["utilization"] == 0.0


# ── 策略集成 ──────────────────────────────────────────────────

def _make_arb(**overrides):
    s = object.__new__(ArbitrageStrategy)
    s._enterprise_metrics = None
    s._enterprise_dispatcher = None
    s.config = {
        "strategies": {"arbitrage": {"enabled": True}},
        "trading": {
            "taker_fee_rate": 0.0005,
            "max_slippage_pct": 0.0015,
            "arbitrage_allocation": 0.15,
            "trading_capital_ratio": 0.8,
        },
        "currencies": {
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_symbols": ["SOL"],
            "tier3_symbols": [],
            "tier1_settings": {"position_limit": 0.30},
            "tier2_settings": {"position_limit": 0.40},
            "tier3_settings": {"position_limit": 0.50},
        },
    }
    s._enabled = True
    s._leverage = 3
    s._hedge_leverage = 3
    s._max_hold_hours = 16
    s._min_net_profit_pct = 0.0008
    s._taker_fee = 0.0005
    s._max_slippage = 0.0015
    s._adaptive_params = False
    s._adaptive_controller = None
    s._adaptive_kelly = MagicMock()
    s._risk_gate = None
    s._alert_integration = False
    s._alert_registry = None
    s._position_provider = None
    s._twap_executor = None
    s._positions = {}
    s._funding_history = {}
    s._basis_history = {}
    s._oi_history = {}
    s._volume_history = {}
    s._price_history = {}
    s._hedge_positions = {}
    s._total_fee_earned = {}
    s._rate_forecast_cache = {}
    s._market_regimes = {}
    s._atr_cache = {}
    s._emergency_stop = False
    s._last_hedge_failure = {}
    s._filter_stats = {}
    s._max_concurrent_arbitrage = 5
    s._consecutive_periods = 1
    s._rate_forecast_window = 4
    s._min_opportunity_score = 0.6
    s._risk_lock_quality_boost = 0.10
    s._max_symbol_notional_pct = 0.25
    s._max_total_notional_pct = 0.60
    s._limited_slippage_pct = 0.0005
    s._limited_basis_convergence_ratio = 0.7
    s._limited_min_notional = 5.0
    s._get_effective_capital = lambda: 1000.0
    s._get_allocation = lambda: 0.15
    s._calculate_kelly_position = lambda arb_type, base, symbol: base
    s.redis_cache = MagicMock()
    s.okx_client = MagicMock()
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def test_basis_signal_blocked_by_net_gate_records_filter():
    s = _make_arb()
    s.okx_client.get_ticker_async = AsyncMock(return_value={"last": 100.0})
    asyncio.run(s._generate_basis_signal(
        "BTC-USDT-SWAP", "long", 100.1, 100.0, 0.001, 0.7))
    assert s._filter_stats.get("net_earnings_insufficient") == 1
    s.redis_cache.publish_signal.assert_not_called()
    assert s._positions == {}


def test_basis_signal_blocked_by_limited_budget_before_net_gate():
    s = _make_arb()
    s._positions = {
        f"S{i}": {"status": "open", "quantity": 1.0, "entry_price": 10.0}
        for i in range(5)
    }
    asyncio.run(s._generate_basis_signal(
        "BTC-USDT-SWAP", "long", 101.0, 100.0, 0.01, 0.8))
    assert s._filter_stats.get("max_concurrent") == 1
    s.redis_cache.publish_signal.assert_not_called()


def test_funding_signal_blocked_by_limited_budget_before_ticker():
    s = _make_arb()
    s._positions = {
        f"S{i}": {"status": "open", "quantity": 1.0, "entry_price": 10.0}
        for i in range(5)
    }
    asyncio.run(s._generate_arbitrage_signal("BTC-USDT-SWAP", 0.005, 0.8))
    assert s._filter_stats.get("max_concurrent") == 1
    s.okx_client.get_ticker_async.assert_not_called()


def test_check_funding_rates_ranks_candidates_under_limited_slots():
    s = _make_arb(_max_concurrent_arbitrage=1)
    s._all_symbols = ["AAA-USDT-SWAP", "BBB-USDT-SWAP"]
    rates = {"AAA-USDT-SWAP": 0.002, "BBB-USDT-SWAP": 0.004}

    async def _funding(symbol):
        return {"fundingRate": rates[symbol], "openInterest": 1000.0}

    s.okx_client.get_funding_rate_async = AsyncMock(side_effect=_funding)
    s.okx_client.get_ticker_async = AsyncMock(
        return_value={"last": 100.0, "vol24h": 100000.0, "volCcy24h": 10000000.0})
    s._check_arbitrage_condition = AsyncMock(return_value=True)
    s._calculate_opportunity_score = lambda symbol, rate, arb_type, volume: 0.7
    s._dynamic_min_opportunity_score = lambda: 0.6
    calls = []

    async def _fake_generate(symbol, rate, score=0.0):
        calls.append(symbol)
        s._positions[symbol] = {
            "status": "open", "quantity": 1.0, "entry_price": 100.0,
            "arbitrage_type": "funding",
        }

    s._generate_arbitrage_signal = _fake_generate
    asyncio.run(s._check_funding_rates())
    # 有限 1 槽位：净收益率更高的 BBB 优先，且只开 1 个
    assert calls == ["BBB-USDT-SWAP"]
    assert list(s._positions) == ["BBB-USDT-SWAP"]


def test_check_funding_rates_filters_low_net_candidate():
    s = _make_arb(_max_concurrent_arbitrage=2)
    s._all_symbols = ["AAA-USDT-SWAP", "BBB-USDT-SWAP"]
    rates = {"AAA-USDT-SWAP": 0.00005, "BBB-USDT-SWAP": 0.004}

    async def _funding(symbol):
        return {"fundingRate": rates[symbol], "openInterest": 1000.0}

    s.okx_client.get_funding_rate_async = AsyncMock(side_effect=_funding)
    s.okx_client.get_ticker_async = AsyncMock(
        return_value={"last": 100.0, "vol24h": 100000.0, "volCcy24h": 10000000.0})
    s._check_arbitrage_condition = AsyncMock(return_value=True)
    s._calculate_opportunity_score = lambda symbol, rate, arb_type, volume: 0.7
    s._dynamic_min_opportunity_score = lambda: 0.6
    calls = []

    async def _fake_generate(symbol, rate, score=0.0):
        calls.append(symbol)
        s._positions[symbol] = {
            "status": "open", "quantity": 1.0, "entry_price": 100.0,
            "arbitrage_type": "funding",
        }

    s._generate_arbitrage_signal = _fake_generate
    asyncio.run(s._check_funding_rates())
    assert calls == ["BBB-USDT-SWAP"]
    assert s._filter_stats.get("net_earnings_insufficient") == 1


def test_get_health_exposes_limited_arbitrage_snapshot():
    s = _make_arb()
    s._positions = {
        "BTC-USDT-SWAP": {"status": "open", "quantity": 2.0, "entry_price": 100.0},
    }
    health = s.get_health()
    snap = health["limited_arbitrage"]
    assert snap["current_notional"] == pytest.approx(200.0)
    assert snap["total_notional_cap"] == pytest.approx(600.0)
    assert snap["per_symbol_notional_cap"] == pytest.approx(250.0)
    assert snap["open_positions"] == 1
    assert snap["max_concurrent"] == 5
    assert health["open_positions"] == 1


def test_update_config_hot_updates_limited_params():
    s = _make_arb()
    asyncio.run(s.update_config({
        "max_symbol_notional_pct": 0.3,
        "max_total_notional_pct": 0.5,
        "limited_slippage_pct": 0.0008,
        "limited_basis_convergence_ratio": 0.6,
        "limited_min_notional": 8.0,
    }))
    assert s._max_symbol_notional_pct == 0.3
    assert s._max_total_notional_pct == 0.5
    assert s._limited_slippage_pct == 0.0008
    assert s._limited_basis_convergence_ratio == 0.6
    assert s._limited_min_notional == 8.0
