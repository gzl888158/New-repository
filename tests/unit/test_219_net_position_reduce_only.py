"""#219 测试：净模式 reduceOnly 条件单按净仓尺寸注册，不再按层尺寸超量。

改前红（#219 初版）：
- place_take_profit / place_stop_loss 直接用层尺寸注册 reduceOnly 条件单，
  净仓 < 层尺寸时交易所会拒单或只平部分，留下风险敞口。

改后绿（#219 初版）：
- 注册前查询 /account/positions 的真实净仓
- 用 min(层尺寸, 净仓) 作为条件单量
- 净仓 < 层尺寸时 WARNING 日志（fail-loud）
- 查询失败时 fail-closed（跳过注册，不静默用层尺寸）

量纲修复（2026-12-15 实盘暴露，r179）：
- 改前红：_get_net_position_for_symbol 直接返回交易所 positions.pos（合约张数），
  调用方按币数与层尺寸比较（XRP ctVal=100：0.07 张=7 XRP 被当 0.07 币比较），
  #219 分支恒真 → quantity 被置 0.07 → _place_conditional_order 按币换张 0.0007 张
  → round_quantity_to_lot(min_one_lot) 钳成 0.01 张/笔（交易所 SL 仅覆盖 2/7 XRP）。
- 改后绿：pos（张）经 contracts_to_coins 按 ctVal 换算为币数后返回；ctVal 缺失或换算
  异常一律 fail-closed 返回 None（不把张数当币数）。
"""
import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from core.conditional_order_manager import ConditionalOrderManager


@pytest.fixture
def mock_okx_client():
    client = MagicMock()
    # r179 批外②：COM 改用 get_positions_checked（保 None=查询失败语义；get_positions 会吞成 []）
    client.get_positions_checked = MagicMock(return_value=[])
    client.validate_conditional_price = MagicMock(return_value={"instId": "XRP-USDT-SWAP"})
    client.place_order = MagicMock(return_value={"algoId": "test-order-id", "sCode": "0"})
    client.get_instrument_info = MagicMock(return_value={"ctVal": "10", "lotSz": "1"})
    client.coin_to_contracts = MagicMock(side_effect=lambda sym, qty: qty / 10)
    client.contracts_to_coins = MagicMock(side_effect=lambda sym, contracts: contracts * 10)
    client.round_quantity_to_lot = MagicMock(side_effect=lambda sym, contracts, round_up=True: contracts)
    return client


@pytest.fixture
def cond_manager(mock_okx_client, tmp_path):
    cond_cfg = {"rate_limit_window_sec": 60, "rate_limit_max_per_window": 10}
    redis_cache = MagicMock()
    mgr = ConditionalOrderManager(cond_cfg, mock_okx_client, redis_cache)
    # 隔离状态文件到 tmp_path：实盘在跑时测试绝不落盘 data/conditional_orders.json
    mgr._orders_file = str(tmp_path / "conditional_orders.json")
    mgr._active_orders = {}
    # 绕过熔断器和限流
    mgr._circuit_breaker_allows = lambda symbol: True
    mgr._check_rate_limit = lambda symbol: True
    mgr._has_active_order = lambda symbol, side, order_type, price=None: False
    return mgr


def _placed_qty(mock_okx_client):
    call_args = mock_okx_client.place_order.call_args
    assert call_args is not None
    if "quantity" in call_args[1]:
        return call_args[1]["quantity"]
    return call_args[0][4]


