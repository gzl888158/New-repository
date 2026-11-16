"""自动恢复链的撤单口径 — 单元测试（#76 反查查出的 #93 / #94）。

- `TradingRecoveryService._action_clear_pending_orders`（#93）：把交易所枚举出来的
  **全部**普通挂单逐个撤掉（只放过 reduceOnly），同一账户上用户手动挂的开仓单会被
  自愈动作静默撤销——与 #80/#84 同一失效族。
- `RecoveryHandler._cancel_action`（#94）：曾写 `await client.cancel_order(order_id)`，
  而签名是 `(symbol, order_id)` 且方法是同步的 → CANCEL 恢复动作一触发就 TypeError，
  从未真正撤过单（scheduler `_config_builder.py:991` 确实在装配它）。
"""

from unittest.mock import MagicMock

import pytest

from app.services.trading_pipeline.recovery_handler import RecoveryAction, RecoveryHandler
from services.trading_recovery import TradingRecoveryService

_CFG = {"execution": {"idempotency_prefix": "okxqt"}, "trading": {"max_drawdown": 0.25}}

_OWN = {"instId": "ETH-USDT-SWAP", "ordId": "111", "clOrdId": "okxqtgridETHUSDT1794grid"}
_MANUAL = {"instId": "SOL-USDT-SWAP", "ordId": "222", "clOrdId": ""}
_MANUAL_REDUCED = {"instId": "BTC-USDT-SWAP", "ordId": "333", "clOrdId": "",
                   "reduceOnly": "true"}


def _service(orders):
    client = MagicMock()
    client.get_orders.return_value = orders
    client.cancel_order.return_value = {"sCode": "0"}
    return TradingRecoveryService(dict(_CFG), client), client


class TestClearPendingOrdersScope:
    @pytest.mark.asyncio
    async def test_manual_open_order_survives_self_heal(self):
        svc, client = _service([_OWN, _MANUAL])

        await svc._action_clear_pending_orders({})

        assert [tuple(c.args) for c in client.cancel_order.call_args_list] == [
            ("ETH-USDT-SWAP", "111")]

    @pytest.mark.asyncio
    async def test_only_manual_orders_means_no_cancel(self):
        svc, client = _service([_MANUAL, _MANUAL_REDUCED])

        await svc._action_clear_pending_orders({})

        client.cancel_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_reduce_only_still_skipped(self):
        """本系统的平仓保护单也不撤（原有语义不能被归属改造带回来）。"""
        svc, client = _service([dict(_MANUAL_REDUCED, clOrdId="okxqttp1"), _OWN])

        await svc._action_clear_pending_orders({})

        assert [tuple(c.args) for c in client.cancel_order.call_args_list] == [
            ("ETH-USDT-SWAP", "111")]


class TestRecoveryCancelAction:
    @pytest.mark.asyncio
    async def test_cancel_called_with_symbol_and_order_id(self):
        handler = RecoveryHandler(dict(_CFG))
        client = MagicMock()
        client.cancel_order.return_value = {"sCode": "0"}
        handler._okx_client = client

        result = await handler._cancel_action("order_failed",
                                              {"order_id": "555", "symbol": "ETH-USDT-SWAP"})

        client.cancel_order.assert_called_once_with("ETH-USDT-SWAP", "555")
        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_missing_symbol_fails_closed(self):
        """没有 symbol 就不动单——绝不猜标的。"""
        handler = RecoveryHandler(dict(_CFG))
        client = MagicMock()
        handler._okx_client = client

        result = await handler._cancel_action("order_failed", {"order_id": "555"})

        client.cancel_order.assert_not_called()
        assert result["status"] == "skipped"

    @pytest.mark.asyncio
    async def test_symbol_from_order_data(self):
        handler = RecoveryHandler(dict(_CFG))
        client = MagicMock()
        client.cancel_order.return_value = {"sCode": "0"}
        handler._okx_client = client

        await handler._cancel_action("order_failed",
                                     {"order_id": "777", "order_data": {"symbol": "BTC-USDT-SWAP"}})

        client.cancel_order.assert_called_once_with("BTC-USDT-SWAP", "777")

    @pytest.mark.asyncio
    async def test_cancel_action_reachable_via_dispatcher(self):
        """经 `_execute_action` 分发时同样走新签名（防回归到 TypeError）。"""
        from app.services.trading_pipeline.recovery_handler import RecoveryTask

        handler = RecoveryHandler(dict(_CFG))
        client = MagicMock()
        client.cancel_order.return_value = {"sCode": "0"}
        handler._okx_client = client
        task = RecoveryTask(action=RecoveryAction.CANCEL, target="order_failed",
                            params={"order_id": "999", "symbol": "XRP-USDT-SWAP"})

        result = await handler._execute_action(task)

        assert result["status"] == "success"
        client.cancel_order.assert_called_once_with("XRP-USDT-SWAP", "999")
