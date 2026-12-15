"""r179 批外②：COM 持仓查询失败语义 fail-closed（get_positions → get_positions_checked）
＋ 孤儿/配额清理撤单未获交易所确认时不得摘登记。

由头（2026-12-15 14:06–14:12 实盘，Cloudflare HTTP 403 突发 872 条期间）：
- `OKXClient.get_positions()` 把 `get_positions_checked()` 的 None（查询失败）吞成 `[]`；
  COM 里 8 处 `get_positions()` 后紧跟 `if positions is None` 的守卫全是死代码：
  14:08:47–14:09:19 `cleanup_orphaned_orders` 把 403 查询失败当「确认无仓」，
  判定 4 条在持条件单为孤儿并尝试撤单；`cancel_algo_order` 遇 403 返回 None 不抛异常，
  函数仍计 `Cleaned orphaned conditional order` 并 pop 登记落盘（fail-open）。
- 同族：#219 `_get_net_position_for_symbol` 的 None fail-closed、P1-5
  `_find_exchange_position_qty` 的「None=查询失败不得此刻仓」、`heartbeat_check`
  的 None 跳过、`_handle_51261_overflow` 的持仓清单、`cancel_all_conditional_orders`
  的撤单结果检查。
- 附带：`get_protection_view` 的 `elf._okx_client`（NameError 恒被 except 吞）。

改前红：下列用例在 HEAD（3cf9c09）上失败；改后绿。
"""
import asyncio
import inspect
from unittest.mock import AsyncMock, Mock, patch

import pytest

from core.conditional_order_manager import ConditionalOrderManager


class _ProdSemanticsClient:
    """镜像 OKXClient 的持仓查询语义：checked 保 None，get_positions 把 None 吞成 []。"""

    def __init__(self, checked_result):
        self.checked_result = checked_result
        self.cancel_calls = []
        self.cancel_returns = {"success": True}
        self.exchange_orders = []
        self.algo_orders = []

    def get_positions_checked(self):
        return self.checked_result

    def get_positions(self):
        r = self.get_positions_checked()
        return r if r is not None else []

    def cancel_algo_order(self, symbol, algo_id):
        self.cancel_calls.append((symbol, algo_id))
        return self.cancel_returns

    def cancel_order(self, symbol, order_id):
        self.cancel_calls.append((symbol, order_id))
        return self.cancel_returns

    async def get_algo_orders_async(self):
        return self.exchange_orders

    def get_algo_orders(self, *args, **kwargs):
        return self.algo_orders


def _make_com(client, tmp_path):
    cfg = {"conditional_order": {"sync_interval_sec": 15, "heartbeat_interval_sec": 15,
                                 "rate_limit_window_sec": 60, "rate_limit_max_per_window": 10}}
    with patch.object(ConditionalOrderManager, "_load_active_orders"):
        com = ConditionalOrderManager(cfg, client, Mock())
    com._orders_file = str(tmp_path / "conditional_orders.json")
    com._save_active_orders = Mock()
    return com


def _not_protected():
    return patch("core.conditional_order_manager.is_protected_symbol",
                 side_effect=lambda symbol, reason="": False)


class TestStructuralGate:
    def test_com_has_no_lenient_get_positions_calls(self):
        """.get_positions( 在 COM 中会把查询失败吞成 []，None 守卫即死代码——一律用 checked。"""
        src = inspect.getsource(ConditionalOrderManager)
        assert ".get_positions(" not in src