class TestNetPositionCorrection:
    """#219: reduceOnly 条件单量按净仓校正（pos=张数，经 ctVal=10 换币后与层尺寸比较）"""

    @pytest.mark.asyncio
    async def test_place_take_profit_uses_net_position_when_smaller(self, cond_manager, mock_okx_client):
        """净仓（币） < 层尺寸时，按净仓注册（fail-loud）"""
        # 交易所 pos 为张数：-0.17 张 × ctVal 10 = 1.7 币 < 层尺寸 2.3 币
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.17"}
        ]

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=2.3,  # 层尺寸（币）
            trigger_price=0.50,
            leverage=10
        )

        assert result == "test-order-id"
        assert _placed_qty(mock_okx_client) == pytest.approx(1.7, rel=1e-3)
        assert cond_manager._active_orders["test-order-id"]["quantity"] == pytest.approx(1.7, rel=1e-3)

    @pytest.mark.asyncio
    async def test_place_take_profit_uses_layer_size_when_net_larger(self, cond_manager, mock_okx_client):
        """净仓（币） >= 层尺寸时，按层尺寸注册（正常路径）"""
        # -0.50 张 × 10 = 5.0 币 >= 层尺寸 2.3 币
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.50"}
        ]

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=2.3,
            trigger_price=0.50,
            leverage=10
        )

        assert result is not None
        assert _placed_qty(mock_okx_client) == pytest.approx(2.3, rel=1e-3)

    @pytest.mark.asyncio
    async def test_place_take_profit_skip_when_query_fails(self, cond_manager, mock_okx_client):
        """持仓查询失败时 fail-closed，跳过注册"""
        mock_okx_client.get_positions_checked.return_value = None  # 查询失败

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=2.3,
            trigger_price=0.50,
            leverage=10
        )

        # fail-closed: 跳过注册，返回 None
        assert result is None
        mock_okx_client.place_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_place_take_profit_skip_when_net_zero(self, cond_manager, mock_okx_client):
        """净仓为 0 时跳过注册"""
        mock_okx_client.get_positions_checked.return_value = []  # 无持仓

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=2.3,
            trigger_price=0.50,
            leverage=10
        )

        assert result is None
        mock_okx_client.place_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_place_stop_loss_uses_net_position_when_smaller(self, cond_manager, mock_okx_client):
        """止损单同样按净仓校正：0.15 张 × 10 = 1.5 币 < 层尺寸 2.3 币"""
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "long", "pos": "0.15"}
        ]

        result = await cond_manager.place_stop_loss(
            symbol="XRP-USDT-SWAP",
            side="long",
            quantity=2.3,
            trigger_price=0.45,
            leverage=10,
            is_new_position=True
        )

        assert result is not None
        assert _placed_qty(mock_okx_client) == pytest.approx(1.5, rel=1e-3)

    @pytest.mark.asyncio
    async def test_place_stop_loss_skip_when_query_fails(self, cond_manager, mock_okx_client):
        """止损单查询失败时 fail-closed"""
        mock_okx_client.get_positions_checked.return_value = None

        result = await cond_manager.place_stop_loss(
            symbol="XRP-USDT-SWAP",
            side="long",
            quantity=2.3,
            trigger_price=0.45,
            leverage=10,
            is_new_position=True
        )

        assert result is None
        mock_okx_client.place_order.assert_not_called()


class TestGetNetPositionForSymbol:
    """#219: _get_net_position_for_symbol 辅助方法（返回币数）"""

    @pytest.mark.asyncio
    async def test_returns_net_position_for_matching_symbol(self, cond_manager, mock_okx_client):
        """返回匹配 symbol 和 side 的净仓（币数，pos 张数 × ctVal 10）"""
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.17"}
        ]

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result == pytest.approx(1.7, rel=1e-3)

    @pytest.mark.asyncio
    async def test_returns_zero_when_no_position(self, cond_manager, mock_okx_client):
        """无持仓时返回 0"""
        mock_okx_client.get_positions_checked.return_value = []

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result == 0.0

    @pytest.mark.asyncio
    async def test_returns_none_when_query_fails(self, cond_manager, mock_okx_client):
        """查询失败时返回 None（fail-closed）"""
        mock_okx_client.get_positions_checked.return_value = None

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self, cond_manager, mock_okx_client):
        """查询异常时返回 None（fail-closed）"""
        mock_okx_client.get_positions_checked.side_effect = Exception("Network error")

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result is None

    @pytest.mark.asyncio
    async def test_handles_net_mode_position(self, cond_manager, mock_okx_client):
        """净模式（posSide='net'）也能正确识别（0.25 张 × 10 = 2.5 币）"""
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "net", "pos": "0.25"}
        ]

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "long")
        assert result == pytest.approx(2.5, rel=1e-3)


