"""第44轮 #205：条件单的「交易所侧同步认领」必须有归属判据。

登记时查到的事实（`core/conditional_order_manager.py`）：

- `_sync_with_exchange` 把 `orders-algo-pending` 枚举出来的**每一张**条件单塞进
  `self._active_orders`，唯一门禁是 `is_protected_symbol(symbol)`；
- 同一个文件里的 51261 清理（`_handle_51261_overflow`）早就用 `own_algos(...)` 裁过，
  所以「认领」这一步属**漏接**，不是缺能力；
- 认领之后发生两件事：`cleanup_orphaned_orders` 只遍历 `_active_orders` ⇒ 用户手动条件单
  会在「持仓已平/已翻向」时被撤；algo 从 pending 消失时 `_record_algo_fill_if_triggered`
  还会把它的成交记进本系统账本。

HEAD 21f00ae 实测（`git worktree` 里跑，13 failed / 29 passed，本文件 8 条红）：
`test_manual_algo_order_is_not_adopted_into_registry`、`test_client_id_is_recorded_for_attribution`、
`test_manual_algo_order_survives_sync_then_orphan_cleanup`、`test_orphan_cancel_failure_is_logged_with_type`、
`test_failed_cancel_keeps_the_order_registered`、`test_sync_intake_uses_the_ownership_helper`、
`test_orphan_cancel_has_no_bare_pass`、`test_foreign_skip_is_reported_on_change_not_every_cycle`；
红全是断言集合/计数/日志内容不符（不是属性不存在，#191 教训）。
`test_okxqt_prefixed_algo_order_is_own`、`test_registry_hit_still_adopts...`、
`test_own_order_missing...`、`test_exempt_symbol...`、`test_own_orphan_is_still_cancelled` 是
**刻意反向控制**，HEAD 上本就绿——它们证明修法没有把引擎自己的条件单也挡在门外
（少处置不是目的，正确处置才是）。
"""
import inspect
from unittest.mock import AsyncMock, Mock, patch

import pytest

from core.conditional_order_manager import ConditionalOrderManager

_CFG = {"conditional_order": {"sync_interval_sec": 15, "heartbeat_interval_sec": 15,
                              "rate_limit_window_sec": 60, "rate_limit_max_per_window": 10}}


def _com():
    with patch("core.conditional_order_manager.ConditionalOrderManager._load_active_orders"):
        com = ConditionalOrderManager(dict(_CFG), Mock(), Mock())
    com._save_active_orders = Mock()
    com._okx_client.contracts_to_coins = Mock(side_effect=lambda symbol, qty: qty / 100.0)
    return com


def _algo(algo_id, symbol, client_id="", pos_side="long", **extra):
    order = {"algoId": algo_id, "instId": symbol, "posSide": pos_side, "state": "live",
             "algoClOrdId": client_id, "sz": "10"}
    order.update(extra)
    return order


async def _sync(com, exchange, protected=()):
    """跑一次同步，并把豁免表判据固定成受控集合（不依赖盘上 manual_override 文件）。

    注意 `with patch(...)` 必须罩住 `await`：只返回协程的话，桩在真正执行前就撤销了。
    """
    com._okx_client.get_algo_orders_async = AsyncMock(return_value=exchange)
    with patch("core.conditional_order_manager.is_protected_symbol",
               side_effect=lambda symbol, reason="": symbol in set(protected)):
        return await com._sync_with_exchange()


class TestIntakeOwnership:
    @pytest.mark.asyncio
    async def test_manual_algo_order_is_not_adopted_into_registry(self):
        com = _com()
        com._record_algo_fill_if_triggered = AsyncMock()
        exchange = [
            _algo("OWN1", "ETH-USDT-SWAP", "takeprofitETHUSDTSWAPshort173599", "short"),
            _algo("MANUAL1", "DOGE-USDT-SWAP", "", "long"),
        ]
        assert await _sync(com, exchange) is True

        assert set(com._active_orders) == {"OWN1"}
        # 未被认领 ⇒ 它的成交回执也不该被记进本系统账本
        assert all(call.args[0] != "MANUAL1"
                   for call in com._record_algo_fill_if_triggered.call_args_list)

    @pytest.mark.asyncio
    async def test_client_id_is_recorded_for_attribution(self):
        com = _com()
        await _sync(com, [_algo("OWN1", "ETH-USDT-SWAP",
                                "stoplossETHUSDTSWAPshort18283525", "short")])

        assert com._active_orders["OWN1"]["algo_cl_ord_id"] == "stoplossETHUSDTSWAPshort18283525"

    @pytest.mark.asyncio
    async def test_okxqt_prefixed_algo_order_is_own(self):
        com = _com()
        await _sync(com, [_algo("OWN2", "BTC-USDT-SWAP", "okxqtAlgoTakeProfit1")])

        assert "OWN2" in com._active_orders

    @pytest.mark.asyncio
    async def test_registry_hit_still_adopts_blank_client_id(self):
        """反向控制：空前缀但 algoId 在本地登记里的（grid 形态，#87 口径）必须继续被认。"""
        com = _com()
        com._active_orders = {"REG1": {"symbol": "BTC-USDT-SWAP", "side": "long",
                                       "is_algo": True}}
        await _sync(com, [_algo("REG1", "BTC-USDT-SWAP", "", "long")])

        assert "REG1" in com._active_orders

    @pytest.mark.asyncio
    async def test_exempt_symbol_still_skipped(self):
        """反向控制：豁免表判据没被归属判据替换掉，两条都在。"""
        com = _com()
        await _sync(com, [_algo("OWN1", "ETH-USDT-SWAP",
                                "takeprofitETHUSDTSWAPshort173599", "short")],
                    protected=("ETH-USDT-SWAP",))

        assert com._active_orders == {}


