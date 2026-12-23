"""r174 幽灵平仓账本收口与手动仓保护 — 单元测试。

实盘缺口（2026-12-12 18:26 只读观察）：
1. SUI 残仓 5 张被人工平仓后，ghost bill backfill 把 `trade_records.pnl/fees`
   直接覆盖成最后一笔账单值（0.0196855/0.0058054 的应有累计被写成
   -0.00695725/0.00145725），前半段部分平仓损益无账可查。
2. 同一路径不写 `trades` 聚合行：quantity 停在 5、direction_realized 仍为
   NULL，生命周期没有收口。
3. `cleanup_orphaned_orders` 撤单前不查 manual_override 白名单；若手动仓的
   SL/TP 仍在 `_active_orders` 中，持仓查询瞬时缺失就会撤掉用户保护单。

本组测试锁定：账单回填必须累加已有部分平仓值；journal 聚合行以账单净额
收口（含最后平仓量与 direction_realized）；豁免表持仓的孤儿撤单必须跳过。
"""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import text

from core.conditional_order_manager import ConditionalOrderManager
from data.sqlite_storage import SQLiteStorage
from data.trade_journal import PositionSnapshot, TradeJournal
from execution.order_executor import OrderExecutor

SYMBOL = "SUI-USDT-SWAP"
OPEN_RECORD_ID = "4177918681638744065"
ENTRY_PX = 0.5818
FINAL_PX = 0.5829
# r173 修复后的残仓账本：已实现 TP1+TP2 的累计值
BEFORE_PNL = 0.02664275
BEFORE_FEES = 0.00434815
# 人工平仓账单（最后一笔）：净额 = pnl + fee
BILL_PNL = -0.0055
BILL_FEE = -0.00145725
BILL_NET = BILL_PNL + BILL_FEE
EXPECTED_PNL = BEFORE_PNL + BILL_NET
EXPECTED_FEES = BEFORE_FEES + abs(BILL_FEE)


def _bill(ts=None, **overrides):
    base = {
        "instId": SYMBOL,
        "side": "buy",
        "posSide": "short",
        "subType": "5",
        "pnl": str(BILL_PNL),
        "fee": str(BILL_FEE),
        "sz": "5",
        "px": str(FINAL_PX),
        "ts": str(int(((ts or datetime.now()) - timedelta(minutes=5)).timestamp() * 1000)),
    }
    base.update(overrides)
    return base


def _open_record(**overrides):
    base = {
        "id": OPEN_RECORD_ID,
        "symbol": SYMBOL,
        "side": "short",
        "strategy_name": "grid",
        "order_type": "limit",
        "quantity": 5.0,
        "price": ENTRY_PX,
        "filled_price": ENTRY_PX,
        "leverage": 2,
        "margin": 1.4545734676979101,
        "pnl": BEFORE_PNL,
        "fees": BEFORE_FEES,
        "slippage_cost": 0.0014545,
        "funding_cost": 0.0002909,
        "spread_cost": 0.0008727,
        "status": "open",
        "create_time": datetime.now() - timedelta(hours=1),
        "trace_id": "evt-mxjbs8mz-00097",
    }
    base.update(overrides)
    return base


class _BillClient:
    def __init__(self, bills):
        self._bills = bills

    def get_all_bills_paginated(self, **kwargs):
        return list(self._bills)


class _GhostStorage:
    def __init__(self, records, events=None):
        self.records = [dict(r) for r in records]
        self.updates = []
        self.events = events if events is not None else []

    def update_trade_record(self, rec_id, update):
        self.events.append("record_closed")
        self.updates.append((rec_id, dict(update)))
        return True


class _OrderingJournal:
    def __init__(self, events):
        self.events = events
        self.calls = []

    async def record_external_close(self, *args, **kwargs):
        self.events.append("journal")
        self.calls.append((args, kwargs))
        return True


def _ghost_executor(record, bills, events=None):
    executor = OrderExecutor.__new__(OrderExecutor)
    executor.okx_client = _BillClient(bills)
    executor.sqlite_storage = _GhostStorage([record], events=events)
    executor._consumed_ghost_bill_keys = set()
    return executor, executor.sqlite_storage


def _run_ghost_close(executor, record):
    key = f"{record['symbol']}:{record['side']}"
    asyncio.run(executor._close_ghosts_with_bill_backfill({key: [record]}))


