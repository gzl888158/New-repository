"""r173 账本去重与残仓回写 — 单元测试。

实盘失败链（2026-12-12 只读取证）：
1. 入场单 10 张分三笔成交 7+1+2，`_resolve_fill_info` 在 `state=filled` 时
   仍用滞后的 `accFillSz=7` 把 `order_data["quantity"]` 从 10 缩到 7，账本
   开仓保证金写成 2.03（应为 10×0.5818/2≈2.909）。
2. TP1(2)/TP2(3) 触发成交后，同一条 algo 成交被两条同步路径各处理一次
   （tradeId=800188636/800192765 各落两次），journal 重复减仓，`trades`
   写出 qty=10、fee=0.0028783 的翻倍聚合行。
3. algo 触发成交只写 `trades`/fill_quality，从不回写 `trade_records` 的
   open 行，残仓永久停在 qty=7/margin=2.03，与交易所 qty=5/1.4546 漂移。

本组测试锁定：终态成交不得按滞后累计量缩单；同一 tradeId/ordId 只落账
一次；algo 平仓成交按剩余量回写 open 行（部分平仓留 open、归零关单）。
"""

import asyncio
from datetime import datetime

import pytest

from core.conditional_order_manager import ConditionalOrderManager
from data.sqlite_storage import SQLiteStorage
from data.trade_journal import TradeJournal
from execution.order_executor import OrderExecutor

LIVE_ENTRY_FILL_CONTRACTS = 7.0      # 首笔成交（随后还有 1+2）
LIVE_REQUESTED_QTY = 10.0            # 实际下单数量（币）
LIVE_ENTRY_PX = 0.5818
LIVE_RECORD_QTY = 7.0                # 旧账本残量
LIVE_RECORD_MARGIN = 2.03
LIVE_TP_FILL_QTY = 2.0
LIVE_TP_FILL_PX = 0.5783
LIVE_TP_FEE = 0.0005783
LIVE_TP_PNL = 0.007                  # 2 × (0.5818-0.5783)


class _OrderDetailsClient:
    """仅实现 _resolve_fill_info 用到的两个方法。"""

    def __init__(self, details):
        self._details = details
        self.calls = 0

    def get_order_details(self, symbol, order_id):
        self.calls += 1
        idx = min(self.calls - 1, len(self._details) - 1)
        return dict(self._details[idx])

    def contracts_to_coins(self, symbol, contracts):
        return contracts


def _executor(details):
    ex = OrderExecutor.__new__(OrderExecutor)
    ex.okx_client = _OrderDetailsClient(details)
    ex._exchange_api_timeout = 5.0
    return ex


class TestTerminalFillQuantity:
    def test_filled_with_stale_acc_fill_never_shrinks_requested_qty(self):
        # 交易所终态 filled，但详情里的累计成交量仍是首笔 7
        ex = _executor([{
            "avgPx": str(LIVE_ENTRY_PX),
            "accFillSz": str(LIVE_ENTRY_FILL_CONTRACTS),
            "state": "filled",
        }])
        order_data = {"quantity": LIVE_REQUESTED_QTY}
        fill_px, fill_sz, state = asyncio.run(
            ex._resolve_fill_info(
                order_data, {}, "limit", "SUI-USDT-SWAP", "4177918681638744065"))
        assert state == "filled"
        assert fill_px == pytest.approx(LIVE_ENTRY_PX)
        # 终态成交不得把下单量缩成滞后的 7；否则保证金/TP-SL 全部按 7 记账
        assert order_data["quantity"] == pytest.approx(LIVE_REQUESTED_QTY)
        assert fill_sz == pytest.approx(LIVE_ENTRY_FILL_CONTRACTS)

    def test_partial_fill_still_records_actual_qty(self):
        ex = _executor([{
            "avgPx": str(LIVE_ENTRY_PX),
            "accFillSz": str(LIVE_ENTRY_FILL_CONTRACTS),
            "state": "partially_filled",
        }])
        order_data = {"quantity": LIVE_REQUESTED_QTY}
        _, _, state = asyncio.run(
            ex._resolve_fill_info(
                order_data, {}, "limit", "SUI-USDT-SWAP", "4177918681638744065"))
        assert state == "partially_filled"
        assert order_data["quantity"] == pytest.approx(LIVE_ENTRY_FILL_CONTRACTS)

    def test_canceled_partial_fill_still_records_actual_qty(self):
        ex = _executor([{
            "avgPx": str(LIVE_ENTRY_PX),
            "accFillSz": str(LIVE_ENTRY_FILL_CONTRACTS),
            "state": "canceled",
        }])
        order_data = {"quantity": LIVE_REQUESTED_QTY}
        _, _, state = asyncio.run(
            ex._resolve_fill_info(
                order_data, {}, "limit", "SUI-USDT-SWAP", "4177918681638744065"))
        assert state == "canceled"
        assert order_data["quantity"] == pytest.approx(LIVE_ENTRY_FILL_CONTRACTS)