class TestStaleRemovalStillWorks:
    @pytest.mark.asyncio
    async def test_own_order_missing_from_exchange_is_still_dropped(self):
        """反向控制：自有单从 pending 消失仍要走「查 history 落成交 + 移除」（HEAD 亦绿）。"""
        com = _com()
        com._active_orders = {"GONE": {"symbol": "ETH-USDT-SWAP", "side": "short",
                                       "is_algo": True,
                                       "algo_cl_ord_id": "stoplossETHUSDTSWAPshort1"}}
        com._record_algo_fill_if_triggered = AsyncMock()
        await _sync(com, [_algo("MANUAL1", "DOGE-USDT-SWAP", "", "long")])

        assert "GONE" not in com._active_orders
        assert com._record_algo_fill_if_triggered.await_count == 1
        assert com._record_algo_fill_if_triggered.call_args.args[0] == "GONE"


class TestOrphanCleanupCannotReachManualOrders:
    @pytest.mark.asyncio
    async def test_manual_algo_order_survives_sync_then_orphan_cleanup(self):
        """端到端危害链：认领 → 孤儿清理撤单。修法后这条链在手动单上必须断开。"""
        com = _com()
        await _sync(com, [_algo("MANUAL1", "DOGE-USDT-SWAP", "", "long")])

        com._okx_client.get_positions_checked = Mock(return_value=[])  # 该标的确无持仓
        com._okx_client.cancel_algo_order = Mock(return_value={"success": True})
        cleaned = await com.cleanup_orphaned_orders()

        assert cleaned == 0
        com._okx_client.cancel_algo_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_own_orphan_is_still_cancelled(self):
        """反向控制：不是「一律不动手」。自有条件单在持仓消失时照撤，撤成就摘登记。"""
        com = _com()
        await _sync(com, [_algo("OWN1", "ETH-USDT-SWAP",
                                "stoplossETHUSDTSWAPshort18283525", "short")])
        com._okx_client.get_positions_checked = Mock(return_value=[])
        com._okx_client.cancel_algo_order = Mock(return_value={"success": True})

        assert await com.cleanup_orphaned_orders() == 1
        com._okx_client.cancel_algo_order.assert_called_once_with("ETH-USDT-SWAP", "OWN1")
        assert "OWN1" not in com._active_orders

    @pytest.mark.asyncio
    async def test_orphan_cancel_failure_is_logged_with_type(self):
        """`except Exception: pass` 把「没撤成」打成「不存在」——撤单失败必须可归因。"""
        com = _com()
        com._active_orders = {"OWN1": {"symbol": "ETH-USDT-SWAP", "side": "short",
                                       "is_algo": True,
                                       "algo_cl_ord_id": "stoplossETHUSDTSWAPshort18283525"}}
        com._okx_client.get_positions_checked = Mock(return_value=[])
        com._okx_client.cancel_algo_order = Mock(side_effect=RuntimeError("51199"))
        com._okx_client.cancel_order = Mock()

        with patch("core.conditional_order_manager.logger") as log:
            await com.cleanup_orphaned_orders()

        text = " | ".join(str(call) for call in log.method_calls)
        assert "RuntimeError" in text
        assert "clOrdId=stoplossETHUSDTSWAPshort18283525" in text
        assert "failed_kept_for_retry=1" in text

    @pytest.mark.asyncio
    async def test_failed_cancel_keeps_the_order_registered(self):
        """撤单失败的单留在登记里：下一轮才会走 history 判「其实已触发成交」。"""
        com = _com()
        com._active_orders = {"OWN1": {"symbol": "ETH-USDT-SWAP", "side": "short",
                                       "is_algo": True,
                                       "algo_cl_ord_id": "takeprofitETHUSDTSWAPlong188353e"}}
        com._okx_client.get_positions_checked = Mock(return_value=[])
        com._okx_client.cancel_algo_order = Mock(side_effect=TimeoutError("10s"))

        with patch("core.conditional_order_manager.logger"):
            assert await com.cleanup_orphaned_orders() == 0

        assert "OWN1" in com._active_orders


class TestStructuralGate:
    def test_sync_intake_uses_the_ownership_helper(self):
        """认领口必须过 `kernel.algo_order_scope`；将来重构成直接遍历交易所列表就会在这里红。"""
        src = inspect.getsource(ConditionalOrderManager._sync_with_exchange)

        assert "ForeignAlgoScope(" in src

    def test_orphan_cancel_has_no_bare_pass(self):
        src = inspect.getsource(ConditionalOrderManager.cleanup_orphaned_orders)

        assert "pass  # 交易所可能已经取消了" not in src

    @pytest.mark.asyncio
    async def test_foreign_skip_is_reported_on_change_not_every_cycle(self):
        """同步口 15s 一次：同一批外部单只报一条，集合跃迁才再报（#183 噪声闩锁先例）。"""
        com = _com()
        manual = [_algo("MANUAL1", "DOGE-USDT-SWAP", "")]

        with patch("core.conditional_order_manager.logger") as log:
            for _ in range(2):
                await _sync(com, manual)
            after_two = sum("不认领" in str(c) for c in log.info.call_args_list)
            await _sync(com, manual + [_algo("MANUAL2", "XRP-USDT-SWAP", "")])
            after_three = sum("不认领" in str(c) for c in log.info.call_args_list)

        assert (after_two, after_three) == (1, 2)
        assert com._foreign_algo_ids == ["MANUAL1", "MANUAL2"]