class TestNetPositionUnitsXrpRegression:
    """r179 量纲修复回归：XRP-USDT-SWAP 真实几何（ctVal=100、lotSz=0.01）。

    实盘事故复现：持仓 short 0.07 张（=7 XRP），层尺寸 7.0 币。
    改前：_get_net_position_for_symbol 返回 0.07（张）< 7.0 → quantity=0.07 币
    → coin_to_contracts=0.0007 张 → round_to_lot(min_one_lot) 钳到 0.01 张/笔。
    改后：返回 7.0 币 → #219 不缩量 → place_order 收 7.0 币 → 0.07 张。
    """

    @staticmethod
    def _xrp_client(mock_okx_client):
        mock_okx_client.get_instrument_info.return_value = {"ctVal": "100", "lotSz": "0.01", "minSz": "0.01"}
        mock_okx_client.coin_to_contracts = MagicMock(side_effect=lambda sym, qty: qty / 100)
        mock_okx_client.contracts_to_coins = MagicMock(side_effect=lambda sym, contracts: contracts * 100)
        mock_okx_client.round_quantity_to_lot = MagicMock(
            side_effect=lambda sym, contracts, round_up=False: max(0.01, round(contracts / 0.01) * 0.01))
        mock_okx_client.get_ticker = MagicMock(return_value={"last": "0.7414"})  # 现价≈实盘 13:00 探针
        return mock_okx_client

    @pytest.mark.asyncio
    async def test_xrp_pos_contracts_converted_to_coins(self, cond_manager, mock_okx_client):
        """pos=-0.07 张（XRP ctVal=100）→ 返回 7.0 币，而非 0.07"""
        self._xrp_client(mock_okx_client)
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.07"}
        ]

        result = await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short")
        assert result == pytest.approx(7.0, rel=1e-6)

    @pytest.mark.asyncio
    async def test_stop_loss_full_layer_quantity_for_xrp_short(self, cond_manager, mock_okx_client):
        """SL：层尺寸 7.0 币，净仓 0.07 张=7.0 币 → place_order quantity=7.0 币（sz=0.07 张，不再钳 0.01）"""
        self._xrp_client(mock_okx_client)
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.07"}
        ]

        result = await cond_manager.place_stop_loss(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=7.0,
            trigger_price=0.7535,
            leverage=2,
            is_new_position=False
        )

        assert result == "test-order-id"
        qty = _placed_qty(mock_okx_client)
        assert qty == pytest.approx(7.0, rel=1e-6)  # 币口径，不被误缩成 0.07
        assert mock_okx_client.coin_to_contracts("XRP-USDT-SWAP", qty) == pytest.approx(0.07, rel=1e-6)  # 张数
        assert cond_manager._active_orders["test-order-id"]["quantity"] == pytest.approx(7.0, rel=1e-6)

    @pytest.mark.asyncio
    async def test_take_profit_stage_quantity_for_xrp_short(self, cond_manager, mock_okx_client):
        """TP：分层量 2.8 币（40%），净仓 0.07 张=7.0 币 → place_order quantity=2.8 币"""
        self._xrp_client(mock_okx_client)
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.07"}
        ]

        result = await cond_manager.place_take_profit(
            symbol="XRP-USDT-SWAP",
            side="short",
            quantity=2.8,
            trigger_price=0.737,
            leverage=2
        )

        assert result == "test-order-id"
        assert _placed_qty(mock_okx_client) == pytest.approx(2.8, rel=1e-6)

    @pytest.mark.asyncio
    async def test_inherit_sl_quantity_fallback_returns_coins(self, cond_manager, mock_okx_client):
        """_inherit_sl_quantity 回退路径同样得到币数（7.0 币），供 tighten_stop_loss 的 SL 量使用"""
        self._xrp_client(mock_okx_client)
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.07"}
        ]

        qty = await cond_manager._inherit_sl_quantity("XRP-USDT-SWAP", "short", [("old-oid", {"quantity": 0})])
        assert qty == pytest.approx(7.0, rel=1e-6)

    @pytest.mark.asyncio
    async def test_missing_ctval_fails_closed(self, cond_manager, mock_okx_client):
        """ctVal 缺失（instrument info 不可得）→ fail-closed None，不把张数当币数"""
        self._xrp_client(mock_okx_client)
        mock_okx_client.get_instrument_info.return_value = None
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.07"}
        ]

        assert await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short") is None
        result = await cond_manager.place_stop_loss(
            symbol="XRP-USDT-SWAP", side="short", quantity=7.0, trigger_price=0.7535, leverage=2, is_new_position=False
        )
        assert result is None
        mock_okx_client.place_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_conversion_exception_fails_closed(self, cond_manager, mock_okx_client):
        """contracts_to_coins 异常 → fail-closed None"""
        self._xrp_client(mock_okx_client)
        mock_okx_client.contracts_to_coins.side_effect = RuntimeError("ctVal parse error")
        mock_okx_client.get_positions_checked.return_value = [
            {"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-0.07"}
        ]

        assert await cond_manager._get_net_position_for_symbol("XRP-USDT-SWAP", "short") is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
