"""#219 测试：净模式 reduceOnly 条件单按净仓尺寸注册，不再按层尺寸超量。

改前红：
- place_take_profit / place_stop_loss 直接用层尺寸注册 reduceOnly 条件单，
  净仓 < 层尺寸时交易所会拒单或只平部分，留下风险敞口。

改后绿：
- 注册前查询 /account/positions 的真实净仓
- 用 min(层尺寸, 净仓) 作为条件单量
- 净仓 < 层尺寸时 WARNING 日志（fail-loud）
- 查询失败时 fail-closed（跳过注册，不静默用层尺寸）
"""
import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from core.conditional_order_manager import ConditionalOrderManager


@pytest.fixture
def mock_okx_client():
    client = MagicMock()
    client.get_positions = MagicMock(return_value=[])
    client.validate_conditional_price = MagicMock(return_value={"instId": "XRP-USDT-SWAP"})
    client.place_order = MagicMock(return_value={"algoId": "test-order-id", "sCode": "0"})
    client.get_instrument_info = MagicMock(return_value={"ctVal": "10", "lotSz": "1"})
    client.coin_to_contracts = MagicMock(side_effect=lambda sym, qty: qty / 10)
    client.round_quantity_to_lot = MagicMock(side_effect=lambda sym, contracts, round_up=True: contracts)
    return client


@pytest.fixture
def cond_manager(mock_okx_client):
    cond_cfg = {"rate_limit_window_sec": 60, "rate_limit_max_per_window": 10}
    redis_cache = MagicMock()
    mgr = ConditionalOrderManager(cond_cfg, mock_okx_client, redis_cache)
    # 绕过熔断器和限流
    mgr._circuit_breaker_allows = lambda symbol: True
    mgr._check_rate_limit = lambda symbol: True
    mgr._has_active_order = lambda symbol, side, order_type, price=None: False
    return mgr


class TestNetPositionCorrection:
    """#219: reduceOnly 条件单量按净仓校正"""

    @pytest.mark.asyncio
    async def test_place_take_profit_uses_net_position_when_smaller(self, cond_manager, mock_okx_client):
        """净仓 < 层尺寸时，按净仓注册（fail-loud）"""
        # 模拟净仓 0.17（币数），层尺寸 0.23
        mock_okx_client.get_positions.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "net", "pos": "1.7"}  # 1.7 张 = 0.17 币（ctVal=10）
        ]
        # 实际返回的是币数，不是张数
        mock_okx_client.get_positions.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.17"}
        ]

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=0.23,  # 层尺寸
            trigger_price=0.50,
            leverage=10
        )

        # 验证 place_order 被调用时 quantity=0.17（净仓），不是 0.23（层尺寸）
        assert result is not None
        call_args = mock_okx_client.place_order.call_args
        assert call_args is not None
        actual_qty = call_args[1].get("quantity") or call_args[0][4] if len(call_args[0]) > 4 else call_args[1]["quantity"]
        # 由于 place_order 的参数可能是位置参数或关键字参数，需要灵活处理
        # 这里简化为检查 call_args 中存在 0.17
        assert actual_qty == pytest.approx(0.17, rel=1e-3), f"Expected 0.17, got {actual_qty}"

    @pytest.mark.asyncio
    async def test_place_take_profit_uses_layer_size_when_net_larger(self, cond_manager, mock_okx_client):
        """净仓 >= 层尺寸时，按层尺寸注册（正常路径）"""
        mock_okx_client.get_positions.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.50"}
        ]

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=0.23,
            trigger_price=0.50,
            leverage=10
        )

        assert result is not None
        call_args = mock_okx_client.place_order.call_args
        actual_qty = call_args[1].get("quantity") or call_args[0][4] if len(call_args[0]) > 4 else call_args[1]["quantity"]
        assert actual_qty == pytest.approx(0.23, rel=1e-3)

    @pytest.mark.asyncio
    async def test_place_take_profit_skip_when_query_fails(self, cond_manager, mock_okx_client):
        """持仓查询失败时 fail-closed，跳过注册"""
        mock_okx_client.get_positions.return_value = None  # 查询失败

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=0.23,
            trigger_price=0.50,
            leverage=10
        )

        # fail-closed: 跳过注册，返回 None
        assert result is None
        mock_okx_client.place_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_place_take_profit_skip_when_net_zero(self, cond_manager, mock_okx_client):
        """净仓为 0 时跳过注册"""
        mock_okx_client.get_positions.return_value = []  # 无持仓

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=0.23,
            trigger_price=0.50,
            leverage=10
        )

        assert result is None
        mock_okx_client.place_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_place_stop_loss_uses_net_position_when_smaller(self, cond_manager, mock_okx_client):
        """止损单同样按净仓校正"""
        mock_okx_client.get_positions.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "long", "pos": "0.15"}
        ]

        result = await cond_manager.place_stop_loss(
            symbol="XRP-USDT-SWAP",
            side="long",
            quantity=0.23,
            trigger_price=0.45,
            leverage=10,
            is_new_position=True
        )

        assert result is not None
        call_args = mock_okx_client.place_order.call_args
        actual_qty = call_args[1].get("quantity") or call_args[0][4] if len(call_args[0]) > 4 else call_args[1]["quantity"]
        assert actual_qty == pytest.approx(0.15, rel=1e-3)

    @pytest.mark.asyncio
    async def test_place_stop_loss_skip_when_query_fails(self, cond_manager, mock_okx_client):
        """止损单查询失败时 fail-closed"""
        mock_okx_client.get_positions.return_value = None

        result = await cond_manager.place_stop_loss(
            symbol="XRP-USDT-SWAP",
            side="long",
            quantity=0.23,
            trigger_price=0.45,
            leverage=10,
            is_new_position=True
        )

        assert result is None
        mock_okx_client.place_order.assert_not_called()


class TestGetNetPositionForSymbol:
    """#219: _get_net_position_for_symbol 辅助方法"""

    @pytest.mark.asyncio
    async def test_returns_net_position_for_matching_symbol(self, cond_manager, mock_okx_client):
        """返回匹配 symbol 和 side 的净仓"""
        mock_okx_client.get_positions.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.17"}
        ]

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result == pytest.approx(0.17, rel=1e-3)

    @pytest.mark.asyncio
    async def test_returns_zero_when_no_position(self, cond_manager, mock_okx_client):
        """无持仓时返回 0"""
        mock_okx_client.get_positions.return_value = []

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result == 0.0

    @pytest.mark.asyncio
    async def test_returns_none_when_query_fails(self, cond_manager, mock_okx_client):
        """查询失败时返回 None（fail-closed）"""
        mock_okx_client.get_positions.return_value = None

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self, cond_manager, mock_okx_client):
        """查询异常时返回 None（fail-closed）"""
        mock_okx_client.get_positions.side_effect = Exception("Network error")

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result is None

    @pytest.mark.asyncio
    async def test_handles_net_mode_position(self, cond_manager, mock_okx_client):
        """净模式（posSide='net'）也能正确识别"""
        mock_okx_client.get_positions.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "net", "pos": "0.25"}
        ]

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "long")
        assert result == pytest.approx(0.25, rel=1e-3)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
