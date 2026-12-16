"""r180 立项修复批单测（① 超时已成交回填+写回分摊+Qty drift 裁剪；② SL 串行化/挂前重查；
③ TP/SL 净仓上限校验；④ 重复 deposit 记录与 Equity anomaly 收敛）。

覆盖矩阵：
  A. OrderExecutor._handle_order_timeout / _finalize_timeout_filled：
     交易所 state 非 canceled（filled/live/partially_filled）→ 成功路径补登记+后置记账；
     查询瞬时异常重查；canceled 且无同 symbol 持仓 → 重试；canceled 但同 symbol 有仓 → 已成交口径；
     无 clOrdId/详情缺 ordId → 旧版 PENDING fail-safe；post_trade 异常不阻断终态；_resolve_fill_info
     超量回填实际币数、终态 filled 报量不足保持下单量（r173 不缩单）、非终态部分成交写实际量。
  B. _order_tracking filled 分支超量按实际成交币数记账并透传回调；平仓无同策略 open 记录时
     回退跨策略 FIFO 并告警，写回命中真实 open 行 id。
  C. ConditionalOrderManager：algo 成交 FIFO 跨多条 open 记录分摊 pnl/fee（同策略优先、
     跳过 manual_close/closed、部分裁剪重算 margin、末条收残余、溢出告警、legacy storage 回退）；
     SL 按 (symbol,side) 串行化、挂前重查 has_sl（含 move_stop）、_check_existing_sl 价差口径；
     _cap_algo_qty_to_net 扣减同向同类在挂量；place_take_profit 分段不超净仓、update_take_profit
     replace_existing 不被旧 TP 占用余量阻塞且失败保旧；heartbeat 挂 SL 前 _has_active_order 守卫。
  D. EquityMonitor 账单划转合并近期启发式记录（不重复事件/回调/重锚）、_merge_duplicate_flow 边界、
     _collapse_duplicate_flows 折叠、_load_state 加载时折叠；PeriodBaselineReanchor 两通道小额差
     <0.01 跳过重锚（无 CRITICAL/无峰值漂移），大额仍按 r122 下移峰值；AdaptiveHealthMonitor
     _check_equity_anomaly 扣减窗口内折叠去重外部流。
  E. PnLReconciler 部分裁剪按 filled_price/leverage 重算 margin。
"""
import asyncio
import json
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, patch

import pytest
from loguru import logger

from core.conditional_order_manager import ConditionalOrderManager
from core.equity_monitor import EquityEventType, EquityMonitor
from core.local_client import LocalOKXClient
from execution.order_executor import OrderExecutor
from execution.order_lifecycle_manager import OrderStatus
from execution.order_queue import OrderQueue
from kernel.external_flow import PeriodBaselineReanchor
from risk._adaptive_health_monitor import AdaptiveHealthMonitorMixin
from risk.pnl_reconciler import PnLReconciler

SYM = "SUI-USDT-SWAP"
ARB = "ARB-USDT-SWAP"


@contextmanager
def _loguru_capture(level="DEBUG"):
    """临时挂一个 loguru sink（不干扰其他 handler），yield 消息列表。"""
    messages = []
    hid = logger.add(lambda m: messages.append(str(m)), level=level,
                     format="{level} | {message}")
    try:
        yield messages
    finally:
        logger.remove(hid)


# ═══════════════════════════════════════════════════════════════
# A. 超时但已成交订单终态回填
# ═══════════════════════════════════════════════════════════════

_SENTINEL = object()


def _timeout_ctx(**overrides):
    ctx = {
        "clordid": "CLR180A", "direction": "short", "pos_side": "short",
        "side": "buy", "order_type": "market", "signal_type": "close_short",
        "quantity": 10.0, "price": 1.0, "leverage": 10,
        "is_close_signal": True, "slippage_offset_applied": 0.002,
    }
    ctx.update(overrides)
    return ctx


def _timeout_order_data(include_clordid=False, qty=10.0):
    data = {
        "symbol": ARB, "direction": "short", "side": "buy", "price": 1.0,
        "quantity": qty, "leverage": 10, "strategy_name": "arbitrage",
        "signal_type": "close_short", "order_type": "market",
        "order_id": "ord_t180", "trace_id": "trc_t180",
    }
    if include_clordid:
        data["clOrdId"] = "CLR180A"
    return data


def _timeout_executor(get_order, positions=_SENTINEL):
    ex = object.__new__(OrderExecutor)
    ex.okx_client = Mock()
    ex.okx_client.get_order = (
        get_order if isinstance(get_order, Mock)
        else Mock(return_value=get_order)
    )
    ex._idempotency_enabled = True
    ex._get_positions_checked = Mock(
        return_value=([] if positions is _SENTINEL else positions)
    )
    ex._lifecycle_manager = MagicMock()
    ex._lifecycle_manager.record_error = AsyncMock()
    ex._lifecycle_manager.update_status = AsyncMock()
    ex._order_queue = MagicMock()
    ex._order_queue.update_order_status = AsyncMock()
    ex._order_queue.get_order_attempts = AsyncMock(return_value=1)
    ex._retry_order = AsyncMock()
    ex._record_symbol_fail = Mock()
    ex._circuit_breaker_record_failure = AsyncMock()
    ex._record_successful_submit = Mock()
    ex._run_post_trade = AsyncMock()
    return ex


@pytest.mark.asyncio
async def test_timeout_filled_finalizes_via_success_path():
    """OKX 查询 state=filled → 走成功路径补登记+后置记账，不标 FAILED、不重试。"""
    detail = {"ordId": "EX-FILL-1", "state": "filled", "accFillSz": "10"}
    ex = _timeout_executor(Mock(return_value=detail))
    order_data = _timeout_order_data(include_clordid=False)
    ctx = _timeout_ctx()

    await ex._handle_order_timeout(order_data, ARB, "arbitrage", "ord_t180", ctx=ctx)

    ex.okx_client.get_order.assert_called_once_with(ARB, "", "CLR180A")
    ex._lifecycle_manager.record_error.assert_awaited_once()
    err_args = ex._lifecycle_manager.record_error.await_args.args
    assert err_args[0] == "ord_t180" and err_args[1] == "TIMEOUT_BUT_FILLED"
    ex._lifecycle_manager.update_status.assert_not_awaited()
    ex._order_queue.update_order_status.assert_not_awaited()
    ex._retry_order.assert_not_awaited()
    ex._record_symbol_fail.assert_called_once_with(ARB, "timeout", "arbitrage")
    ex._circuit_breaker_record_failure.assert_awaited_once_with(
        ARB, "order_execution_timeout")

    ex._record_successful_submit.assert_called_once()
    a = ex._record_successful_submit.call_args.args
    assert a[0] is order_data
    assert a[1:8] == (ARB, "short", "short", "buy", "market", "close_short", "arbitrage")
    assert a[8] == pytest.approx(10.0)
    assert a[9] == pytest.approx(1.0) and a[10] == 10 and a[11] is True
    assert a[12] == "CLR180A" and a[13] == "EX-FILL-1"
    assert a[14] == pytest.approx(0.002)
    assert order_data["clOrdId"] == "CLR180A"

    ex._run_post_trade.assert_awaited_once()
    p = ex._run_post_trade.await_args.args
    assert p[0] is order_data and p[1] is ctx
    assert p[2] is detail and p[3] == "EX-FILL-1"