class TestGhostBillAccumulation:
    def test_bill_backfill_accumulates_partial_close_values(self):
        rec = _open_record()
        executor, storage = _ghost_executor(rec, [_bill()])

        _run_ghost_close(executor, rec)

        assert len(storage.updates) == 1
        _, update = storage.updates[0]
        assert update["status"] == "closed"
        assert update["exit_reason"] == "recovered_close"
        assert update["pnl"] == pytest.approx(EXPECTED_PNL), \
            "账单净额必须累加到已有部分平仓 pnl，而不是覆盖"
        assert update["fees"] == pytest.approx(EXPECTED_FEES), \
            "最后平仓费必须累加到已有 pnl/fees，入场费与 TP 费不得丢失"
        assert update["pnl_percent"] == pytest.approx(EXPECTED_PNL / 1.4545734676979101 * 100), \
            "record 的保证金口径收益率必须随累计 pnl 重算，不能停在部分平仓旧值"
        assert "slippage_cost" not in update, \
            "账单回填的价差不是新增滑点，重复累加会二次扣减净值"

    def test_journal_is_closed_before_record_status_changes(self):
        rec = _open_record()
        events = []
        executor, _storage = _ghost_executor(rec, [_bill()], events=events)
        journal = _OrderingJournal(events)
        executor._trade_journal = journal

        _run_ghost_close(executor, rec)

        assert events == ["journal", "record_closed"], \
            "必须先收口 journal（记录仍 open 才能取到 stable trade_id），再关闭记录"
        _args, kwargs = journal.calls[0]
        assert kwargs["pnl_usdt"] == pytest.approx(BILL_NET)
        assert kwargs["gross_pnl_usdt"] == pytest.approx(BILL_PNL)
        assert kwargs["fees"] == pytest.approx(abs(BILL_FEE))
        assert kwargs["exit_reason"] == "recovered_close"

    def test_fallback_ghost_close_preserves_existing_values(self):
        rec = _open_record(pnl=0.02, fees=0.003)
        executor, storage = _ghost_executor(rec, [])

        _run_ghost_close(executor, rec)

        _, update = storage.updates[0]
        assert update["exit_reason"] == "ghost_close"
        assert update["pnl"] == pytest.approx(0.02), \
            "无账单兜底不得把已有部分平仓 pnl 清零"
        assert update["fees"] == pytest.approx(0.003), \
            "无账单兜底不得把已有费用清零"

    def test_r224_stale_ghost_snapshot_never_overwrites_newer_authoritative_partial(self):
        """r218 algo权威部分平更新DB后，ghost旧候选账单只能无增量收口，不得再加一次SL亏损。"""
        class _FreshStorage(_GhostStorage):
            def get_trade_records_checked(self, symbol=None, strategy_name=None, limit=100):
                return [dict(fresh)], None

        stale = _open_record(pnl=0.0019, fees=0.0036, quantity=51.0)
        fresh = _open_record(pnl=-.0950508, fees=.002585025, quantity=21.0,
                             filled_price=.10272, status="open")
        executor = OrderExecutor.__new__(OrderExecutor)
        executor.okx_client = _BillClient([_bill()])
        executor.sqlite_storage = _FreshStorage([stale])
        executor._consumed_ghost_bill_keys = set()
        journal = _OrderingJournal(executor.sqlite_storage.events)
        executor._trade_journal = journal

        _run_ghost_close(executor, stale)

        _, update = executor.sqlite_storage.updates[0]
        assert update["status"] == "closed"
        assert update["pnl"] == pytest.approx(fresh["pnl"]), "必须保留r218权威累计，不得旧值+账单重复计损"
        assert update["fees"] == pytest.approx(fresh["fees"])
        _args, kwargs = journal.calls[0]
        assert kwargs["pnl_usdt"] == kwargs["gross_pnl_usdt"] == kwargs["fees"] == 0.0


