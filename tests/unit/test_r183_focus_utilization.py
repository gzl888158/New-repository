# -*- coding: utf-8 -*-
"""r183 —— 大量闲置资金：聚焦分配锁死修复 / 聚焦并发上限 / 帽感知目标 / 平仓幻影防护。

实盘只读取证（2026-12-16，pid 28528）：
  1. 聚焦策略生产力追踪锁死：ema_trend 聚焦时 BTC/ETH 信号被 symbol 门拒仍不断刷新
     `_strategy_signal_seen_at["ema_trend"]`；grid 的 XRP/池内信号被 strategy 门拒从不计入
     ⇒ FOCUS-ROTATE=0，15:10 后 0 次 accept，481.97U 闲置（利用率 0%）。
  2. single_position=true（最多 1 仓 ≈3U 保证金 ≈0.62%）与引擎 capacity_target
     （2 仓 ≈1.24%，且 1% 人工下限）矛盾 ⇒ 目标永不可达、引擎永久 boost_aggressive。
  3. 17:18:49 SUI 多单止损后，algo 平仓成交在 journal 无 open 记录时被
     `_open_position` 反向登记为 phantom short（margin 2.60），污染敞口与后续记账。
"""
import asyncio
import importlib.util
import json
import pathlib
import time
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
from core.capital_utilization_engine import CapitalUtilizationEngine, UtilizationAction
from core.trade_journal import TradeJournal

REPO = pathlib.Path(__file__).resolve().parents[2]
LIVE_EQUITY = 481.9749973331041  # 实盘 17:23 权益（只读快照）


