"""r134 MFE/MAE 采集闭环（B3 独立小修，红证先行）。

背景：trades.mfe_usdt 全量覆盖 9.8%，但 10/11 月为 0%（采集器未上线），12 月起
92.9%——剩余缺口来自两条无实时快照的平仓路径：
  ① 重启后 `_open_positions` 为空，平仓走 `_try_close_from_trade_records`（无 snapshot）；
  ② 快照存在但标记循环未覆盖（极短持仓），mfe/mae 双双为 0。
修复：两条路径均以 `position_history`（reconciliation 落盘的采样浮盈）重建峰值；
查询失败 fail-open（返回 0/0，绝不阻塞平仓记账）；已有非零峰值不得被覆盖。
"""
import os
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from data.trade_journal import TradeJournal
from data.sqlite_storage import SQLiteStorage


def _config():
    return {
        "trading": {
            "total_capital": 1000.0,
            "trading_capital_ratio": 0.95,
            "grid_allocation": 1.0,
            "trend_allocation": 0.0,
            "min_hold_minutes": 0,
        },
    }


SAMPLES = [
    {"unrealized_pnl": 1.5, "mark_price": 101.5, "quantity": 1.0, "timestamp": None},
    {"unrealized_pnl": -0.8, "mark_price": 99.2, "quantity": 1.0, "timestamp": None},
    {"unrealized_pnl": 0.3, "mark_price": 100.3, "quantity": 1.0, "timestamp": None},
]


def _journal(open_records=None, samples=None, raise_reconstruct=False):
    storage = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = []
    storage.get_connection.return_value = conn
    storage.get_all_open_records.return_value = open_records or []
    storage.get_latest_open_record.return_value = None

    def _between(symbol, start, end):
        if raise_reconstruct:
            raise RuntimeError("db down")
        return samples or []

    storage.get_position_history_between.side_effect = _between
    return TradeJournal(_config(), storage, MagicMock()), storage


def _orm_open(minutes_ago=10):
    return {
        "id": "orm-1", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend", "side": "short",
        "signal_type": "trend_entry", "quantity": 14.4, "price": 1.26, "filled_price": 1.26,
        "leverage": 5, "create_time": (datetime.now() - timedelta(minutes=minutes_ago)).isoformat(),
    }


@pytest.mark.asyncio
async def test_close_without_snapshot_reconstructs_excursions():
    """路径①：重启后无快照平仓（兜底路径），mfe/mae 必须从 position_history 重建。

    构造时 open 记录为空（不恢复快照），平仓时再提供 open 记录触发
    `_try_close_from_trade_records` 兜底分支。
    """
    journal, storage = _journal(samples=SAMPLES)
    storage.get_all_open_records.return_value = [_orm_open()]
    await journal.record_fill({
        "trade_id": "t-r134a", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
        "direction": "buy", "price": 1.20, "quantity": 14.4, "leverage": 5,
        "fees": 0.01, "signal_type": "stop_loss", "exit_reason": "stop_loss",
    })
    rec = journal._trades["t-r134a"]
    assert rec.mfe_usdt == pytest.approx(1.5)
    assert rec.mae_usdt == pytest.approx(0.8)


@pytest.mark.asyncio
async def test_reconstruct_failure_fails_open():
    """重建查询异常必须 fail-open：照常记账，峰值记 0，绝不阻塞平仓。"""
    journal, storage = _journal(raise_reconstruct=True)
    storage.get_all_open_records.return_value = [_orm_open()]
    await journal.record_fill({
        "trade_id": "t-r134b", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
        "direction": "buy", "price": 1.20, "quantity": 14.4, "leverage": 5,
        "fees": 0.01, "signal_type": "stop_loss", "exit_reason": "stop_loss",
    })
    rec = journal._trades["t-r134b"]
    assert rec.mfe_usdt == 0.0
    assert rec.mae_usdt == 0.0