class TestCleanupFailClosed:
    @pytest.mark.asyncio
    async def test_positions_query_failure_skips_cleanup(self, tmp_path):
        """403 查询失败（checked=None）绝不能降级成空仓→误撤在持保护单。"""
        client = _ProdSemanticsClient(None)
        com = _make_com(client, tmp_path)
        com._active_orders = {"SL1": {"symbol": "XRP-USDT-SWAP", "side": "long", "is_algo": True}}

        with _not_protected():
            cleaned = await com.cleanup_orphaned_orders()

        assert cleaned == 0
        assert client.cancel_calls == [], "持仓查询失败被当成空仓→向交易所发撤单"
        assert "SL1" in com._active_orders
        com._save_active_orders.assert_not_called()

    @pytest.mark.asyncio
    async def test_algo_cancel_unconfirmed_keeps_registration(self, tmp_path):
        """cancel_algo_order 返回 None（如 HTTP 403）不抛异常：未获确认不得摘登记。"""
        client = _ProdSemanticsClient([])
        client.cancel_returns = None
        com = _make_com(client, tmp_path)
        com._active_orders = {"SL1": {"symbol": "XRP-USDT-SWAP", "side": "long", "is_algo": True}}

        with _not_protected():
            cleaned = await com.cleanup_orphaned_orders()

        assert cleaned == 0
        assert client.cancel_calls == [("XRP-USDT-SWAP", "SL1")], "仍应尝试撤单"
        assert "SL1" in com._active_orders, "撤单未获交易所确认就摘登记＝账面以为撤了、实单仍在"
        com._save_active_orders.assert_not_called()

    @pytest.mark.asyncio
    async def test_normal_order_cancel_unconfirmed_keeps_registration(self, tmp_path):
        client = _ProdSemanticsClient([])
        client.cancel_returns = None
        com = _make_com(client, tmp_path)
        com._active_orders = {"O1": {"symbol": "BTC-USDT-SWAP", "side": "long", "is_algo": False}}

        with _not_protected():
            cleaned = await com.cleanup_orphaned_orders()

        assert cleaned == 0
        assert client.cancel_calls == [("BTC-USDT-SWAP", "O1")]
        assert "O1" in com._active_orders

    @pytest.mark.asyncio
    async def test_cancel_confirmed_removes_registration(self, tmp_path):
        """反向控制：撤单获确认（含 51400 幂等成功）照旧摘登记并落盘。"""
        client = _ProdSemanticsClient([])
        client.cancel_returns = {"algoId": "SL1", "sCode": "0"}
        com = _make_com(client, tmp_path)
        com._active_orders = {
            "SL1": {"symbol": "XRP-USDT-SWAP", "side": "long", "is_algo": True},
            "SL2": {"symbol": "XRP-USDT-SWAP", "side": "long", "is_algo": True},
        }

        with _not_protected():
            cleaned = await com.cleanup_orphaned_orders()

        assert cleaned == 2
        assert com._active_orders == {}
        com._save_active_orders.assert_called()

    @pytest.mark.asyncio
    async def test_idempotent_cancel_result_removes_registration(self, tmp_path):
        client = _ProdSemanticsClient([])
        client.cancel_returns = {"success": True, "idempotent": True}
        com = _make_com(client, tmp_path)
        com._active_orders = {"SL1": {"symbol": "XRP-USDT-SWAP", "side": "long", "is_algo": True}}

        with _not_protected():
            assert await com.cleanup_orphaned_orders() == 1
        assert "SL1" not in com._active_orders


class TestNetPositionFailClosed:
    @pytest.mark.asyncio
    async def test_query_failure_returns_none_not_zero(self, tmp_path):
        """#219 fail-closed：查询失败必须 None（不是 0.0＝无持仓）。"""
        com = _make_com(_ProdSemanticsClient(None), tmp_path)

        assert await com._get_net_position_for_symbol("XRP-USDT-SWAP", "long") is None

    def test_find_exchange_position_qty_failure_returns_none(self, tmp_path):
        """P1-5：None=查询失败不得据此刻仓/清幻影；0.0=确认无仓。"""
        com = _make_com(_ProdSemanticsClient(None), tmp_path)

        assert com._find_exchange_position_qty("XRP-USDT-SWAP", "long") is None

    def test_find_exchange_position_qty_confirmed_empty_is_zero(self, tmp_path):
        com = _make_com(_ProdSemanticsClient([]), tmp_path)

        assert com._find_exchange_position_qty("XRP-USDT-SWAP", "long") == 0.0


class TestHeartbeatFailClosed:
    @pytest.mark.asyncio
    async def test_query_failure_returns_before_sync(self, tmp_path):
        com = _make_com(_ProdSemanticsClient(None), tmp_path)
        com._heartbeat_enabled = True
        com._sync_with_exchange = AsyncMock(return_value=True)

        restored = await com.heartbeat_check()

        assert restored == 0
        com._sync_with_exchange.assert_not_awaited()


