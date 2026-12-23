"""P1-fix 回归：journal 必须登记已成交订单。

根因链（2026-10-20 复盘，trend 交易 trades 表 0 记录）：
trend_allocation=0 -> _strategy_allocations 无 "trend" 键 -> reserve_capital_for_strategy 恒失败
-> _open_position 拒绝登记已成交订单 -> 平仓守卫（symbol in _open_positions）失败
-> trades 表永不落库 + release_capital 永不执行（资金被幽灵占用，后续开仓继续被拒）。

修复语义：记账层只在成交后记账，限额约束由信号/风控层事前执行；
此处告警 + 登记（透支记账），平仓侧 journal 未登记时回退匹配 ORM open 记录兜底写表。
"""
import os
import sys
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from core.trade_journal import TradeJournal


def _make_journal(trend_allocation: float = 0.0, open_records=None):
    storage = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = []
    storage.get_connection.return_value = conn
    storage.get_all_open_records.return_value = open_records or []
    storage.get_latest_open_record.return_value = None

    config = {
        "trading": {
            "total_capital": 1000.0,
            "trading_capital_ratio": 0.95,
            "grid_allocation": 1.0 - trend_allocation,
            "trend_allocation": trend_allocation,
            "min_hold_minutes": 0,
        },
    }
    return TradeJournal(config, storage, MagicMock()), storage


@pytest.mark.asyncio
async def test_open_registers_despite_zero_allocation():
    """事故配置复现（trend_allocation=0）：已成交的 trend 仓必须登记（旧代码拒绝登记）。"""
    journal, _ = _make_journal(trend_allocation=0.0)
    await journal.record_fill({
        "trade_id": "t1", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
        "direction": "short", "price": 1.26, "quantity": 14.4, "leverage": 5,
        "fees": 0.01, "signal_type": "trend_entry",
    })
    assert "XRP-USDT-SWAP" in journal._open_positions
    snap = journal._open_positions["XRP-USDT-SWAP"]
    assert snap.direction == "short"
    # 透支登记：used_capital 与持仓保证金一致，保证平仓时 release 能对冲
    assert journal._strategy_used_capital["trend"] == pytest.approx(snap.margin)


@pytest.mark.asyncio
async def test_close_of_unregistered_position_falls_back_to_orm_records():
    """journal 未登记的仓（历史遗留）平仓时经 _try_close_from_trade_records 兜底写 trades 表。"""
    journal, storage = _make_journal(trend_allocation=0.0)
    storage.get_all_open_records.return_value = [{
        "id": "orm-1", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend", "side": "short",
        "signal_type": "trend_entry", "quantity": 14.4, "price": 1.26, "filled_price": 1.26,
        "leverage": 5, "create_time": datetime.now().isoformat(),
    }]
    await journal.record_fill({
        "trade_id": "t2", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
        "direction": "buy", "price": 1.20, "quantity": 14.4, "leverage": 5,
        "fees": 0.01, "signal_type": "stop_loss", "exit_reason": "stop_loss",
    })
    assert "t2" in journal._trades
    rec = journal._trades["t2"]
    assert rec.direction == "short"
    assert rec.strategy_name == "trend"
    # short 平多仓方向盈亏：(entry - exit) * qty - fees（无成本分析器注入，额外成本为 0）
    assert rec.pnl_usdt == pytest.approx((1.26 - 1.20) * 14.4 - 0.01, rel=1e-6)
    # 账本闭环：ORM open 记录标 closed 并回写 pnl/filled_price
    storage.update_trade_record.assert_called_once()
    args = storage.update_trade_record.call_args[0]
    assert args[0] == "orm-1"
    assert args[1]["status"] == "closed"
    assert args[1]["pnl"] == pytest.approx(rec.pnl_usdt, rel=1e-6)
    assert args[1]["filled_price"] == pytest.approx(1.20)


def _agi_context():
    return {
        "schema_version": "agi_signal.v1", "trace_id": "trace-agi", "signal_id": "signal-agi",
        "symbol": "BTC-USDT-SWAP", "strategy": "trend",
        "created_at": "2026-01-01T00:00:00Z", "expires_at": "2026-01-01T00:02:00Z",
        "requested_direction": "long", "direction": "long", "direction_accepted": True,
        "direction_reasons": [], "regime": "trend_bullish", "raw_confidence": 0.7,
        "timeframe_evidence": {"1H": {"direction": 0.8}, "4H": {"direction": 0.8}},
        "calibration_status": "insufficient_samples", "calibration_score": 0.62,
        "calibrated_probability": None, "net_ev_usdt": None,
    }