@pytest.fixture(autouse=True)
def _sandbox_decision_log(tmp_path, monkeypatch):
    """evaluate_open 默认把 allocation_decision 追加到 data/（相对 cwd），
    回归时 cwd 落 tmp，杜绝向实盘 data/allocation_decisions.jsonl 写测试行。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _allocator(**overrides):
    cfg = {
        "focused_allocation": {
            "enabled": True,
            "nano_equity_threshold": 500.0,
            "focus_strategy": "auto",
            "focus_symbol": "XRP",
            "strategy_priority": ["grid", "ema_trend", "trend"],
            "symbol_priority": ["XRP", "SUI", "ARB", "ETH", "BTC"],
            "single_position": True,
            "focus_cache_ttl_sec": 60.0,
            "focus_switch_unproductive_sec": 300.0,
            "candidate_pool_mode": True,
            "candidate_pool": ["XRP", "SUI", "ARB"],
            **overrides,
        },
        "currencies": {"tier1_symbols": [
            "XRP-USDT-SWAP", "SUI-USDT-SWAP", "ARB-USDT-SWAP",
            "ETH-USDT-SWAP", "BTC-USDT-SWAP",
        ]},
        "strategies": {s: {"enabled": True} for s in ("grid", "ema_trend", "trend")},
        "trading": {"total_capital": 481.97},  # 专一模式（<= 500，等价实盘 481.97U）
    }
    return CapitalAdaptiveAllocator(cfg, account_manager=None)


# ─────────────────────────────────────────────────────────────
# ① 策略生产力追踪：只看「可行动」信号，可行动信号即时自愈聚焦
# ─────────────────────────────────────────────────────────────

class TestStrategyProductivityTracking:
    def test_non_actionable_symbol_does_not_refresh_strategy(self):
        alloc = _allocator()
        fresh = time.monotonic()
        alloc._strategy_signal_seen_at["ema_trend"] = fresh
        assert alloc.get_focused_strategy() == "ema_trend"

        allowed, reason = alloc.evaluate_open("BTC-USDT-SWAP", "ema_trend", 0)
        assert (allowed, reason) == (False, "symbol_not_focused")
        assert alloc._strategy_signal_seen_at["ema_trend"] == fresh, (
            "非聚焦/非池/非持仓币信号不得把策略刷成 productive（旧锁死根因）")
        assert alloc.get_focused_strategy() == "ema_trend"

    def test_actionable_grid_signal_breaks_ema_trend_lock(self):
        alloc = _allocator()
        alloc._strategy_signal_seen_at["ema_trend"] = time.monotonic()
        assert alloc.get_focused_strategy() == "ema_trend"

        allowed, reason = alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0)
        assert (allowed, reason) == (True, ""), "聚焦币上可行动的 grid 信号应自愈聚焦并放行"
        assert alloc.get_focused_strategy() == "grid"
        assert alloc._strategy_signal_seen_at["grid"] > 0

    def test_pool_symbol_signal_marks_grid_productive(self):
        alloc = _allocator(single_position=False)
        alloc._strategy_signal_seen_at["ema_trend"] = time.monotonic()
        allowed, reason = alloc.evaluate_open("SUI-USDT-SWAP", "grid", 0)
        assert (allowed, reason) == (True, "allow_pool")
        assert alloc.get_focused_strategy() == "grid"

    def test_explicit_focus_strategy_never_auto_switches(self):
        alloc = _allocator(focus_strategy="ema_trend")
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0) == (
            False, "strategy_not_focused")
        assert alloc.get_focused_strategy() == "ema_trend"


# ─────────────────────────────────────────────────────────────
# ② 聚焦层并发上限：single_position 与 max_open_positions 取更严者
# ─────────────────────────────────────────────────────────────

class TestFocusPositionLimit:
    def test_single_position_wins_over_larger_max(self):
        alloc = _allocator(focus_strategy="grid", single_position=True, max_open_positions=2)
        assert alloc.get_summary()["effective_position_limit"] == 1
        assert alloc.get_summary()["max_open_positions"] == 2
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 0) == (True, "")
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 1) == (
            False, "single_position_limit")

    def test_multi_position_limit_returns_dedicated_reason(self):
        alloc = _allocator(focus_strategy="grid", single_position=False, max_open_positions=2)
        assert alloc.get_summary()["effective_position_limit"] == 2
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 1) == (True, "")
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 2) == (
            False, "focus_position_limit")

    def test_zero_max_keeps_legacy_unbounded(self):
        alloc = _allocator(focus_strategy="grid", single_position=False)
        assert alloc.get_summary()["effective_position_limit"] == 0
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 5) == (True, "")

    def test_bypass_cannot_exceed_focus_limit(self):
        alloc = _allocator(focus_strategy="grid", single_position=False, max_open_positions=2,
                           focus_starve_sec=60.0, focus_starve_bypass_sec=30.0)
        alloc._focus_breaker._last_allow_at = time.monotonic() - 3600
        assert alloc.evaluate_open("SUI-USDT-SWAP", "grid", 2) == (
            False, "focus_position_limit")
        assert alloc.evaluate_open("SUI-USDT-SWAP", "grid", 1) == (True, "allow_pool")

    def test_bypass_respects_single_position(self):
        alloc = _allocator(focus_strategy="grid", single_position=True,
                           focus_starve_sec=60.0, focus_starve_bypass_sec=30.0)
        alloc._focus_breaker._last_allow_at = time.monotonic() - 3600
        assert alloc.evaluate_open("SUI-USDT-SWAP", "grid", 1) == (
            False, "single_position_limit")


class TestFocusLimitAudit:
    def test_focus_position_limit_logged_and_audit_maps_layer(self, tmp_path):
        alloc = _allocator(focus_strategy="grid", single_position=False, max_open_positions=2,
                           decision_log=str(tmp_path / "data" / "decisions.jsonl"))
        assert alloc.evaluate_open("XRP-USDT-SWAP", "grid", 2) == (
            False, "focus_position_limit")
        log_path = tmp_path / "data" / "decisions.jsonl"
        rows = [json.loads(line) for line in
                log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert rows[-1]["reason"] == "focus_position_limit"
        assert rows[-1]["mode"] == "focused"

        path = REPO / "scripts/ops/allocation_decision_audit.py"
        spec = importlib.util.spec_from_file_location("allocation_decision_audit_r183", path)
        audit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(audit)
        assert audit.REASON_LAYER_HINT["focus_position_limit"] == "capital_allocation"

        base = tmp_path / "base.json"
        base.write_text(json.dumps({
            "schema": "allocation_audit_baseline.v1",
            "by_layer": {"capital_allocation": 100},
            "by_reason": {},
        }), encoding="utf-8")
        stats = tmp_path / "stats.json"
        stats.write_text(json.dumps({"rejections": {
            "by_layer": {"capital_allocation": 101},
            "by_reason": {"capital_focus_focus_position_limit": 1},
        }}), encoding="utf-8")
        assert audit.verify(jsonl_path=str(log_path), stats_path=str(stats),
                            baseline_path=str(base)) == 0


# ─────────────────────────────────────────────────────────────
# ③ 引擎帽感知目标：聚焦有效并发 + 去掉 1% 人工下限
# ─────────────────────────────────────────────────────────────

def _engine_config(focus=None):
    cfg = {
        "trading": {
            "target_utilization": 0.85,
            "min_utilization": 0.50,
            "max_concurrent_positions": 2,
            "max_total_leverage": 2.0,
        },
        "adaptive_position_sizing": {"max_order_usdt": 6.0},
        "risk": {"max_single_order_absolute_usd": 6.0},
        "strategies": {"grid": {"max_order_notional_usdt": 6.0}},
    }
    if focus is not None:
        cfg["focused_allocation"] = {
            "enabled": True,
            "nano_equity_threshold": 500.0,
            "single_position": True,
            "max_open_positions": 0,
            **focus,
        }
    return cfg


class TestFocusedCapacityTarget:
    def test_single_position_target_is_reachable_below_old_one_percent_floor(self):
        eng = CapitalUtilizationEngine(_engine_config({}))
        target, notional = eng._compute_capacity_target(LIVE_EQUITY)
        assert notional == pytest.approx(6.0)
        assert target == pytest.approx(3.0 / LIVE_EQUITY)
        assert target < 0.01, "旧 max(0.01) 下限令单仓聚焦目标永不可达"

    def test_single_position_full_slot_is_hold_at_capacity(self):
        eng = CapitalUtilizationEngine(_engine_config({}))
        report = eng.analyze(
            total_equity=LIVE_EQUITY, used_margin=3.0, available=LIVE_EQUITY - 3.0,
            atr_ratio=1.0, session="european", deployed_notional=6.0)
        assert report.capacity_target == pytest.approx(3.0 / LIVE_EQUITY)
        assert report.recommended_action == UtilizationAction.HOLD

    def test_multi_position_focus_uses_configured_limit(self):
        eng = CapitalUtilizationEngine(_engine_config(
            {"single_position": False, "max_open_positions": 2}))
        target, notional = eng._compute_capacity_target(LIVE_EQUITY)
        assert notional == pytest.approx(12.0)
        assert target == pytest.approx(6.0 / LIVE_EQUITY)

    def test_single_position_still_caps_multi_position_config(self):
        eng = CapitalUtilizationEngine(_engine_config(
            {"single_position": True, "max_open_positions": 2}))
        target, notional = eng._compute_capacity_target(LIVE_EQUITY)
        assert notional == pytest.approx(6.0)
        assert target == pytest.approx(3.0 / LIVE_EQUITY)

    def test_above_nano_threshold_not_clamped_by_focus_limit(self):
        eng = CapitalUtilizationEngine(_engine_config({}))
        target, notional = eng._compute_capacity_target(1000.0)
        assert notional == pytest.approx(12.0)
        assert target == pytest.approx(6.0 / 1000.0)

    def test_legacy_config_without_focused_allocation_unchanged(self):
        eng = CapitalUtilizationEngine(_engine_config(None))
        target, notional = eng._compute_capacity_target(55.2949)
        assert notional == pytest.approx(12.0)
        assert target == pytest.approx(6.0 / 55.2949)


# ─────────────────────────────────────────────────────────────
# ④ algo 平仓成交：无开仓记录时不得反向造幻影仓
# ─────────────────────────────────────────────────────────────

def _make_journal(open_records=None):
    storage = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = []
    storage.get_connection.return_value = conn
    storage.get_all_open_records.return_value = open_records or []
    storage.get_latest_open_record.return_value = None
    config = {
        "trading": {
            "total_capital": LIVE_EQUITY,
            "trading_capital_ratio": 0.95,
            "grid_allocation": 1.0,
            "trend_allocation": 0.0,
            "min_hold_minutes": 0,
        },
    }
    return TradeJournal(config, storage, MagicMock()), storage


def _algo_close_fill(**overrides):
    fill = {
        "trade_id": "801050334",
        "symbol": "SUI-USDT-SWAP",
        "strategy_name": "grid",
        "direction": "sell",
        "price": 0.5209,
        "quantity": 10.0,
        "leverage": 2,
        "fees": 0.0026045,
        "signal_type": "grid_trade",
        "exit_reason": "stop_loss",
        "is_close": True,
    }
    fill.update(overrides)
    return fill


class TestAlgoClosePhantomGuard:
    @pytest.mark.asyncio
    async def test_is_close_fill_without_open_record_creates_no_phantom(self):
        journal, _ = _make_journal(open_records=[])
        equity_before = journal._current_equity
        await journal.record_fill(_algo_close_fill())
        assert "SUI-USDT-SWAP" not in journal._open_positions, "phantom short 不得登记"
        assert journal._trades == {}
        assert journal._current_equity == pytest.approx(equity_before)
        assert journal._total_fees_paid == 0.0
        assert journal._strategy_used_capital.get("grid", 0.0) == 0.0

    @pytest.mark.asyncio
    async def test_fill_without_is_close_keeps_legacy_open_behavior(self):
        journal, _ = _make_journal(open_records=[])
        await journal.record_fill(_algo_close_fill(is_close=False))
        assert "SUI-USDT-SWAP" in journal._open_positions
        assert journal._open_positions["SUI-USDT-SWAP"].direction == "short"

    @pytest.mark.asyncio
    async def test_is_close_fill_still_closes_existing_open_record(self):
        journal, storage = _make_journal(open_records=[])
        storage.get_all_open_records.return_value = [{
            "id": "4190021063839297537", "symbol": "SUI-USDT-SWAP", "strategy_name": "grid",
            "side": "long", "signal_type": "grid_trade", "quantity": 10.0, "price": 0.5358,
            "filled_price": 0.5358, "leverage": 2, "create_time": datetime.now().isoformat(),
        }]
        await journal.record_fill(_algo_close_fill(trade_id="4190021063839297537"))
        assert "SUI-USDT-SWAP" not in journal._open_positions
        assert "4190021063839297537" in journal._trades
        storage.update_trade_record.assert_called_once()
        assert storage.update_trade_record.call_args[0][1]["status"] == "closed"


class _FakeAlgoStorage:
    def get_all_open_records(self, symbol=None):
        return []


class _FakeAlgoJournal:
    def __init__(self):
        self.sqlite_storage = _FakeAlgoStorage()
        self.fills = []

    async def record_fill(self, fill_data):
        self.fills.append(dict(fill_data))


class _FakeCoinsClient:
    def contracts_to_coins(self, symbol, contracts):
        return contracts


class TestAlgoFillMarksClose:
    @pytest.mark.asyncio
    async def test_persist_algo_fill_marks_is_close_true(self):
        from core.conditional_order_manager import ConditionalOrderManager
        mgr = ConditionalOrderManager.__new__(ConditionalOrderManager)
        mgr._okx_client = _FakeCoinsClient()
        mgr._fill_quality_tracker = None
        mgr._trade_journal = _FakeAlgoJournal()
        mgr._exit_arbiter = None
        mgr._infer_strategy_for_symbol = lambda symbol: "grid"
        task = mgr._persist_algo_fill(
            "SUI-USDT-SWAP",
            {"algoId": "4190023015230844929", "side": "sell",
             "posSide": "long", "actualSide": "sl"},
            {"ordId": "4191294691696422917", "side": "sell", "accFillSz": "10",
             "avgPx": "0.5209", "fee": "-0.0026045", "pnl": "-0.1620",
             "tradeId": "801050334", "lever": "2"},
        )
        assert task is not None
        await asyncio.wait_for(task, timeout=5.0)
        assert len(mgr._trade_journal.fills) == 1
        fill = mgr._trade_journal.fills[0]
        assert fill["is_close"] is True
        assert fill["exit_reason"] == "stop_loss"
        assert fill["direction"] == "sell"