class _FakeFillQuality:
    def __init__(self):
        self.fills = []

    def record_fill(self, **kwargs):
        self.fills.append(kwargs)


class _FakeStorage:
    def __init__(self, record):
        self.record = dict(record)
        self.updates = []

    def get_oldest_open_record(self, symbol, strategy_name=None):
        if self.record.get("symbol") == symbol and self.record.get("status", "open") == "open":
            return dict(self.record)
        return None

    def get_latest_open_record(self, symbol, strategy_name=None):
        return self.get_oldest_open_record(symbol, strategy_name)

    def update_trade_record(self, trade_id, updates):
        assert trade_id == self.record["id"]
        self.updates.append(dict(updates))
        self.record.update(updates)
        return True


class _FakeJournal:
    def __init__(self, storage):
        self.sqlite_storage = storage
        self.fills = []

    async def record_fill(self, fill_data):
        self.fills.append(dict(fill_data))


class _FakeCoinsClient:
    def contracts_to_coins(self, symbol, contracts):
        return contracts


def _manager(storage):
    mgr = ConditionalOrderManager.__new__(ConditionalOrderManager)
    mgr._okx_client = _FakeCoinsClient()
    mgr._fill_quality_tracker = _FakeFillQuality()
    mgr._trade_journal = _FakeJournal(storage)
    mgr._exit_arbiter = None
    mgr._infer_strategy_for_symbol = lambda symbol: "grid"
    return mgr


def _live_record(**overrides):
    record = {
        "id": "4177918681638744065",
        "symbol": "SUI-USDT-SWAP",
        "side": "short",
        "strategy_name": "grid",
        "quantity": LIVE_RECORD_QTY,
        "price": LIVE_ENTRY_PX,
        "filled_price": LIVE_ENTRY_PX,
        "leverage": 2,
        "margin": LIVE_RECORD_MARGIN,
        "fees": 0.002909,
        "pnl": 0.0,
        "status": "open",
    }
    record.update(overrides)
    return record


def _algo_order(**overrides):
    base = {
        "algoId": "algo-tp-1",
        "side": "buy",
        "posSide": "short",
        "actualSide": "tp",
        "tpTriggerPx": "0.569",
    }
    base.update(overrides)
    return base


def _algo_detail(**overrides):
    base = {
        "ordId": "4178008035849646081",
        "side": "buy",
        "posSide": "short",
        "accFillSz": str(LIVE_TP_FILL_QTY),
        "avgPx": str(LIVE_TP_FILL_PX),
        "fee": str(-LIVE_TP_FEE),
        "pnl": str(LIVE_TP_PNL),
        "tradeId": "800188636",
        "lever": "2",
        "ordType": "market",
    }
    base.update(overrides)
    return base


class TestAlgoFillDedupAndWriteback:
    async def _drain(self, task):
        if task is not None:
            await task

    async def test_same_trade_id_journals_and_updates_once(self):
        storage = _FakeStorage(_live_record())
        mgr = _manager(storage)
        # 实盘 0.9s 内被两条同步路径各调用一次；第二次必须被去重
        t1 = mgr._persist_algo_fill("SUI-USDT-SWAP", _algo_order(), _algo_detail())
        t2 = mgr._persist_algo_fill("SUI-USDT-SWAP", _algo_order(), _algo_detail())
        for task in (t1, t2):
            await self._drain(task)
        await asyncio.sleep(0)

        assert len(mgr._trade_journal.fills) == 1
        assert len(mgr._fill_quality_tracker.fills) == 1
        assert len(storage.updates) == 1

        # 残仓 7 - 平仓 2 = 5；保证金按剩余量和开仓价重算
        assert storage.record["quantity"] == pytest.approx(5.0)
        assert storage.record["margin"] == pytest.approx(5.0 * LIVE_ENTRY_PX / 2.0)
        assert storage.record["status"] == "open"
        # 已实现部分平仓盈亏/手续费累加到 open 行，供最终全平合并
        assert storage.record["pnl"] == pytest.approx(LIVE_TP_PNL)
        assert storage.record["fees"] == pytest.approx(0.002909 + LIVE_TP_FEE)

    async def test_full_close_marks_record_closed(self):
        storage = _FakeStorage(_live_record(quantity=2.0, margin=0.5818))
        mgr = _manager(storage)
        task = mgr._persist_algo_fill("SUI-USDT-SWAP", _algo_order(), _algo_detail())
        await self._drain(task)

        assert storage.record["status"] == "closed"
        assert storage.record["exit_reason"] == "take_profit"
        assert storage.record["filled_price"] == pytest.approx(LIVE_TP_FILL_PX)
        assert storage.record["close_time"]
        assert storage.record["pnl"] == pytest.approx(LIVE_TP_PNL)
        assert storage.record["fees"] == pytest.approx(0.002909 + LIVE_TP_FEE)
        assert storage.record["quantity"] == pytest.approx(2.0)

    async def test_different_trade_id_is_not_deduped(self):
        storage = _FakeStorage(_live_record())
        mgr = _manager(storage)
        t1 = mgr._persist_algo_fill("SUI-USDT-SWAP", _algo_order(), _algo_detail())
        t2 = mgr._persist_algo_fill(
            "SUI-USDT-SWAP", _algo_order(),
            _algo_detail(tradeId="800192765", ordId="4178090150804665344",
                         accFillSz="3", avgPx="0.5739", fee="-0.00086085",
                         pnl="0.0237"))
        for task in (t1, t2):
            await self._drain(task)
        await asyncio.sleep(0)

        assert len(mgr._trade_journal.fills) == 2
        assert len(storage.updates) == 2
        # 7 - 2 - 3 = 2 剩余
        assert storage.record["quantity"] == pytest.approx(2.0)
        assert storage.record["margin"] == pytest.approx(2.0 * LIVE_ENTRY_PX / 2.0)

    async def test_missing_open_record_still_journals(self):
        storage = _FakeStorage(_live_record(symbol="BTC-USDT-SWAP"))
        mgr = _manager(storage)
        task = mgr._persist_algo_fill("SUI-USDT-SWAP", _algo_order(), _algo_detail())
        await self._drain(task)
        await asyncio.sleep(0)

        assert len(mgr._trade_journal.fills) == 1
        assert storage.updates == []