@pytest.mark.asyncio
async def test_reduce_with_zero_snapshot_marks_uses_history():
    """路径②：快照存在但双峰为 0（标记循环未覆盖），减仓记录用采样重建。"""
    journal, _ = _journal(samples=SAMPLES)
    await journal.record_fill({
        "trade_id": "t-r134c-open", "symbol": "BTC-USDT-SWAP", "strategy_name": "ema_trend",
        "direction": "long", "price": 100.0, "quantity": 1.0, "leverage": 2,
        "fees": 0.0, "signal_type": "trend_entry",
    })
    snapshot = journal._open_positions["BTC-USDT-SWAP"]
    assert snapshot.mfe_usdt == 0.0 and snapshot.mae_usdt == 0.0  # 标记循环未跑过

    await journal.record_fill({
        "trade_id": "t-r134c-close", "symbol": "BTC-USDT-SWAP", "strategy_name": "ema_trend",
        "direction": "short", "price": 101.0, "quantity": 1.0, "leverage": 2,
        "fees": 0.0, "signal_type": "take_profit", "exit_reason": "take_profit",
    })
    rec = journal._trades.get("t-r134c-open") or list(journal._trades.values())[-1]
    assert rec.mfe_usdt == pytest.approx(1.5)
    assert rec.mae_usdt == pytest.approx(0.8)


@pytest.mark.asyncio
async def test_reduce_keeps_snapshot_maxima_when_present():
    """已有非零快照峰值时不得被历史采样覆盖（快照 5s 精度高于采样）。"""
    journal, _ = _journal(samples=SAMPLES)
    await journal.record_fill({
        "trade_id": "t-r134d-open", "symbol": "ETH-USDT-SWAP", "strategy_name": "trend",
        "direction": "long", "price": 100.0, "quantity": 1.0, "leverage": 2,
        "fees": 0.0, "signal_type": "trend_entry",
    })
    snapshot = journal._open_positions["ETH-USDT-SWAP"]
    snapshot.mfe_usdt = 9.0
    snapshot.mae_usdt = 4.0

    await journal.record_fill({
        "trade_id": "t-r134d-close", "symbol": "ETH-USDT-SWAP", "strategy_name": "trend",
        "direction": "short", "price": 103.0, "quantity": 1.0, "leverage": 2,
        "fees": 0.0, "signal_type": "take_profit", "exit_reason": "take_profit",
    })
    rec = journal._trades.get("t-r134d-open") or list(journal._trades.values())[-1]
    assert rec.mfe_usdt == pytest.approx(9.0)
    assert rec.mae_usdt == pytest.approx(4.0)


def test_storage_window_query_filters_and_orders():
    """存储层：get_position_history_between 按窗口过滤、时间升序、字段齐备。"""
    storage = SQLiteStorage({"sqlite": {"db_path": ":memory:"}})
    t0 = datetime(2026, 12, 8, 10, 0, 0)
    rows = [
        (t0 - timedelta(minutes=5), 0.9),   # 窗口外（早）
        (t0 + timedelta(minutes=1), 1.2),   # 窗口内
        (t0 + timedelta(minutes=3), -0.4),  # 窗口内
        (t0 + timedelta(minutes=9), 5.0),   # 窗口外（晚）
    ]
    for ts, upl in rows:
        storage.save_position_history({
            "symbol": "BTC-USDT-SWAP", "side": "long", "quantity": 1.0,
            "avg_cost": 100.0, "mark_price": 100.0 + upl, "unrealized_pnl": upl,
            "margin": 50.0, "leverage": 2, "timestamp": ts,
        })
    got = storage.get_position_history_between(
        "BTC-USDT-SWAP", t0, t0 + timedelta(minutes=5))
    assert [round(r["unrealized_pnl"], 4) for r in got] == [1.2, -0.4]
    assert got[0]["timestamp"] <= got[1]["timestamp"]
