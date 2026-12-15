"""#76/#91 条件单归属边界 + #90 悬单清理参数序修正。

红→绿证据（改前 HEAD 实测）：
  - `test_51261_overflow_skips_manual_algo_order` 红：HEAD 的 `_handle_51261_overflow`
    对交易所枚举出来的算法单无条件逐个撤，用户手动条件单在场时一并被撤；
  - `test_reconcile_event_order_state_calls_cancel_order_with_symbol_first` 红：HEAD 打成
    `cancel_order(order_id, symbol)`，而签名是 `cancel_order(symbol, order_id)`，
    等于每次撤单都发给交易所一个非法 instId，清理链从未真正生效过。
"""
import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from kernel.algo_order_scope import (
    ALGO_OWN_PREFIXES,
    ForeignAlgoScope,
    algo_client_id,
    is_own_algo_id,
    own_algos,
)
from core.conditional_order_manager import ConditionalOrderManager


def _com():
    cfg = {"conditional_order": {"sync_interval_sec": 15, "heartbeat_interval_sec": 15,
                                 "rate_limit_window_sec": 60, "rate_limit_max_per_window": 10}}
    with patch("core.conditional_order_manager.ConditionalOrderManager._load_active_orders"):
        return ConditionalOrderManager(cfg, Mock(), Mock())


class TestAlgoOwnershipCriterion:
    """生成前缀 ∪ okxqt 前缀 ∪ 登记命中。"""

    def test_engine_generated_algo_ids_are_own(self):
        # 2026-11-16 15:45 实盘在管的 4 张引擎条件单形态（clOrdId 全空）
        for cid in ("takeprofitETHUSDTSWAPshort173599",
                    "stoplossETHUSDTSWAPshort18283525",
                    "movestopBTCUSDTSWAPlong16800000"):
            assert is_own_algo_id(cid), cid

    def test_manual_and_okx_generated_algo_ids_are_foreign(self):
        for cid in ("", "myManualTP", "O1234567890", "plan12345abcdef", "sl_BTC_95000"):
            assert not is_own_algo_id(cid), cid

    def test_prefix_from_config_wins_over_default(self):
        assert is_own_algo_id("zzzTakeprofitBTC", prefix="zzz")
        assert not is_own_algo_id("okxqtTakeprofitBTC", prefix="zzz")

    def test_client_id_prefers_algo_field_then_cl_ord(self):
        assert algo_client_id({"algoClOrdId": "A", "clOrdId": "B"}) == "A"
        assert algo_client_id({"clOrdId": "B"}) == "B"


class TestForeignAlgoScope:
    def test_keeps_own_and_skips_foreign(self):
        scope = ForeignAlgoScope(None)
        out = scope.own_only([
            {"algoId": "1", "algoClOrdId": "stoplossETHUSDTSWAPshort1828"},
            {"algoId": "2", "algoClOrdId": ""},
        ])
        assert [o["algoId"] for o in out] == ["1"]
        assert scope.skipped == 1

    def test_registry_hit_rescues_blank_client_id(self):
        scope = ForeignAlgoScope(None, lambda: {"777", "888"})
        out = scope.own_only([{"algoId": "777", "algoClOrdId": ""},
                              {"algoId": "999", "algoClOrdId": ""}])
        assert [o["algoId"] for o in out] == ["777"]

    def test_provider_failure_degrades_to_prefix_only(self):
        def boom():
            raise RuntimeError("registry unavailable")
        out = ForeignAlgoScope(None, boom).own_only(
            [{"algoId": "1", "algoClOrdId": "takeprofitBTCUSDTSWAPlong1"}])
        assert len(out) == 1

    def test_empty_input_is_safe(self):
        assert ForeignAlgoScope(None).own_only(None) == []
        assert own_algos([]) == []


@pytest.mark.asyncio
async def test_51261_overflow_skips_manual_algo_order():
    """交易所枚举出来的用户手动条件单不得被 51261 清理撤掉。"""
    com = _com()
    exchange = [
        {"algoId": "OWN1", "instId": "ETH-USDT-SWAP", "state": "live",
         "algoClOrdId": "stoplossETHUSDTSWAPshort18283525"},
        {"algoId": "MANUAL1", "instId": "SOL-USDT-SWAP", "state": "live", "algoClOrdId": ""},
    ]
    com._okx_client.get_algo_orders_async = AsyncMock(return_value=exchange)
    com._okx_client.get_positions_checked = Mock(return_value=[])  # 无持仓 -> 第二优先级会撤全部
    com._okx_client.cancel_algo_order = Mock(return_value={"algoId": "OWN1"})
    com._save_active_orders = Mock()

    await com._handle_51261_overflow()

    cancelled = {c.args[1] for c in com._okx_client.cancel_algo_order.call_args_list}
    assert "MANUAL1" not in cancelled
    assert cancelled == {"OWN1"}


@pytest.mark.asyncio
async def test_51261_overflow_still_cleans_own_algo_order():
    """保护性清理未退化：自己的无持仓残留条件单仍然要撤掉腾配额。"""
    com = _com()
    exchange = [{"algoId": "OWN1", "instId": "ETH-USDT-SWAP", "state": "live",
                 "algoClOrdId": "takeprofitETHUSDTSWAPshort173599"}]
    com._okx_client.get_algo_orders_async = AsyncMock(return_value=exchange)
    com._okx_client.get_positions_checked = Mock(return_value=[])
    com._okx_client.cancel_algo_order = Mock(return_value={"algoId": "OWN1"})
    com._save_active_orders = Mock()

    removed = await com._handle_51261_overflow()

    assert removed == 1
    com._okx_client.cancel_algo_order.assert_called_once_with("ETH-USDT-SWAP", "OWN1")


@pytest.mark.asyncio
async def test_51261_overflow_uses_registry_when_client_id_blank():
    """grid 那类空前缀单：algoId 在本地登记里即视为自有（同 #87 口径）。"""
    com = _com()
    com._active_orders = {"REG1": {"symbol": "BTC-USDT-SWAP", "is_algo": True}}
    exchange = [{"algoId": "REG1", "instId": "BTC-USDT-SWAP", "state": "live", "algoClOrdId": ""}]
    com._okx_client.get_algo_orders_async = AsyncMock(return_value=exchange)
    com._okx_client.get_positions_checked = Mock(return_value=[])
    com._okx_client.cancel_algo_order = Mock(return_value={"algoId": "REG1"})
    com._save_active_orders = Mock()

    assert await com._handle_51261_overflow() == 1