@pytest.mark.asyncio
async def test_timeout_query_transient_error_retries_once_then_finalizes(monkeypatch):
    """首次 get_order 异常 → 1s 后重查成功（state=live）→ 仍按已成交路径回填。"""
    get_order = Mock(side_effect=[RuntimeError("proxy timeout"),
                                  {"ordId": "EX-FILL-2", "state": "live"}])
    ex = _timeout_executor(get_order)
    sleeps = []

    async def _fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    await ex._handle_order_timeout(
        _timeout_order_data(), ARB, "arbitrage", "ord_t180", ctx=_timeout_ctx())

    assert get_order.call_count == 2
    assert sleeps == [1.0]
    ex._record_successful_submit.assert_called_once()
    assert ex._record_successful_submit.call_args.args[13] == "EX-FILL-2"
    ex._run_post_trade.assert_awaited_once()
    ex._retry_order.assert_not_awaited()
    ex._lifecycle_manager.update_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_no_exchange_evidence_fails_and_retries(monkeypatch):
    """两轮查询均无状态且无同 symbol 持仓 → fail-closed 标 FAILED 并重试。"""
    get_order = Mock(side_effect=[RuntimeError("api down"), None])
    ex = _timeout_executor(get_order, positions=[])
    sleeps = []

    async def _fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    order_data = _timeout_order_data()
    await ex._handle_order_timeout(order_data, ARB, "arbitrage", "ord_t180",
                                   ctx=_timeout_ctx())

    assert get_order.call_count == 2 and sleeps == [1.0]
    ex._lifecycle_manager.record_error.assert_awaited_once_with(
        "ord_t180", "TIMEOUT", "API call exceeded 15s limit")
    ex._lifecycle_manager.update_status.assert_awaited_once_with(
        "ord_t180", OrderStatus.FAILED)
    ex._order_queue.update_order_status.assert_awaited_once_with("ord_t180", "failed")
    ex._order_queue.get_order_attempts.assert_awaited_once_with("ord_t180")
    ex._retry_order.assert_awaited_once_with(order_data, 2)
    ex._record_successful_submit.assert_not_called()
    ex._run_post_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_canceled_without_position_retries():
    """交易所 state=canceled 且同 symbol 无持仓 → 未成交，标 FAILED 重试。"""
    ex = _timeout_executor(Mock(return_value={"ordId": "EX-CXL-1", "state": "canceled"}),
                           positions=[])
    await ex._handle_order_timeout(
        _timeout_order_data(), ARB, "arbitrage", "ord_t180", ctx=_timeout_ctx())

    ex._lifecycle_manager.update_status.assert_awaited_once_with(
        "ord_t180", OrderStatus.FAILED)
    ex._retry_order.assert_awaited_once()
    ex._record_successful_submit.assert_not_called()
    ex._run_post_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_canceled_but_same_symbol_position_exists_finalizes():
    """state=canceled 但同 symbol 持仓>0（可能为同笔已成交）→ 防重不重试，走成功终态。"""
    detail = {"ordId": "EX-CXL-2", "state": "canceled"}
    positions = [
        {"instId": "OTHER-USDT-SWAP", "pos": "5"},
        {"instId": ARB, "pos": "-3"},
    ]
    ex = _timeout_executor(Mock(return_value=detail), positions=positions)
    await ex._handle_order_timeout(
        _timeout_order_data(), ARB, "arbitrage", "ord_t180", ctx=_timeout_ctx())

    ex._retry_order.assert_not_awaited()
    ex._lifecycle_manager.update_status.assert_not_awaited()
    ex._record_successful_submit.assert_called_once()
    assert ex._record_successful_submit.call_args.args[13] == "EX-CXL-2"
    ex._run_post_trade.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_only_other_symbol_position_does_not_count_as_filled():
    """其他 symbol 有持仓不得误判为本单已成交（仍按 canceled 未成交重试）。"""
    ex = _timeout_executor(Mock(return_value={"ordId": "EX-CXL-3", "state": "canceled"}),
                           positions=[{"instId": "OTHER-USDT-SWAP", "pos": "5"}])
    await ex._handle_order_timeout(
        _timeout_order_data(), ARB, "arbitrage", "ord_t180", ctx=_timeout_ctx())

    ex._retry_order.assert_awaited_once()
    ex._record_successful_submit.assert_not_called()
    ex._lifecycle_manager.update_status.assert_awaited_once_with(
        "ord_t180", OrderStatus.FAILED)


@pytest.mark.asyncio
async def test_timeout_filled_legacy_without_ctx_keeps_pending_safe():
    """无 ctx/clOrdId 但持仓确认已成交：保旧 PENDING/executed 语义，不做无 ordId 补登记。"""
    ex = _timeout_executor(Mock(return_value=None),
                           positions=[{"instId": ARB, "pos": "2"}])
    with _loguru_capture() as logs:
        await ex._handle_order_timeout(
            _timeout_order_data(include_clordid=False), ARB, "arbitrage", "ord_t180",
            ctx=None)

    ex.okx_client.get_order.assert_not_called()
    ex._lifecycle_manager.record_error.assert_awaited_once()
    assert ex._lifecycle_manager.record_error.await_args.args[1] == "TIMEOUT_BUT_FILLED"
    ex._lifecycle_manager.update_status.assert_awaited_once_with(
        "ord_t180", OrderStatus.PENDING)
    ex._order_queue.update_order_status.assert_awaited_once_with("ord_t180", "executed")
    ex._record_successful_submit.assert_not_called()
    ex._run_post_trade.assert_not_awaited()
    ex._retry_order.assert_not_awaited()
    assert any("legacy PENDING" in m for m in logs)


@pytest.mark.asyncio
async def test_timeout_filled_missing_ordid_falls_back_to_legacy_pending():
    """ctx 存在但查询详情无 ordId → 不得伪造补登记，回落 PENDING 安全路径。"""
    ex = _timeout_executor(Mock(return_value={"state": "live"}), positions=[])
    await ex._handle_order_timeout(
        _timeout_order_data(), ARB, "arbitrage", "ord_t180", ctx=_timeout_ctx())

    ex._lifecycle_manager.record_error.assert_awaited_once()
    assert ex._lifecycle_manager.record_error.await_args.args[1] == "TIMEOUT_BUT_FILLED"
    ex._lifecycle_manager.update_status.assert_awaited_once_with(
        "ord_t180", OrderStatus.PENDING)
    ex._order_queue.update_order_status.assert_awaited_once_with("ord_t180", "executed")
    ex._record_successful_submit.assert_not_called()
    ex._run_post_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_filled_post_trade_exception_does_not_break_finalize():
    """后置记账抛异常：只记错误日志，成功终态补登记已生效且不向上抛出。"""
    ex = _timeout_executor(Mock(return_value={"ordId": "EX-FILL-3", "state": "filled"}))
    ex._run_post_trade = AsyncMock(side_effect=RuntimeError("post boom"))
    with _loguru_capture() as logs:
        await ex._handle_order_timeout(
            _timeout_order_data(), ARB, "arbitrage", "ord_t180", ctx=_timeout_ctx())

    ex._record_successful_submit.assert_called_once()
    assert ex._record_successful_submit.call_args.args[13] == "EX-FILL-3"
    ex._retry_order.assert_not_awaited()
    assert any("Post-execution block failed" in m for m in logs)