class Test51261FailClosed:
    @pytest.mark.asyncio
    async def test_positions_failure_skips_orphan_priority(self, tmp_path):
        """持仓查询失败时第二优先级（无持仓单清理）必须整体跳过。"""
        client = _ProdSemanticsClient(None)
        client.exchange_orders = [{"algoId": "OWN1", "instId": "ETH-USDT-SWAP", "state": "live",
                                   "algoClOrdId": "stoplossETHUSDTSWAPshort1"}]
        com = _make_com(client, tmp_path)
        com._active_orders = {"OWN1": {"symbol": "ETH-USDT-SWAP", "side": "short", "is_algo": True}}

        removed = await com._handle_51261_overflow()

        assert removed == 0
        assert client.cancel_calls == []
        assert "OWN1" in com._active_orders

    @pytest.mark.asyncio
    async def test_cancel_unconfirmed_keeps_registration(self, tmp_path):
        client = _ProdSemanticsClient([])
        client.cancel_returns = None
        client.exchange_orders = [{"algoId": "OWN1", "instId": "ETH-USDT-SWAP", "state": "live",
                                   "algoClOrdId": "stoplossETHUSDTSWAPshort1"}]
        com = _make_com(client, tmp_path)
        com._active_orders = {"OWN1": {"symbol": "ETH-USDT-SWAP", "side": "short", "is_algo": True}}

        removed = await com._handle_51261_overflow()

        assert removed == 0
        assert client.cancel_calls == [("ETH-USDT-SWAP", "OWN1")]
        assert "OWN1" in com._active_orders

    @pytest.mark.asyncio
    async def test_confirmed_cancel_still_cleans(self, tmp_path):
        client = _ProdSemanticsClient([])
        client.cancel_returns = {"algoId": "OWN1", "sCode": "0"}
        client.exchange_orders = [{"algoId": "OWN1", "instId": "ETH-USDT-SWAP", "state": "live",
                                   "algoClOrdId": "stoplossETHUSDTSWAPshort1"}]
        com = _make_com(client, tmp_path)
        com._active_orders = {"OWN1": {"symbol": "ETH-USDT-SWAP", "side": "short", "is_algo": True}}

        assert await com._handle_51261_overflow() == 1
        assert "OWN1" not in com._active_orders


class TestCancelAllFailClosed:
    def test_unconfirmed_cancel_keeps_registration(self, tmp_path):
        client = _ProdSemanticsClient([])
        client.cancel_returns = None
        com = _make_com(client, tmp_path)
        com._active_orders = {"A1": {"symbol": "XRP-USDT-SWAP", "side": "long",
                                     "is_algo": True, "type": "stop_loss"}}

        com.cancel_all_conditional_orders(symbol="XRP-USDT-SWAP")

        assert "A1" in com._active_orders

    def test_confirmed_cancel_removes_registration(self, tmp_path):
        client = _ProdSemanticsClient([])
        client.cancel_returns = {"sCode": "0"}
        com = _make_com(client, tmp_path)
        com._active_orders = {"A1": {"symbol": "XRP-USDT-SWAP", "side": "long",
                                     "is_algo": True, "type": "stop_loss"}}

        com.cancel_all_conditional_orders(symbol="XRP-USDT-SWAP")

        assert "A1" not in com._active_orders
        com._save_active_orders.assert_called()


class TestProtectionView:
    def test_get_protection_view_passes_fetched_data(self, tmp_path):
        """回归：`elf._okx_client` NameError 使保护视图恒为空。"""
        client = _ProdSemanticsClient([])
        client.checked_result = [{"instId": "XRP-USDT-SWAP", "posSide": "long", "pos": "0.07"}]
        client.algo_orders = [{"algoId": "A1", "instId": "XRP-USDT-SWAP", "sz": "0.07"}]
        com = _make_com(client, tmp_path)
        com._tp_sl_monitor = Mock()
        com._tp_sl_monitor.build_protection_view.return_value = {"positions": 1}

        view = com.get_protection_view()

        assert view == {"positions": 1}
        args = com._tp_sl_monitor.build_protection_view.call_args.args
        assert args[0] == client.checked_result
        assert args[1] == client.algo_orders


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