class TestRestartPartialCloseAggregation:
    """重启后部分平仓聚合不得从 0 覆盖同一 trade_id（r173 恢复口径）。"""

    def test_restored_snapshot_keeps_prior_closed_quantity(self):
        from sqlalchemy import text

        cfg = {"sqlite": {"db_path": ":memory:"}, "trading": {"total_capital": 100.0}}
        storage = SQLiteStorage(cfg)
        TradeJournal(cfg, storage, None)  # 建表
        storage.save_trade_record({
            "id": "rec-r173",
            "symbol": "SUI-USDT-SWAP",
            "strategy_name": "grid",
            "side": "short",
            "order_type": "limit",
            "quantity": 5.0,
            "price": LIVE_ENTRY_PX,
            "filled_price": LIVE_ENTRY_PX,
            "leverage": 2,
            "margin": 5.0 * LIVE_ENTRY_PX / 2.0,
            "pnl": 0.02664275,
            "fees": 0.00434815,
            "status": "open",
            "exit_reason": "manual",
            "create_time": datetime(2026, 12, 12, 2, 34, 44),
            "signal_type": "grid_trade",
            "trace_id": "evt-mxjbs8mz-00097",
        })
        conn = storage.get_connection()
        try:
            conn.execute(text("""
                INSERT INTO trades
                (trade_id, symbol, strategy_name, direction, entry_price, exit_price,
                 quantity, leverage, entry_time, exit_time, fees, pnl, pnl_usdt, win,
                 entry_signal_type, exit_reason, slippage_cost, funding_cost, spread_cost,
                 trace_id, confidence, signal_id, decision_context, mfe_usdt, mae_usdt,
                 direction_gross_pnl_usdt, direction_realized, created_at)
                VALUES
                ('rec-r173', 'SUI-USDT-SWAP', 'grid', 'short', :entry, 0.5739,
                 5.0, 2, '2026-12-12T02:34:42', '2026-12-12T04:00:11',
                 0.00143915, 0.013578549, 0.02664275, 1,
                 'grid_trade', 'take_profit', 0.0014545, 0.0002909, 0.0008727,
                 'evt-mxjbs8mz-00097', 0.7, 'sig-1', '{}', 0.051, 0.001,
                 0.0307, NULL, '2026-12-12T04:00:11')
            """), {"entry": LIVE_ENTRY_PX})
            conn.commit()
        finally:
            conn.close()

        journal = TradeJournal(cfg, storage, None)
        snapshot = journal._open_positions["SUI-USDT-SWAP"]
        assert snapshot.quantity == pytest.approx(5.0)
        assert snapshot.closed_quantity == pytest.approx(5.0)
        assert snapshot.realized_pnl_usdt == pytest.approx(0.02664275)
        assert snapshot.total_fees == pytest.approx(0.00143915)
        assert snapshot.total_slippage_cost == pytest.approx(0.0014545)
        assert snapshot.direction_gross_pnl_usdt == pytest.approx(0.0307)