@pytest.mark.asyncio
async def test_agi_position_tracks_excursions_and_partial_close_feeds_only_final_outcome():
    journal, _ = _make_journal(trend_allocation=1.0)
    direction_calibrator = MagicMock()
    direction_calibrator.add_sample = AsyncMock()
    journal.set_direction_calibrator(direction_calibrator)
    context = _agi_context()
    await journal.record_fill({
        "trade_id": "agi-open", "symbol": "BTC-USDT-SWAP", "strategy_name": "trend",
        "direction": "long", "price": 100.0, "quantity": 2.0, "leverage": 1,
        "fees": 0.0, "signal_type": "trend_entry", "trace_id": "trace-agi",
        "signal_id": "signal-agi", "decision_context": context,
    })
    snapshot = journal._open_positions["BTC-USDT-SWAP"]
    journal._update_position_mark(snapshot, 105.0)
    journal._update_position_mark(snapshot, 97.0)

    assert snapshot.mfe_usdt == pytest.approx(10.0)
    assert snapshot.mae_usdt == pytest.approx(6.0)

    await journal.record_fill({
        "trade_id": "agi-close-1", "symbol": "BTC-USDT-SWAP", "strategy_name": "trend",
        "direction": "short", "price": 106.0, "quantity": 1.0, "leverage": 1,
        "fees": 0.1, "signal_type": "take_profit", "exit_reason": "take_profit",
        "trace_id": "trace-close-1",
    })
    direction_calibrator.add_sample.assert_not_awaited()
    assert "BTC-USDT-SWAP" in journal._open_positions

    await journal.record_fill({
        "trade_id": "agi-close-2", "symbol": "BTC-USDT-SWAP", "strategy_name": "trend",
        "direction": "short", "price": 104.0, "quantity": 1.0, "leverage": 1,
        "fees": 0.1, "signal_type": "take_profit", "exit_reason": "take_profit",
        "trace_id": "trace-close-2",
    })

    direction_calibrator.add_sample.assert_awaited_once_with(0.62, True)
    trade = next(iter(journal._trades.values()))
    assert trade.trace_id == "trace-agi"
    assert trade.signal_id == "signal-agi"
    assert trade.direction_gross_pnl_usdt == pytest.approx(10.0)
    assert trade.pnl_usdt == pytest.approx(9.8)
    assert trade.direction_realized is True
    sample = journal.get_agi_decision_samples()[0]
    assert sample["chain_complete"] is True
    assert sample["mfe_usdt"] == pytest.approx(10.0)
    assert sample["mae_usdt"] == pytest.approx(6.0)


@pytest.mark.asyncio
async def test_restored_legacy_position_can_close_but_never_enters_agi_calibration():
    journal, _ = _make_journal(trend_allocation=1.0, open_records=[{
        "id": "legacy-open", "symbol": "ETH-USDT-SWAP", "strategy_name": "trend",
        "side": "long", "signal_type": "trend_entry", "quantity": 1.0,
        "price": 100.0, "filled_price": 100.0, "leverage": 1,
        "create_time": datetime.now(), "trace_id": "legacy-trace",
    }])
    direction_calibrator = MagicMock()
    direction_calibrator.add_sample = AsyncMock()
    journal.set_direction_calibrator(direction_calibrator)
    assert journal._open_positions["ETH-USDT-SWAP"].decision_context == {}

    await journal.record_fill({
        "trade_id": "legacy-close", "symbol": "ETH-USDT-SWAP", "strategy_name": "trend",
        "direction": "short", "price": 101.0, "quantity": 1.0, "leverage": 1,
        "fees": 0.0, "signal_type": "take_profit", "exit_reason": "take_profit",
    })

    assert "ETH-USDT-SWAP" not in journal._open_positions
    assert journal._trades
    direction_calibrator.add_sample.assert_not_awaited()
    assert journal.get_agi_decision_samples() == []

@pytest.mark.asyncio
async def test_r209_authoritative_fill_uses_actual_price_and_no_model_costs():
    """r209：交易所实际fill路径不得扣模型成本；平仓腿增量=gross-实际平仓费。"""
    journal, _ = _make_journal(trend_allocation=1.0)
    journal._compute_extra_costs = MagicMock(return_value=(9.0, 8.0, 7.0))
    await journal.record_fill({
        "trade_id": "entry-open", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
        "direction": "short", "price": 0.7513, "quantity": 7.0, "leverage": 2,
        "fees": 0.00262955, "signal_type": "trend_entry", "trace_id": "trace-open",
    })
    await journal.record_fill({
        "trade_id": "exit-close", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
        "direction": "buy", "price": 0.7513, "quantity": 7.0, "leverage": 2,
        "fees": 0.00262955, "signal_type": "dynamic_tp2_sl_uplift_stop",
        "exit_reason": "dynamic_tp2_sl_uplift_stop", "authoritative_fill": True, "trace_id": "trace-close",
    })
    assert "XRP-USDT-SWAP" not in journal._open_positions
    rec = next(r for r in journal._trades.values() if r.symbol == "XRP-USDT-SWAP")
    assert rec.exit_price == pytest.approx(0.7513)
    assert rec.direction_gross_pnl_usdt == pytest.approx(0.0)
    assert rec.pnl_usdt == pytest.approx(-0.00262955)
    assert rec.fees == pytest.approx(0.00262955)
    assert rec.slippage_cost == rec.funding_cost == rec.spread_cost == 0.0
    assert rec.win is False


