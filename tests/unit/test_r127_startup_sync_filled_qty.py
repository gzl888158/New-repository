"""r127: OrderStartupSynchronizer 成交张数换算崩溃修复（红证先行）。

实盘证据（2026-12-07 13:15:12 / 13:16:10 / 13:17:18 三次启动崩溃循环）：
    AttributeError: 'OrderStartupSynchronizer' object has no attribute '_contracts_to_coins'

触发条件：本地未完结订单与交易所活跃挂单匹配（或需 get_order 单点解析终态）——
正是非正常停机后的启动恢复路径。`_contracts_to_coins` 只定义在
OrderPatrolService 上，OrderStartupSynchronizer 调用了不存在的方法：

  1) run() 匹配分支（原 L807）：AttributeError 直接抛出 run() → 启动崩溃循环；
  2) _resolve_missing_local()（原 L933）：异常被 except 吞掉返回 None →
     订单被判 unresolved_open_order → 闸门关闭（静默降级）。

修复：与同文件 L944 既有正确写法对齐，改用模块级
`_contracts_to_coins_helper(self.okx_client, symbol, contracts)`。
"""
import pytest
from unittest.mock import MagicMock

import execution.order_persistence as order_persistence
from execution.order_persistence import (
    OrderStartupSynchronizer,
    PersistedOrderStatus,
    TradingGate,
)


class _SyncStore:
    def __init__(self, open_orders=None):
        self.open_orders = open_orders or []
        self.transitions = []

    def integrity_check(self):
        return True, "ok"

    def backup(self):
        return "data/backups/test.db"

    def get_open_orders(self):
        return list(self.open_orders)

    def transition_status(self, trace_id, status, **kwargs):
        self.transitions.append((trace_id, status, kwargs))
        for order in self.open_orders:
            if order.get("trace_id") == trace_id:
                order["status"] = status.value
        return True

    def set_exchange_order_id(self, trace_id, exchange_order_id):
        return True

    def _upsert(self, order):
        return True


def _okx_client():
    client = MagicMock()
    # ETH-USDT-SWAP ctVal=0.1：10 张 = 1 币
    client.get_instrument_info.side_effect = lambda symbol: {"ctVal": "0.1", "instId": symbol}
    return client


def _local_open_order() -> dict:
    return {
        "trace_id": "t-r127-match",
        "exchange_order_id": "3112345678",
        "cl_ord_id": "okxqt_r127",
        "symbol": "ETH-USDT-SWAP",
        "status": "pending",
        "create_time": 1_700_000_000.0,
    }


@pytest.mark.asyncio
async def test_startup_sync_matched_open_order_converts_filled_contracts(monkeypatch):
    """本地挂单与交易所挂单匹配：不能抛 AttributeError，且成交张数按 ctVal 换算成币数。"""
    exchange_orders = [{
        "ordId": "3112345678",
        "clOrdId": "okxqt_r127",
        "algoId": "",
        "instId": "ETH-USDT-SWAP",
        "state": "partially_filled",
        "accFillSz": "10",  # 10 张 = 1 币（ctVal 0.1）
        "fillSz": "",
    }]
    monkeypatch.setattr(
        "execution.order_persistence.fetch_open_orders",
        lambda _: exchange_orders,
    )
    store = _SyncStore([_local_open_order()])
    gate = TradingGate()
    service = OrderStartupSynchronizer(store, gate, _okx_client())

    result = await service.run()

    assert result["ok"] is True and result["dirty"] == []
    assert len(store.transitions) == 1
    trace_id, status, kwargs = store.transitions[0]
    assert trace_id == "t-r127-match"
    assert status == PersistedOrderStatus.PARTIAL_FILLED
    assert kwargs["filled_quantity"] == pytest.approx(1.0, rel=1e-9)
    assert gate.is_open()


@pytest.mark.asyncio
async def test_startup_sync_get_order_resolution_converts_filled_contracts(monkeypatch):
    """本地挂单交易所已不在 pending：get_order 解析终态时也必须完成张数→币数换算。

    修复前该路径 AttributeError 被 except 吞掉 → 订单判脏 → 闸门关闭（静默降级）。
    """
    monkeypatch.setattr(
        "execution.order_persistence.fetch_open_orders",
        lambda _: [],  # 交易所已无该单
    )
    client = _okx_client()
    client.get_order.return_value = {
        "ordId": "3112345678",
        "instId": "ETH-USDT-SWAP",
        "state": "filled",
        "accFillSz": "10",  # 10 张 = 1 币
    }
    store = _SyncStore([_local_open_order()])
    gate = TradingGate()
    service = OrderStartupSynchronizer(store, gate, client)

    result = await service.run()

    assert result["ok"] is True and result["dirty"] == []
    assert len(store.transitions) == 1
    _trace_id, status, kwargs = store.transitions[0]
    assert status == PersistedOrderStatus.FILLED
    assert kwargs["filled_quantity"] == pytest.approx(1.0, rel=1e-9)
    assert gate.is_open()