class TestJournalAggregateClosure:
    def _journal(self):
        cfg = {"sqlite": {"db_path": ":memory:"}, "trading": {"total_capital": 100.0}}
        storage = SQLiteStorage(cfg)
        journal = TradeJournal(cfg, storage, None)
        storage.save_trade_record(_open_record(
            create_time=datetime(2026, 12, 12, 2, 34, 44),
            signal_type="grid_trade",
        ))
        snapshot = PositionSnapshot(
            timestamp=datetime(2026, 12, 12, 2, 34, 42),
            symbol=SYMBOL,
            strategy_name="grid",
            direction="short",
            quantity=5.0,
            avg_cost=ENTRY_PX,
            mark_price=FINAL_PX,
            unrealized_pnl=0.0,
            margin=1.4545734676979101,
            leverage=2,
            signal_type="grid_trade",
            closed_quantity=5.0,
            realized_pnl_usdt=BEFORE_PNL,
            total_fees=0.00143915,
            total_slippage_cost=0.0014545,
            total_funding_cost=0.0002909,
            total_spread_cost=0.0008727,
            trace_id="evt-mxjbs8mz-00097",
            decision_context={"trace_id": "evt-mxjbs8mz-00097"},
            direction_gross_pnl_usdt=0.0307,
        )
        journal._open_positions[SYMBOL] = snapshot
        return journal, storage, snapshot

    def test_external_close_aggregates_last_leg_and_marks_direction_realized(self):
        journal, storage, snapshot = self._journal()

        assert asyncio.run(journal.record_external_close(
            SYMBOL,
            exit_price=FINAL_PX,
            quantity=snapshot.quantity,
            fees=abs(BILL_FEE),
            pnl_usdt=BILL_NET,
            gross_pnl_usdt=BILL_PNL,
            exit_reason="recovered_close",
            trace_id="evt-mxjbs8mz-00097",
        )) is True

        conn = storage.get_connection()
        try:
            row = conn.execute(text(
                "SELECT quantity, fees, pnl_usdt, pnl, direction_gross_pnl_usdt, "
                "direction_realized, exit_reason FROM trades WHERE trade_id=:tid"
            ), {"tid": OPEN_RECORD_ID}).mappings().first()
        finally:
            conn.close()

        assert row is not None
        assert row["quantity"] == pytest.approx(10.0), "聚合行必须并入最后 5 张"
        assert row["fees"] == pytest.approx(0.0028964)
        assert row["pnl_usdt"] == pytest.approx(0.0196855)
        assert row["direction_gross_pnl_usdt"] == pytest.approx(0.0252)
        assert row["direction_realized"] == 1, "生命周期结束必须置 direction_realized"
        assert row["exit_reason"] == "recovered_close"
        # 生命周期净收益率（对入场名义本金），不能只剩最后一段的价格波动
        assert row["pnl"] == pytest.approx(0.0196855 / (ENTRY_PX * 10.0))
        assert SYMBOL not in journal._open_positions

    def test_external_close_without_snapshot_is_noop(self):
        cfg = {"sqlite": {"db_path": ":memory:"}, "trading": {"total_capital": 100.0}}
        journal = TradeJournal(cfg, SQLiteStorage(cfg), None)

        assert asyncio.run(journal.record_external_close(
            SYMBOL, exit_price=FINAL_PX, quantity=5.0, fees=0.001,
            pnl_usdt=-0.001, gross_pnl_usdt=0.0,
        )) is False


class TestOrphanCleanupManualGuard:
    @pytest.mark.asyncio
    async def test_protected_symbol_protection_orders_are_not_cancelled(self):
        cfg = {"conditional_order": {"sync_interval_sec": 15, "heartbeat_interval_sec": 15,
                                     "rate_limit_window_sec": 60,
                                     "rate_limit_max_per_window": 10}}
        with patch.object(ConditionalOrderManager, "_load_active_orders", lambda self: None):
            com = ConditionalOrderManager(dict(cfg), Mock(), Mock())
        com._save_active_orders = Mock()
        com._active_orders = {
            "SL1": {"symbol": SYMBOL, "side": "short", "is_algo": True,
                    "algo_cl_ord_id": "stoplossSUIUSDTSWAPshort1"},
        }
        com._okx_client.get_positions_checked = Mock(return_value=[])
        com._okx_client.cancel_algo_order = Mock(return_value={"success": True})

        with patch("core.conditional_order_manager.is_protected_symbol",
                   side_effect=lambda symbol, reason="": symbol == SYMBOL):
            cleaned = await com.cleanup_orphaned_orders()

        assert cleaned == 0
        com._okx_client.cancel_algo_order.assert_not_called()
        assert "SL1" in com._active_orders, "豁免表持仓的保护单必须保留待人工处置"
