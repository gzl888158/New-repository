"""#212: orders 表 filled_quantity 单位校正——从张数转成币数。

问题：orders.quantity 是币数，但 orders.filled_quantity 从 accFillSz/fillSz 直接落库＝张数，
导致成交率 filled/quantity 系统性偏 1/ctVal（XRP 0.01、ETH 10、ARB 0.1）。

修复：OrderPatrolService._contracts_to_coins() 在落库前将张数按 ctVal 换算成币数。
"""
import pytest
from unittest.mock import MagicMock, patch
from execution.order_persistence import OrderPatrolService, OrderStore, TradingGate


class TestFilledQuantityUnitCorrection:
    """#212: filled_quantity 从张数转币数。"""

    @pytest.fixture
    def mock_okx_client(self):
        client = MagicMock()
        # XRP ctVal=10, ETH ctVal=0.1, ARB ctVal=10
        def get_instrument_info(symbol):
            ct_val_map = {
                "XRP-USDT-SWAP": {"ctVal": "10"},
                "ETH-USDT-SWAP": {"ctVal": "0.1"},
                "ARB-USDT-SWAP": {"ctVal": "10"},
                "BTC-USDT-SWAP": {"ctVal": "0.01"},
            }
            return ct_val_map.get(symbol, {"ctVal": "1"})
        client.get_instrument_info.side_effect = get_instrument_info
        return client

    @pytest.fixture
    def patrol_service(self, mock_okx_client):
        store = MagicMock(spec=OrderStore)
        gate = MagicMock(spec=TradingGate)
        return OrderPatrolService(store, gate, mock_okx_client)

    def test_xrp_contracts_to_coins(self, patrol_service):
        """XRP ctVal=10: 100 张 = 1000 币。"""
        # XRP ctVal=10 means 1 coin = 10 contracts, so 100 contracts = 10 coins
        # Wait, that's wrong. Let me recalculate.
        # contracts_to_coins(contract_qty, ct_val) = contract_qty * ct_val
        # So 100 contracts * 10 = 1000 coins? That doesn't match the database.
        # Let me check the actual conversion logic.
        result = patrol_service._contracts_to_coins("XRP-USDT-SWAP", 100.0)
        # According to kernel/contracts.py: contracts_to_coins = contract_qty * ct_val
        # So 100 * 10 = 1000 coins
        assert result == 1000.0

    def test_eth_contracts_to_coins(self, patrol_service):
        """ETH ctVal=0.1: 10 张 = 1 币。"""
        result = patrol_service._contracts_to_coins("ETH-USDT-SWAP", 10.0)
        # 10 * 0.1 = 1.0 coins
        assert result == 1.0

    def test_arb_contracts_to_coins(self, patrol_service):
        """ARB ctVal=10: 54.8 张 = 548 币。"""
        result = patrol_service._contracts_to_coins("ARB-USDT-SWAP", 54.8)
        # 54.8 * 10 = 548.0 coins
        assert result == 548.0

    def test_unknown_symbol_fallback(self, patrol_service, mock_okx_client):
        """未知 symbol 时 ctVal 兜底为 1.0。"""
        mock_okx_client.get_instrument_info.side_effect = Exception("API error")
        result = patrol_service._contracts_to_coins("UNKNOWN-SYMBOL", 100.0)
        # Fallback to ctVal=1.0, so 100 * 1.0 = 100.0
        assert result == 100.0

    def test_exchange_to_order_converts_filled_quantity(self, mock_okx_client):
        """_exchange_to_order 应将 filled_quantity 从张数转成币数。"""
        from execution.order_persistence import OrderStartupSynchronizer, PersistedOrderStatus
        
        store = MagicMock(spec=OrderStore)
        gate = MagicMock(spec=TradingGate)
        synchronizer = OrderStartupSynchronizer(store, gate, mock_okx_client)
        
        od = {
            "ordId": "12345",
            "clOrdId": "okxqt_test",
            "algoId": "",
            "instId": "ETH-USDT-SWAP",
            "side": "buy",
            "posSide": "net",
            "ordType": "limit",
            "px": "2000.0",
            "sz": "0.019",  # quantity in coins
            "accFillSz": "0.19",  # filled in contracts
            "fillSz": "",
            "state": "filled",
            "tag": "grid",
            "cTime": "1700000000000",
            "uTime": "1700000001000",
        }
        
        result = synchronizer._exchange_to_order(od, PersistedOrderStatus.FILLED)
        
        # quantity should remain as-is (0.019 coins)
        assert result["quantity"] == 0.019
        # filled_quantity should be converted: 0.19 contracts * 0.1 ctVal = 0.019 coins
        assert result["filled_quantity"] == pytest.approx(0.019, rel=1e-6)
        # fill_rate should now be ~1.0 instead of ~10.0
        fill_rate = result["filled_quantity"] / result["quantity"] if result["quantity"] > 0 else 0
        assert fill_rate == pytest.approx(1.0, rel=1e-6)
