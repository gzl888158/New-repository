"""未成交入场单落库门禁回归测试（ghost_close 源头修复）。

覆盖 FillGateMixin：
- 未成交限价/post_only 入场单写 pending_fill，不产生 status='open' 记录
- 成交确认后按实际成交量转正 open，字段完整
- 成交状态未知/查询异常/字段缺失时 fail-open，照旧写 open
- 已成交入场单落库行为不变
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from execution.order_executor import OrderExecutor
from execution.order_executor._fill_gate import PENDING_FILL


class FakeStorage:
    """内存版 sqlite_storage：save 插入、update 仅更新已存在记录。"""

    def __init__(self, fail_pending_query=False):
        self.records = {}
        self.updates = []
        self.fail_pending_query = fail_pending_query

    def save_trade_record(self, trade):
        self.records[trade["id"]] = dict(trade)

    def update_trade_record(self, rec_id, update):
        self.updates.append((rec_id, update))
        if rec_id in self.records:
            self.records[rec_id].update(update)

    def get_trade_records_by_status(self, status):
        if status == PENDING_FILL and self.fail_pending_query:
            raise RuntimeError("db unavailable")
        return [dict(r) for r in self.records.values() if r.get("status") == status]


class FakeOkxClient:
    def __init__(self, coins_per_contract=0.01):
        self.coins_per_contract = coins_per_contract

    def contracts_to_coins(self, symbol, contracts):
        return float(contracts) * self.coins_per_contract


def _build_executor(storage=None, active=None, coins_per_contract=0.01):
    executor = OrderExecutor.__new__(OrderExecutor)
    executor.sqlite_storage = storage or FakeStorage()
    executor._active_orders = active if active is not None else {}
    executor.okx_client = FakeOkxClient(coins_per_contract)
    return executor


def _trade(order_id="ord_1", quantity=10):
    return {
        "id": order_id,
        "symbol": "BTC-USDT-SWAP",
        "strategy_name": "grid",
        "side": "buy",
        "order_type": "limit",
        "signal_type": "grid_long",
        "quantity": quantity,
        "price": 65000.0,
        "filled_price": 0,
        "leverage": 10,
        "margin": quantity * 65000.0 / 10,
        "pnl": 0,
        "pnl_percent": 0,
        "fees": 0.0,
        "trace_id": "tr_1",
    }


class TestFillGateNoGhost:
    def test_unfilled_entry_not_open(self):
        """defer_conditional=True 且仍在追踪 → pending_fill，不产生 open 记录"""
        storage = FakeStorage()
        executor = _build_executor(storage=storage, active={"ord_1": {"status": "pending"}})

        executor._save_entry_trade_record(_trade(), "ord_1", True)

        assert storage.records["ord_1"]["status"] == PENDING_FILL
        assert storage.get_trade_records_by_status("open") == []
        assert storage.updates == [], "追踪仍持有该单时不应额外改写状态"

    def test_fill_promotes_to_open_with_full_fields(self):
        """成交确认后按实际成交量转正 open，id/symbol/side/quantity/price 完整"""
        storage = FakeStorage()
        executor = _build_executor(storage=storage, active={"ord_1": {"status": "pending"}})
        executor._save_entry_trade_record(_trade(), "ord_1", True)

        executor._promote_pending_fill_record(
            "ord_1", 8, 65100.0, {"symbol": "BTC-USDT-SWAP", "leverage": 10}
        )

        rec = storage.records["ord_1"]
        assert rec["status"] == "open"
        assert rec["filled_price"] == 65100.0
        assert rec["quantity"] == pytest.approx(0.08), "按实际成交张数换算币数"
        assert rec["margin"] == pytest.approx(0.08 * 65100.0 / 10)
        assert rec["id"] == "ord_1"
        assert rec["symbol"] == "BTC-USDT-SWAP"
        assert rec["side"] == "buy"
        assert rec["price"] == 65000.0
        assert storage.get_trade_records_by_status(PENDING_FILL) == []

    def test_status_unknown_fails_open(self):
        """无法确认未成交（追踪已消费/属性缺失）→ 照旧写 open"""
        storage = FakeStorage()
        executor = _build_executor(storage=storage, active={})
        executor._save_entry_trade_record(_trade(), "ord_1", True)
        assert storage.records["ord_1"]["status"] == "open"

        executor2 = OrderExecutor.__new__(OrderExecutor)
        executor2.sqlite_storage = FakeStorage()
        executor2.okx_client = FakeOkxClient()
        executor2._save_entry_trade_record(_trade("ord_2"), "ord_2", True)
        assert executor2.sqlite_storage.records["ord_2"]["status"] == "open"

    def test_promote_failure_still_opens_record(self):
        """成交量换算异常/字段缺失时仍转正 open（fail-open）"""
        storage = FakeStorage()
        executor = _build_executor(storage=storage, active={"ord_1": {"status": "pending"}})
        executor._save_entry_trade_record(_trade(), "ord_1", True)

        executor._promote_pending_fill_record("ord_1", 8, 65100.0, {})

        rec = storage.records["ord_1"]
        assert rec["status"] == "open"
        assert rec["filled_price"] == 65100.0

    def test_pending_query_failure_is_noop(self):
        """待成交记录查询异常 → 转正/清理静默跳过，不影响主流程"""
        storage = FakeStorage(fail_pending_query=True)
        executor = _build_executor(storage=storage, active={"ord_1": {"status": "pending"}})
        executor._save_entry_trade_record(_trade(), "ord_1", True)

        executor._promote_pending_fill_record("ord_1", 8, 65100.0, {"symbol": "BTC-USDT-SWAP", "leverage": 10})
        executor._close_pending_fill_record("ord_1")

        assert storage.updates == []
        assert storage.records["ord_1"]["status"] == PENDING_FILL

    def test_filled_entry_behaviour_unchanged(self):
        """已成交入场单（defer_conditional=False）落库行为与改动前一致"""
        storage = FakeStorage()
        executor = _build_executor(storage=storage, active={"ord_1": {"status": "pending"}})
        trade = _trade()

        executor._save_entry_trade_record(trade, "ord_1", False)

        rec = storage.records["ord_1"]
        assert rec["status"] == "open"
        assert rec["quantity"] == trade["quantity"]
        assert rec["price"] == trade["price"]
        assert storage.updates == []

    def test_canceled_closes_pending_record(self):
        """撤单/终态未成交：pending_fill 清理为 closed，不再进入 ghost_close 统计"""
        storage = FakeStorage()
        executor = _build_executor(storage=storage, active={"ord_1": {"status": "pending"}})
        executor._save_entry_trade_record(_trade(), "ord_1", True)

        executor._close_pending_fill_record("ord_1", "canceled")

        rec = storage.records["ord_1"]
        assert rec["status"] == "closed"
        assert rec["exit_reason"] == "canceled"
        assert rec["pnl"] == 0.0
        assert storage.get_trade_records_by_status("open") == []