# ── _resolve_fill_info 成交口径 ──

def _fill_executor(coins_fn):
    ex = object.__new__(OrderExecutor)
    ex.okx_client = Mock()
    ex.okx_client.contracts_to_coins = Mock(side_effect=coins_fn)
    ex._exchange_api_timeout = 1.0
    return ex


@pytest.mark.asyncio
async def test_resolve_fill_info_overfill_writes_actual_coins():
    """reduceOnly 平仓向上取整：实际成交币数 > 下单量 → 以交易所实际成交为准。"""
    ex = _fill_executor(lambda symbol, contracts: contracts * 0.0105)
    order_data = {"quantity": 0.02}
    result = {"avgPx": "100", "fillSz": "2"}

    px, sz, state = await ex._resolve_fill_info(order_data, result, "market",
                                                "BTC-USDT-SWAP", "EX-OVER")

    assert px == pytest.approx(100.0) and sz == pytest.approx(2.0) and state == ""
    assert order_data["quantity"] == pytest.approx(0.021)
    assert order_data["entry_price"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_resolve_fill_info_terminal_underfill_keeps_requested_quantity(monkeypatch):
    """终态 filled 回报量不足：重查仍不足 → 保留下单量不缩单（r173 防账本少记）。"""
    ex = _fill_executor(lambda symbol, contracts: contracts * 0.01)
    details = {"avgPx": "100", "fillSz": "1", "accFillSz": "1", "state": "filled"}
    ex.okx_client.get_order_details = Mock(return_value=details)
    order_data = {"quantity": 0.02}
    sleeps = []

    async def _fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    with _loguru_capture() as logs:
        px, sz, state = await ex._resolve_fill_info(order_data, None, "limit",
                                                    "BTC-USDT-SWAP", "EX-UNDER")

    assert px == pytest.approx(100.0) and sz == pytest.approx(1.0)
    assert state == "filled"
    assert order_data["quantity"] == pytest.approx(0.02)
    # 首轮 poll 0.05 + 两轮终态重查 0.1/0.2
    assert sleeps == [0.05, 0.1, 0.2]
    assert ex.okx_client.get_order_details.call_count == 3
    assert any("keeping requested quantity" in m for m in logs)


@pytest.mark.asyncio
async def test_resolve_fill_info_non_terminal_partial_writes_actual_coins():
    """非终态部分成交（state 空）→ 按实际成交币数记录，不虚增。"""
    ex = _fill_executor(lambda symbol, contracts: contracts * 0.01)
    order_data = {"quantity": 0.02}
    result = {"avgPx": "100", "fillSz": "1"}

    px, sz, state = await ex._resolve_fill_info(order_data, result, "market",
                                                "BTC-USDT-SWAP", "EX-PART")

    assert px == pytest.approx(100.0) and sz == pytest.approx(1.0) and state == ""
    assert order_data["quantity"] == pytest.approx(0.01)


# ═══════════════════════════════════════════════════════════════
# B. _order_tracking filled 超量记账 + 平仓跨策略 FIFO
# ═══════════════════════════════════════════════════════════════

def _track_config():
    return {
        "execution": {
            "rate_limit": {"rest_requests_per_second": 10},
            "retry_attempts": 2,
            "slippage_tolerance": 0.01,
            "idempotency_enabled": False,
            "dead_letter_persistence": {"enabled": False},
        },
        "trading": {
            "total_capital": 100000.0,
            "taker_fee_rate": 0.0005,
            "max_concurrent_positions": 12,
        },
        "adaptive_tp_sl": {"enabled": False},
    }


def _track_executor():
    cfg = _track_config()
    client = LocalOKXClient({"symbols": ["BTC-USDT-SWAP"], "seed": 1}, seed=1)
    ex = OrderExecutor(cfg, client, MagicMock(), MagicMock())
    ex.set_order_queue(OrderQueue(cfg))
    return ex, client


class _RecordingOrderStore:
    def __init__(self):
        self.calls = []

    def transition_status(self, trace_id, new_status, exchange_order_id=None,
                          filled_quantity=None, **extra):
        self.calls.append({
            "trace_id": trace_id,
            "status": getattr(new_status, "value", str(new_status)),
            "filled_quantity": filled_quantity,
        })
        return True

    def set_exchange_order_id(self, *a, **k):
        return True


@pytest.mark.asyncio
async def test_tracking_filled_overfill_records_actual_coins_and_callback():
    """accFillSz 换算币数 > 下单量：终态落盘与成交回调均按实际成交币数记账。"""
    ex, client = _track_executor()
    captured = []
    ex._notify_fill_callbacks = lambda payload: captured.append(payload)
    client.get_order = Mock(return_value={
        "state": "filled", "avgPx": "30000", "accFillSz": "2",
        "fee": "-0.01", "pnl": "0",
    })
    trace_id = "trc_overfill_180"
    ex._active_orders["EXCH_OVER_1"] = {
        "symbol": "BTC-USDT-SWAP", "direction": "long", "side": "buy",
        "pos_side": "long", "price": 30000.0, "quantity": 0.01, "leverage": 10,
        "strategy_name": "grid", "signal_type": "grid_trade",
        "order_type": "market", "order_id": "ord_over_1", "trace_id": trace_id,
        "reduce_only": False, "filled_price": 0.0, "create_time": datetime.now(),
    }
    store = _RecordingOrderStore()
    ex._order_store = store

    await ex._track_active_orders()

    assert len(ex._active_orders) == 0
    call = [c for c in store.calls if c["trace_id"] == trace_id][-1]
    assert call["status"] == "filled"
    assert call["filled_quantity"] == pytest.approx(0.02)
    assert captured, "fill callback must be invoked"
    assert captured[-1]["filled_qty"] == pytest.approx(0.02)
    assert captured[-1]["quantity"] == pytest.approx(0.02)


@pytest.mark.asyncio
async def test_tracking_close_falls_back_to_cross_strategy_fifo_open_record():
    """平仓单同策略无 open 记录：回退跨策略最老 open 记录回写并告警 r180，不新建无主记录。"""
    ex, client = _track_executor()
    client.get_order = Mock(return_value={
        "state": "filled", "avgPx": "31000", "accFillSz": "1",
        "fee": "-0.02", "pnl": "5.0",
    })
    open_rec = {
        "id": "OPEN-CROSS-STRAT-01", "quantity": 0.01, "price": 29500.0,
        "filled_price": 30000.0, "pnl": 0.0, "fees": 0.0, "margin": 3.0,
    }
    storage = MagicMock()
    storage.get_latest_open_record = Mock(return_value=None)
    storage.get_oldest_open_record = Mock(
        side_effect=lambda symbol, strategy_name=None: (
            open_rec if strategy_name is None else None))
    storage.update_trade_record = Mock()
    ex.sqlite_storage = storage
    ex._active_orders["EXCH_CLOSE_1"] = {
        "symbol": "BTC-USDT-SWAP", "quantity": 0.01, "price": 31000.0,
        "leverage": 10, "strategy_name": "profit_lock", "signal_type": "take_profit",
        "pos_side": "long", "side": "sell", "direction": "long",
        "order_id": "ord_close_1", "trace_id": "trc_close_fb",
        "order_type": "market", "reduce_only": True, "exit_reason": "take_profit",
        "clOrdId": "cid", "create_time": datetime.now(),
    }
    ex._order_store = _RecordingOrderStore()

    with _loguru_capture() as logs:
        await ex._track_active_orders()

    storage.get_latest_open_record.assert_called_once_with("BTC-USDT-SWAP", "profit_lock")
    storage.get_oldest_open_record.assert_called_once_with("BTC-USDT-SWAP")
    storage.update_trade_record.assert_called_once()
    rec_id, upd = storage.update_trade_record.call_args.args
    assert rec_id == "OPEN-CROSS-STRAT-01"
    assert upd["status"] == "closed"
    assert upd["exit_reason"] == "take_profit"
    assert upd["filled_price"] == pytest.approx(31000.0)
    assert upd["pnl"] == pytest.approx(5.0)
    assert upd["fees"] == pytest.approx(0.02)
    assert any("r180" in m and "回退跨策略 FIFO" in m for m in logs)
    assert "EXCH_CLOSE_1" not in ex._active_orders


# ═══════════════════════════════════════════════════════════════
# C. ConditionalOrderManager：写回分摊 / SL 串行化 / 净仓上限 / 心跳守卫
# ═══════════════════════════════════════════════════════════════

def _com_cfg():
    return {
        "conditional_order": {
            "sync_interval_sec": 15,
            "heartbeat_interval_sec": 15,
            "rate_limit_window_sec": 60,
            "rate_limit_max_per_window": 10,
        },
        "sl_sync": {"enabled": True, "min_step_pct": 0.0015, "min_interval_seconds": 60},
    }


def _make_com(place_results=None, market_last="1.0"):
    calls = []
    placed = []
    okx = Mock()
    okx.get_algo_orders_async = AsyncMock(return_value=[])
    okx.validate_conditional_price = Mock(return_value=0.9)
    okx.get_ticker = Mock(return_value={"last": market_last})
    okx.cancel_algo_order = Mock(
        side_effect=lambda symbol, oid: calls.append(("cancel", oid)) or True)
    results = list(place_results if place_results is not None else [{"algoId": "ALGO1"}])

    def _place(**kwargs):
        calls.append(("place", kwargs.get("stop_price")))
        placed.append(dict(kwargs))
        if results:
            return results.pop(0)
        return None

    okx.place_order = Mock(side_effect=_place)
    with patch("core.conditional_order_manager.ConditionalOrderManager._load_active_orders"):
        com = ConditionalOrderManager(_com_cfg(), okx, Mock())
    com._save_active_orders = Mock()
    com._validate_placement_async = AsyncMock()
    com._get_net_position_for_symbol = AsyncMock(return_value=10.0)
    return com, okx, calls, placed


def _seed_tp(com, oid="OLDTP", price=1.10, qty=5.0, side="long", lev=3, symbol=SYM):
    com._active_orders[oid] = {
        "symbol": symbol, "side": side, "type": "take_profit", "price": price,
        "quantity": qty, "leverage": lev, "is_algo": True,
    }


def _seed_sl(com, oid="OLD1", price=0.95, qty=9.0, side="long", lev=3, symbol=SYM,
             typ="stop_loss"):
    com._active_orders[oid] = {
        "symbol": symbol, "side": side, "type": typ, "price": price,
        "quantity": qty, "leverage": lev, "is_algo": True,
    }


def _open_wb_rec(rid, strategy, qty, create_time, **extra):
    rec = {
        "id": rid, "symbol": SYM, "strategy_name": strategy, "status": "open",
        "quantity": qty, "create_time": create_time, "filled_price": 1.0,
        "price": 1.0, "leverage": 1, "margin": float(qty), "pnl": 0.0,
        "fees": 0.0, "exit_reason": None,
    }
    rec.update(extra)
    return rec


def test_algo_writeback_fifo_spreads_pnl_fee_across_open_records():
    """algo 成交 6 币：同策略两条按 create_time FIFO 全平并入既有累计，第三条部分裁剪重算 margin。"""
    com, _, _, _ = _make_com()
    recs = [
        _open_wb_rec("r-same-1", "grid", 2.0, "2026-12-16T00:30:00",
                     filled_price=1.1, leverage=2, margin=1.1),
        _open_wb_rec("r-other", "trend", 2.0, "2026-12-16T01:00:00",
                     filled_price=1.0, leverage=5, margin=0.4),
        _open_wb_rec("r-same-2", "grid", 3.0, "2026-12-16T02:00:00",
                     filled_price=1.2, leverage=2, margin=1.8, pnl=0.1, fees=-0.02),
        _open_wb_rec("r-manual", "grid", 5.0, "2026-12-16T00:10:00",
                     exit_reason="manual_close"),
        _open_wb_rec("r-closed", "grid", 4.0, "2026-12-16T00:05:00", status="closed"),
    ]
    storage = Mock()
    storage.get_all_open_records = Mock(return_value=recs)
    storage.update_trade_record = Mock()
    com._trade_journal = SimpleNamespace(sqlite_storage=storage)

    ok = com._writeback_algo_fill_to_trade_record(
        SYM, "grid", fill_px=2.0, close_qty=6.0, fee=-0.6, pnl=6.0,
        exit_reason="take_profit")

    assert ok is True
    storage.get_all_open_records.assert_called_once_with(SYM)
    calls = storage.update_trade_record.call_args_list
    assert [c.args[0] for c in calls] == ["r-same-1", "r-same-2", "r-other"]

    u1 = calls[0].args[1]
    assert u1["status"] == "closed" and u1["exit_reason"] == "take_profit"
    assert u1["pnl"] == pytest.approx(2.0)
    assert u1["fees"] == pytest.approx(-0.2)
    assert u1["filled_price"] == pytest.approx(2.0)
    assert u1["pnl_percent"] == pytest.approx(2.0 / 1.1 * 100)
    assert "close_time" in u1

    u2 = calls[1].args[1]
    assert u2["status"] == "closed"
    assert u2["pnl"] == pytest.approx(3.1)          # 既有 0.1 + 份额 3.0
    assert u2["fees"] == pytest.approx(-0.32)       # 既有 -0.02 + 份额 -0.3
    assert u2["pnl_percent"] == pytest.approx(3.1 / 1.8 * 100)
    assert u2["filled_price"] == pytest.approx(2.0)

    u3 = calls[2].args[1]
    assert "status" not in u3                       # 部分裁剪保持 open
    assert u3["quantity"] == pytest.approx(1.0)
    assert u3["pnl"] == pytest.approx(1.0)          # 末条收残余 pnl
    assert u3["fees"] == pytest.approx(-0.1)        # 末条收残余 fee
    assert u3["margin"] == pytest.approx(1.0 * 1.0 / 5.0)


def test_algo_writeback_overflow_warns_and_prorates():
    """close_qty > 全部 open 总量：告警 overflow，按切片比例分摊、不崩溃。"""
    com, _, _, _ = _make_com()
    recs = [
        _open_wb_rec("o1", "grid", 2.0, "2026-12-16T01:00:00", margin=2.0),
        _open_wb_rec("o2", "grid", 2.0, "2026-12-16T02:00:00", margin=2.0),
    ]
    storage = Mock()
    storage.get_all_open_records = Mock(return_value=recs)
    storage.update_trade_record = Mock()
    com._trade_journal = SimpleNamespace(sqlite_storage=storage)

    with _loguru_capture() as logs:
        ok = com._writeback_algo_fill_to_trade_record(
            SYM, "grid", fill_px=1.5, close_qty=6.0, fee=-0.6, pnl=6.0,
            exit_reason="stop_loss")

    assert ok is True
    assert any("r180 algo fill writeback overflow" in m for m in logs)
    calls = storage.update_trade_record.call_args_list
    assert [c.args[0] for c in calls] == ["o1", "o2"]
    for c in calls:
        upd = c.args[1]
        assert upd["status"] == "closed" and upd["exit_reason"] == "stop_loss"
        assert upd["pnl"] == pytest.approx(2.0)     # 2/6 × 6
        assert upd["fees"] == pytest.approx(-0.2)


def test_algo_writeback_legacy_storage_without_get_all_open():
    """旧 storage 仅暴露 get_oldest_open_record：同策略查询为空时回退无策略参数最老 open 记录。"""
    com, _, _, _ = _make_com()
    rec = _open_wb_rec("legacy-1", "grid", 2.0, "2026-12-16T01:00:00",
                       margin=2.0, filled_price=1.0, leverage=1)

    class _LegacyStorage:
        def __init__(self):
            self.lookups = []
            self.updates = []

        def get_oldest_open_record(self, symbol, strategy_name=None):
            self.lookups.append((symbol, strategy_name))
            return dict(rec) if strategy_name is None else None

        def update_trade_record(self, rec_id, upd):
            self.updates.append((rec_id, upd))

    storage = _LegacyStorage()
    com._trade_journal = SimpleNamespace(sqlite_storage=storage)

    ok = com._writeback_algo_fill_to_trade_record(
        SYM, "grid", fill_px=1.5, close_qty=1.0, fee=-0.1, pnl=5.0,
        exit_reason="take_profit")

    assert ok is True
    assert storage.lookups == [(SYM, "grid"), (SYM, None)]
    assert len(storage.updates) == 1
    rec_id, upd = storage.updates[0]
    assert rec_id == "legacy-1" and "status" not in upd
    assert upd["quantity"] == pytest.approx(1.0)
    assert upd["pnl"] == pytest.approx(5.0)
    assert upd["fees"] == pytest.approx(-0.1)
    assert upd["margin"] == pytest.approx(1.0)


def test_lazy_algo_place_lock_created_without_init():
    """__new__ 构造实例也能惰性创建并复用同一把 (symbol,side) 锁。"""
    com = ConditionalOrderManager.__new__(ConditionalOrderManager)
    lock1 = com._get_algo_place_lock("sl:X:long")
    lock2 = com._get_algo_place_lock("sl:X:long")
    lock3 = com._get_algo_place_lock("sl:X:short")
    assert lock1 is lock2 and lock1 is not lock3
    assert isinstance(lock1, asyncio.Lock)


@pytest.mark.asyncio
async def test_sl_concurrent_placements_serialized_to_single_exchange_order():
    """心跳与执行器并发挂同向 SL：按 (symbol,side) 串行，第二次命中在挂单返回同一 algoId。"""
    com, okx, calls, placed = _make_com()
    place_requests = []

    def _slow_place(**kwargs):
        place_requests.append(dict(kwargs))
        time.sleep(0.05)
        return {"algoId": "SL-SERIAL-1"}

    okx.place_order = Mock(side_effect=_slow_place)

    r1, r2 = await asyncio.gather(
        com.place_stop_loss(SYM, "long", 5.0, 0.9, 3),
        com.place_stop_loss(SYM, "long", 5.0, 0.9, 3),
    )
    await asyncio.sleep(0)

    assert r1 == "SL-SERIAL-1" and r2 == "SL-SERIAL-1"
    assert len(place_requests) == 1
    assert list(com._active_orders.keys()) == ["SL-SERIAL-1"]
    assert com._active_orders["SL-SERIAL-1"]["type"] == "stop_loss"
    assert com._active_orders["SL-SERIAL-1"]["quantity"] == pytest.approx(5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_type", ["stop_loss", "move_stop"])
async def test_sl_pre_place_recheck_catches_concurrently_added_hasa_sl(existing_type):
    """早期检查后、真正挂单前并发出现 stop_loss/move_stop → 挂前重查命中并放弃重复挂单。"""
    com, okx, calls, placed = _make_com()

    def _validate(*args, **kwargs):
        com._active_orders["EXIST-SL-1"] = {
            "symbol": SYM, "side": "long", "type": existing_type, "price": 0.9,
            "quantity": 5.0, "leverage": 3, "is_algo": True,
        }
        return 0.9

    okx.validate_conditional_price = Mock(side_effect=_validate)

    with _loguru_capture() as logs:
        res = await com.place_stop_loss(SYM, "long", 5.0, 0.9, 3)

    assert res == "EXIST-SL-1"
    okx.place_order.assert_not_called()
    assert any("挂前重查命中在挂单" in m for m in logs)


@pytest.mark.asyncio
async def test_check_existing_sl_reuses_within_drift_and_replaces_stale():
    """在挂 SL 价差 ≤1% 复用；>1% 由 place_stop_loss 锁内撤旧换新后重挂。"""
    com, okx, calls, placed = _make_com()
    _seed_sl(com, "SL-OLD", price=0.90, qty=5.0)

    assert com._check_existing_sl(SYM, "long", 0.905) == (True, "SL-OLD", None)
    assert com._check_existing_sl(SYM, "long", 0.70) == (False, None, "SL-OLD")
    okx.cancel_algo_order.assert_not_called()  # 纯判定不发 REST

    res = await com.place_stop_loss(SYM, "long", 5.0, 0.70, 3)
    await asyncio.sleep(0)

    assert res == "ALGO1"
    okx.cancel_algo_order.assert_called_once_with(SYM, "SL-OLD")
    assert ("cancel", "SL-OLD") in calls
    assert ("place", 0.70) in calls
    assert "SL-OLD" not in com._active_orders
    assert "ALGO1" in com._active_orders


def test_cap_algo_qty_to_net_clamps_and_subtracts_active_same_type():
    """净仓上限：先 min(请求量, 净仓)，再扣同向同类在挂量；replace 豁免；反向/异类不占额度。"""
    com, _, _, _ = _make_com()

    assert com._cap_algo_qty_to_net(SYM, "long", "take_profit", 12.0, 10.0, False) == pytest.approx(10.0)

    _seed_tp(com, "TPA", price=1.2, qty=4.0)
    _seed_sl(com, "SLA", price=0.8, qty=3.0)
    assert com._cap_algo_qty_to_net(SYM, "long", "take_profit", 8.0, 10.0, False) == pytest.approx(6.0)
    assert com._cap_algo_qty_to_net(SYM, "long", "stop_loss", 7.0, 10.0, False) == pytest.approx(7.0)
    assert com._cap_algo_qty_to_net(SYM, "long", "take_profit", 2.0, 10.0, True) == pytest.approx(2.0)
    assert com._cap_algo_qty_to_net(SYM, "short", "take_profit", 5.0, 10.0, False) == pytest.approx(5.0)

    _seed_tp(com, "TPB", price=1.3, qty=6.0)
    assert com._cap_algo_qty_to_net(SYM, "long", "take_profit", 3.0, 10.0, False) == 0.0
    assert com._cap_algo_qty_to_net(SYM, "long", "take_profit", 3.0, 0.0, False) == 0.0


@pytest.mark.asyncio
async def test_place_take_profit_subtracts_existing_active_tp():
    """已有在挂 TP 6 币（净仓 10）→ 新 TP 请求 8 币被缩量到余量 4 币。"""
    com, okx, calls, placed = _make_com(place_results=[{"algoId": "TP-NEW"}])
    _seed_tp(com, "OLDTP", price=1.10, qty=6.0)

    oid = await com.place_take_profit(SYM, "long", 8.0, 1.30, 3)
    await asyncio.sleep(0)

    assert oid == "TP-NEW"
    assert len(placed) == 1
    assert placed[0]["quantity"] == pytest.approx(4.0)
    assert placed[0]["conditional_type"] == "take_profit"
    assert com._active_orders["TP-NEW"]["quantity"] == pytest.approx(4.0)


@pytest.mark.asyncio
async def test_place_take_profit_staged_levels_never_exceed_net():
    """分段 TP 4+4+4（净仓 10）→ 实挂 4+4+2；额度耗尽后第 4 段跳过不发单。"""
    com, okx, calls, placed = _make_com(place_results=[
        {"algoId": "TP1"}, {"algoId": "TP2"}, {"algoId": "TP3"}])

    r1 = await com.place_take_profit(SYM, "long", 4.0, 1.2, 3)
    r2 = await com.place_take_profit(SYM, "long", 4.0, 1.3, 3)
    r3 = await com.place_take_profit(SYM, "long", 4.0, 1.4, 3)
    r4 = await com.place_take_profit(SYM, "long", 1.0, 1.5, 3)
    await asyncio.sleep(0)

    assert [r1, r2, r3, r4] == ["TP1", "TP2", "TP3", None]
    assert [p["quantity"] for p in placed] == [4.0, 4.0, 2.0]
    assert sum(com._active_orders[o]["quantity"] for o in ("TP1", "TP2", "TP3")) == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_update_take_profit_replace_bypasses_active_headroom_and_cancels_old_after():
    """replace_existing=True 不被旧 TP 占满的净仓余量阻塞；新单挂出成功后再撤旧单。"""
    com, okx, calls, placed = _make_com(place_results=[{"algoId": "TPNEW"}])
    _seed_tp(com, "OLDTP1", price=1.10, qty=4.0)
    _seed_tp(com, "OLDTP2", price=1.20, qty=6.0)

    new_id = await com.update_take_profit(SYM, 1.25)
    await asyncio.sleep(0)

    assert new_id == "TPNEW"
    assert len(placed) == 1
    assert placed[0]["quantity"] == pytest.approx(10.0)
    assert placed[0]["stop_price"] == pytest.approx(1.25)
    assert ("cancel", "OLDTP1") in calls and ("cancel", "OLDTP2") in calls
    assert "OLDTP1" not in com._active_orders and "OLDTP2" not in com._active_orders
    assert "TPNEW" in com._active_orders
    # 新挂成功在撤旧之前
    assert calls.index(("place", 1.25)) < calls.index(("cancel", "OLDTP1"))


@pytest.mark.asyncio
async def test_update_take_profit_failure_keeps_old_tp():
    """新 TP 挂出失败 → fail-closed 保留旧 TP 不撤。"""
    com, okx, calls, placed = _make_com(place_results=[
        {"_failed": True, "sCode": "50011", "sMsg": "rate limit"}])
    _seed_tp(com, "OLDTP1", price=1.10, qty=4.0)
    _seed_tp(com, "OLDTP2", price=1.20, qty=6.0)

    new_id = await com.update_take_profit(SYM, 1.25)

    assert new_id is None
    assert ("cancel", "OLDTP1") not in calls and ("cancel", "OLDTP2") not in calls
    assert "OLDTP1" in com._active_orders and "OLDTP2" in com._active_orders


@pytest.mark.asyncio
async def test_heartbeat_pre_call_has_sl_guard_blocks_duplicate_restore():
    """心跳补挂 SL 前重查 has_sl（_has_active_order）：并发已挂则不再调用 place_stop_loss。"""
    async def _run(active_exists):
        com, okx, calls, placed = _make_com()
        com._heartbeat_enabled = True
        com._sync_with_exchange = AsyncMock(return_value=True)
        com._scan_position_age = Mock()
        com._calculate_stop_price = Mock(return_value=0.8)
        com._calculate_tp_prices = Mock(return_value=[])
        com._check_immediate_trigger = Mock(return_value=False)
        com.place_stop_loss = AsyncMock(return_value="SL-NEW")
        com.place_take_profit = AsyncMock(return_value=None)
        com._has_active_order = Mock(return_value=active_exists)
        okx.get_positions_checked = Mock(return_value=[{
            "instId": SYM, "posSide": "long", "pos": "10", "lever": "3",
            "markPx": "1.0", "avgPx": "0.9",
        }])
        okx.contracts_to_coins = Mock(side_effect=lambda s, q: float(q))
        with patch("core.conditional_order_manager.is_protected_symbol", return_value=False):
            restored = await com.heartbeat_check()
        return com, restored

    com, restored = await _run(active_exists=True)
    assert restored == 0
    com.place_stop_loss.assert_not_awaited()

    com2, restored2 = await _run(active_exists=False)
    assert restored2 == 1
    com2.place_stop_loss.assert_awaited_once()
    kwargs = com2.place_stop_loss.await_args.kwargs
    assert kwargs["symbol"] == SYM and kwargs["side"] == "long"
    assert kwargs["is_new_position"] is False
    assert kwargs["quantity"] == pytest.approx(10.0)


# ═══════════════════════════════════════════════════════════════
# D. 入金重复 deposit 记录 / Equity anomaly / 重锚 / 调仓健康
# ═══════════════════════════════════════════════════════════════

def _make_eq(tmp_path):
    mon = EquityMonitor({"equity_monitor": {"save_interval": 100000}})
    mon._state_path = str(tmp_path / "equity_monitor_state.json")
    return mon


def test_equity_monitor_bill_flow_merges_recent_heuristic_without_duplicate_event(tmp_path):
    """启发式入金事件后收到同笔账单划转：合并金额/标 source，不新增事件、不二次回调与重锚。"""
    mon = _make_eq(tmp_path)
    cb = Mock()
    mon._external_flow_callback = cb

    ev0 = mon.feed(equity=1000.0, available=1000.0, margin=0.0, upl=0.0)
    assert ev0 is not None  # 首个里程碑事件
    ev1 = mon.feed(equity=1451.7, available=1451.7, margin=0.0, upl=0.0)
    assert ev1 is not None and ev1.event_type == EquityEventType.DEPOSIT
    assert len(mon._recent_external_flows) == 1
    assert cb.call_count == 1
    assert cb.call_args.args[0] == pytest.approx(451.7)

    baseline_before = mon._baseline_updated_at
    peak_before = mon._peak_equity
    events_before = len(mon._events)
    assert peak_before == pytest.approx(1451.7)

    ev2 = mon.feed(equity=1451.7, available=1451.7, margin=0.0, upl=0.0,
                   external_flow=451.696)
    assert ev2 is None
    assert len(mon._events) == events_before
    assert len(mon._recent_external_flows) == 1
    entry = mon._recent_external_flows[0]
    assert entry["type"] == "deposit"
    assert entry["amount"] == pytest.approx(451.696)
    assert entry["source"] == "transfer_bill"
    assert cb.call_count == 1
    assert mon._peak_equity == pytest.approx(peak_before)
    assert mon._baseline_updated_at == baseline_before


def test_merge_duplicate_flow_boundaries(tmp_path):
    """仅 300s 内、同向、同额容差 max(0.1,1%) 且非未来时间才合并。"""
    mon = _make_eq(tmp_path)
    now = datetime.now()

    def _entry(typ="deposit", age_s=10, amount=451.7):
        return {"type": typ, "timestamp": (now - timedelta(seconds=age_s)).isoformat(),
                "amount": amount}

    mon._recent_external_flows.clear()
    mon._recent_external_flows.append(_entry(age_s=301))
    assert mon._merge_duplicate_flow(451.7, now) is False

    mon._recent_external_flows.clear()
    mon._recent_external_flows.append(_entry(age_s=-10))       # 未来时间
    assert mon._merge_duplicate_flow(451.7, now) is False

    mon._recent_external_flows.clear()
    mon._recent_external_flows.append(_entry(typ="withdrawal", amount=-451.7))
    assert mon._merge_duplicate_flow(451.7, now) is False

    mon._recent_external_flows.clear()
    mon._recent_external_flows.append(_entry(amount=100.0))
    assert mon._merge_duplicate_flow(451.7, now) is False

    mon._recent_external_flows.clear()
    mon._recent_external_flows.append(_entry(age_s=10, amount=451.0))
    assert mon._merge_duplicate_flow(451.7, now) is True
    entry = mon._recent_external_flows[0]
    assert entry["amount"] == pytest.approx(451.7)
    assert entry["source"] == "transfer_bill"


def test_collapse_duplicate_flows_keeps_latest_and_distinct(tmp_path):
    """折叠 300s 内同向同额记录保留最新；跨窗/反向/非法时间戳均保留原样，非 dict 跳过。"""
    t0 = datetime.now()
    f1 = {"type": "deposit", "timestamp": (t0 + timedelta(seconds=0)).isoformat(), "amount": 451.7}
    f2 = {"type": "withdrawal", "timestamp": (t0 + timedelta(seconds=30)).isoformat(), "amount": -451.7}
    f3 = {"type": "deposit", "timestamp": (t0 + timedelta(seconds=60)).isoformat(),
          "amount": 451.696, "source": "transfer_bill"}
    f4 = {"type": "deposit", "timestamp": (t0 + timedelta(seconds=400)).isoformat(), "amount": 450.0}
    f5 = {"type": "deposit", "timestamp": "bad-ts", "amount": 451.7}

    kept = EquityMonitor._collapse_duplicate_flows([f1, "junk", f2, f3, f4, f5])

    assert len(kept) == 4
    assert kept[0]["type"] == "withdrawal"
    assert kept[1]["timestamp"] == f3["timestamp"]
    assert kept[1]["amount"] == pytest.approx(451.696)
    assert kept[1]["source"] == "transfer_bill"
    assert kept[2]["timestamp"] == f4["timestamp"]
    assert kept[3]["timestamp"] == "bad-ts"


def test_load_state_collapses_persisted_duplicate_flows(tmp_path):
    """重启加载持久化状态时折叠历史重复 deposit 记录，保留最新一条与峰值。"""
    t0 = datetime.now()
    state_path = tmp_path / "equity_monitor_state.json"
    state = {
        "peak_equity": 1451.7, "trough_equity": 1000.0, "max_drawdown_pct": 0.0,
        "last_known_equity": 1451.7, "last_known_upl": 0.0,
        "sma_short": 1451.7, "sma_long": 1451.7, "ema": 1451.7,
        "account_tier": "small",
        "crossed_milestones": [50, 100, 200, 500, 1000], "last_milestone": 1000,
        "consecutive_up": 0, "consecutive_down": 0, "emergency_low_watermark": 0.0,
        "peak_equity_time": (t0 + timedelta(seconds=60)).isoformat(),
        "recent_external_flows": [
            {"type": "deposit", "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
             "amount": 451.7, "equity_after": 1451.7},
            {"type": "deposit", "timestamp": (t0 + timedelta(seconds=61)).isoformat(),
             "amount": 451.696, "equity_after": 1451.7, "source": "transfer_bill"},
        ],
        "baseline_equity": 1451.7,
        "baseline_updated_at": (t0 + timedelta(seconds=61)).isoformat(),
        "current_mode": "normal",
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    mon = _make_eq(tmp_path)

    mon._load_state()

    assert mon._peak_equity == pytest.approx(1451.7)
    assert len(mon._recent_external_flows) == 1
    only = mon._recent_external_flows[0]
    assert only["amount"] == pytest.approx(451.696)
    assert only["source"] == "transfer_bill"


class _QueueAM:
    """无 ledger 接口的账户管理器 stub：按顺序返回 legacy 外部流增量。"""

    def __init__(self, deltas):
        self._deltas = list(deltas)
        self.calls = 0

    def consume_external_flow_delta(self):
        self.calls += 1
        return self._deltas.pop(0) if self._deltas else 0.0


class _RiskStub:
    def __init__(self, deltas):
        self._account_manager = _QueueAM(deltas)
        self._peak_equity = 100.0
        self._effective_peak = 100.0
        self._engine_peak_equity = 100.0
        self._engine_equity = 100.0
        self._last_known_equity = 100.0
        self._last_known_upl = 0.0
        self._daily_start_equity = 100.0
        self._hourly_start_equity = 100.0
        self._weekly_start_equity = 100.0

    def _set_peaks(self, value):
        self._peak_equity = value
        self._effective_peak = value
        self._engine_peak_equity = value


def test_reanchor_tiny_two_channel_residual_skips_shift_and_critical():
    """启发式已按 +451.7 重锚，账单通道 +451.696 残差 -0.004：跳过重锚，不误报净流出 CRITICAL。"""
    risk = _RiskStub([0.0, 451.696])
    reanchor = PeriodBaselineReanchor(0.05)
    with _loguru_capture() as logs:
        reanchor.apply(risk, equity=551.7, upl=0.0)
        assert risk._daily_start_equity == pytest.approx(551.7)
        assert reanchor._heuristic_flow == pytest.approx(451.7)
        # 模拟生产调用方应用完本轮后的状态推进
        risk._last_known_equity = 551.7
        risk._set_peaks(551.7)
        logs.clear()

        reanchor.apply(risk, equity=551.7, upl=0.0)

    assert risk._daily_start_equity == pytest.approx(551.7)
    assert risk._hourly_start_equity == pytest.approx(551.7)
    assert risk._weekly_start_equity == pytest.approx(551.7)
    assert risk._peak_equity == pytest.approx(551.7)
    assert risk._effective_peak == pytest.approx(551.7)
    assert risk._engine_peak_equity == pytest.approx(551.7)
    assert risk._account_manager.calls == 2
    text = "\n".join(logs)
    assert "[r180]" in text and "低于 0.01 阈值" in text
    assert "[r122]" not in text
    assert not any("CRITICAL" in m for m in logs)


def test_reanchor_material_residual_still_downshifts_peaks_with_critical():
    """残差 -0.5（≥0.01）仍按 r122 下移峰值族并记 CRITICAL，周期性基线同步平移。"""
    risk = _RiskStub([0.0, 451.2])
    reanchor = PeriodBaselineReanchor(0.05)
    with _loguru_capture() as logs:
        reanchor.apply(risk, equity=551.7, upl=0.0)
        risk._last_known_equity = 551.7
        risk._set_peaks(551.7)
        logs.clear()

        reanchor.apply(risk, equity=551.2, upl=0.0)

    assert risk._daily_start_equity == pytest.approx(551.2)
    assert risk._hourly_start_equity == pytest.approx(551.2)
    assert risk._weekly_start_equity == pytest.approx(551.2)
    assert risk._peak_equity == pytest.approx(551.2)
    assert risk._effective_peak == pytest.approx(551.2)
    assert risk._engine_peak_equity == pytest.approx(551.2)
    text = "\n".join(logs)
    assert "[r122] 外部净流出" in text and "CRITICAL" in text


class _HealthHost(AdaptiveHealthMonitorMixin):
    def __init__(self, flows=None, trades=None, collapse=True):
        self._equity_history = []
        self.sqlite_storage = Mock()
        self.sqlite_storage.get_trade_records = Mock(return_value=list(trades or []))
        self._alert = AsyncMock()
        mon = SimpleNamespace(_recent_external_flows=list(flows or []))
        if collapse:
            mon._collapse_duplicate_flows = EquityMonitor._collapse_duplicate_flows
        self._equity_monitor = mon


def _flow(amount, offset_seconds=1, typ="deposit", base=None):
    base = base or datetime.now()
    return {"type": typ,
            "timestamp": (base + timedelta(seconds=offset_seconds)).isoformat(),
            "amount": amount}


@pytest.mark.asyncio
async def test_equity_anomaly_without_external_flow_still_alerts():
    """基线：权益 +451.7 无外部流记录、无已实现盈亏 → 仍告警 equity_mismatch。"""
    host = _HealthHost()
    await host._check_equity_anomaly(1000.0)
    host._alert.assert_not_awaited()
    await host._check_equity_anomaly(1451.7)

    host._alert.assert_awaited_once()
    args = host._alert.await_args.args
    assert args[0] == "equity_mismatch"
    assert "权益偏差" in args[1]
    assert args[2] == "warning"
    host.sqlite_storage.get_trade_records.assert_called_with(limit=200)


@pytest.mark.asyncio
async def test_equity_anomaly_subtracts_external_flow_in_window():
    """窗口内单笔外部入金 451.7 被扣除 → effective≈0，不误报权益异常。"""
    host = _HealthHost(flows=[_flow(451.7)])
    await host._check_equity_anomaly(1000.0)
    await host._check_equity_anomaly(1451.7)

    host.sqlite_storage.get_trade_records.assert_called_with(limit=200)
    host._alert.assert_not_awaited()
    assert len(host._equity_history) == 2


@pytest.mark.asyncio
async def test_equity_anomaly_collapses_duplicate_flows_before_subtracting():
    """两条 300s 内重复入金记录折叠为 451.696 → 不再把 903.4 全扣；未折叠会误扣成告警。"""
    flows = [_flow(451.7, 1), _flow(451.696, 61)]
    host = _HealthHost(flows=flows, collapse=True)
    await host._check_equity_anomaly(1000.0)
    await host._check_equity_anomaly(1451.7)
    host.sqlite_storage.get_trade_records.assert_called_with(limit=200)
    host._alert.assert_not_awaited()

    # 对照：不会折叠时重复扣除 903.396 会把有效变化打成负值并告警（证明折叠是必要的）
    raw_host = _HealthHost(flows=flows, collapse=False)
    await raw_host._check_equity_anomaly(1000.0)
    await raw_host._check_equity_anomaly(1451.7)
    raw_host._alert.assert_awaited_once()
    assert raw_host._alert.await_args.args[0] == "equity_mismatch"


@pytest.mark.asyncio
async def test_equity_anomaly_excludes_flow_before_window_start():
    """窗口开始前的外部流不参与扣除，真实异常仍告警。"""
    old = {"type": "deposit",
           "timestamp": (datetime.now() - timedelta(hours=1)).isoformat(),
           "amount": 451.7}
    host = _HealthHost(flows=[old])
    await host._check_equity_anomaly(1000.0)
    await host._check_equity_anomaly(1451.7)

    host._alert.assert_awaited_once()
    args = host._alert.await_args.args
    assert args[0] == "equity_mismatch" and "外部资金 +0.00" in args[1]


@pytest.mark.asyncio
async def test_equity_anomaly_matches_realized_pnl_no_false_alert():
    """窗口内已实现盈亏 451.7 与权益变化一致（且无外部流）→ 偏差为 0 不告警。"""
    trades = [{"status": "closed", "pnl": 451.7,
               "close_time": datetime.now() + timedelta(seconds=1)}]
    host = _HealthHost(trades=trades)
    await host._check_equity_anomaly(1000.0)
    await host._check_equity_anomaly(1451.7)

    host.sqlite_storage.get_trade_records.assert_called_with(limit=200)
    host._alert.assert_not_awaited()


# ═══════════════════════════════════════════════════════════════
# E. PnLReconciler 部分裁剪 margin 口径
# ═══════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_reconciler_trim_recomputes_margin_from_filled_price_and_leverage():
    """单条超额部分裁剪：margin 按 filled_price/leverage 重算，不沿用旧保证金。"""
    minutes_ago = 60
    rec = {
        "id": "rec-trim-margin", "symbol": SYM, "side": "short", "quantity": 10.0,
        "price": 1.0, "filled_price": 2.0, "leverage": 5,
        "create_time": (datetime.now() - timedelta(minutes=minutes_ago)).isoformat(),
    }
    storage = Mock()
    storage.get_all_open_records = Mock(return_value=[rec])
    storage.update_trade_record = Mock()
    okx = Mock()
    okx.get_positions_checked = Mock(
        return_value=[{"instId": SYM, "posSide": "short", "pos": "4"}])
    okx.contracts_to_coins = Mock(side_effect=lambda symbol, qty: qty)
    okx.get_all_bills_paginated = Mock(return_value=[])
    reconciler = PnLReconciler(config={}, okx_client=okx, sqlite_storage=storage)

    first = await reconciler._reconcile_open_positions()
    second = await reconciler._reconcile_open_positions()

    assert first["qty_trimmed"] == 0 and first["ghost_positions_cleaned"] == 0
    assert second["ghost_positions_cleaned"] == 0
    assert second["qty_trimmed"] == 1
    storage.update_trade_record.assert_called_once()
    rec_id, upd = storage.update_trade_record.call_args.args
    assert rec_id == "rec-trim-margin"
    assert upd["quantity"] == pytest.approx(4.0)
    assert upd["margin"] == pytest.approx(4.0 * 2.0 / 5.0)
    assert "status" not in upd
    assert (SYM, "short") not in reconciler._qty_drift_cycles