@pytest.mark.asyncio
async def test_r209_non_authoritative_path_still_applies_model_costs():
    """非权威旧路径保持兼容，避免改变账单/幽灵/未迁移调用方行为。"""
    journal, _ = _make_journal(trend_allocation=1.0)
    journal._compute_extra_costs = MagicMock(return_value=(0.01, 0.01, 0.01))
    await journal.record_fill({
        "trade_id": "entry-open2", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
        "direction": "short", "price": 0.7513, "quantity": 7.0, "leverage": 2,
        "fees": 0.00262955, "signal_type": "trend_entry",
    })
    await journal.record_fill({
        "trade_id": "exit-close2", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
        "direction": "buy", "price": 0.7513, "quantity": 7.0, "leverage": 2,
        "fees": 0.00262955, "signal_type": "dynamic_tp2_sl_uplift_stop",
        "exit_reason": "dynamic_tp2_sl_uplift_stop",
    })
    rec = next(r for r in journal._trades.values() if r.symbol == "XRP-USDT-SWAP")
    assert rec.pnl_usdt == pytest.approx(-0.00262955 - 0.03)
    assert rec.slippage_cost == 0.01 and rec.funding_cost == 0.01 and rec.spread_cost == 0.01


@pytest.mark.asyncio
async def test_r213_authoritative_fill_syncs_trade_records_incremental_values():
    journal, storage = _make_journal(trend_allocation=1.0)
    await journal.record_fill({"trade_id":"r213-in2","symbol":"XRP-USDT-SWAP","strategy_name":"trend","direction":"short","price":0.7513,"quantity":7.0,"leverage":2,"fees":0.00262955,"signal_type":"trend_entry"})
    await journal.record_fill({"trade_id":"r213-out2","symbol":"XRP-USDT-SWAP","strategy_name":"trend","direction":"buy","price":0.7513,"quantity":7.0,"leverage":2,"fees":0.00262955,"signal_type":"dynamic_tp2_sl_uplift_stop","exit_reason":"dynamic_tp2_sl_uplift_stop","authoritative_fill":True})
    upd = [c.args[1] for c in storage.update_trade_record.call_args_list if len(c.args)>1 and isinstance(c.args[1],dict) and c.args[1].get("status")=="closed"]
    assert len(upd)==1
    assert upd[0]["pnl"] == pytest.approx(-0.00262955)
    # r228：records.fees 统一为 entry+已exit总费（与 r220/r225/r226 truth 一致）；
    # trades.fees 仍是 exit-only（见 test_r209_authoritative_fill_uses_actual_price...）。
    assert upd[0]["fees"] == pytest.approx(0.00262955 + 0.00262955)
    assert upd[0]["slippage_cost"] == upd[0]["funding_cost"] == upd[0]["spread_cost"] == 0.0
    assert upd[0]["filled_price"] == pytest.approx(0.7513)
    assert upd[0]["quantity"] == pytest.approx(7.0)
    assert upd[0]["exit_reason"] == "dynamic_tp2_sl_uplift_stop"


@pytest.mark.asyncio
async def test_r221_closed_record_quantity_is_total_closed_after_partial_slices():
    """自然ARB三次TP暴露：closed record quantity必须是累计已平总量，不是最后剩余片。"""
    journal, storage = _make_journal(trend_allocation=1.0)
    base = {"trade_id": "r221-entry", "symbol": "ARB-USDT-SWAP", "strategy_name": "trend", "direction": "short",
            "price": 1.0, "leverage": 2, "signal_type": "trend_entry"}
    await journal.record_fill({**base, "quantity": 7.0, "fees": 0.01})
    await journal.record_fill({**base, "direction": "buy", "quantity": 3.0, "fees": 0.01,
        "signal_type": "take_profit", "exit_reason": "tp_tp1", "authoritative_fill": True})
    await journal.record_fill({**base, "direction": "buy", "quantity": 4.0, "fees": 0.01,
        "signal_type": "take_profit", "exit_reason": "take_profit", "authoritative_fill": True})
    closed = [c.args[1] for c in storage.update_trade_record.call_args_list
              if len(c.args) > 1 and isinstance(c.args[1], dict) and c.args[1].get("status") == "closed"]
    assert len(closed) == 1
    assert closed[0]["quantity"] == pytest.approx(7.0)
    assert closed[0]["pnl"] == pytest.approx(-0.02)
