"""动单出口的归属边界 — 单元测试（#76 反查重建的三条链）。

背景：实盘 2026-11-16 停栈期间，「一键撤单」/断连恢复/挂单时效管理器都以保护之名
撤掉了用户在同一账户手动挂的单。#84/#87 修了时效与断连两条链，本文件钉住反查查出的
另外三条：
  1. `OKXClient.cancel_all_orders`（dashboard 一键撤单 + 手动干预全平仓的前置撤单）；
  2. `ManualInterventionManager._cancel_all_orders_internal` 的结果解析（#92：曾按
     不存在的 code 字段判定，撤单结果恒报失败）；
  3. `MonitoringMixin._reconcile_event_order_state` 的悬单撤销（#90：实参曾颠倒、
     成败键不存在，整条清理链从未真正生效）。

条件单口径与普通单不同：引擎条件单的 algoClOrdId 形如
`takeprofitETHUSDTSWAPshort173599`（见 ConditionalOrderManager._gen_algo_cl_ord_id），
不带 okxqt，故自有判据 = 引擎生成前缀 ∪ okxqt ∪ 本地登记。
"""

from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from loguru import logger

from core.okx_client import OKXClient
from execution.manual_intervention import ManualInterventionManager
from orchestration.scheduler._monitoring import MonitoringMixin


@contextmanager
def _captured_logs():
    """临时挂一个 loguru sink 捕获消息，用于断言「是否真被记为已撤」。"""
    msgs: list = []
    sink_id = logger.add(lambda m: msgs.append(m.record["message"]), level="DEBUG")
    try:
        yield msgs
    finally:
        logger.remove(sink_id)

_CFG = {
    "okx": {
        "api_key": "k", "secret_key": "s", "passphrase": "p",
        "is_testnet": True, "rest_url": "https://www.okx.com",
        "websocket_url": "", "websocket_private_url": "",
    },
    "execution": {"idempotency_prefix": "okxqt"},
}

_OWN_ORDER = {"instId": "ETH-USDT-SWAP", "ordId": "111", "clOrdId": "okxqtgridETHUSDT1794grid"}
_MANUAL_ORDER = {"instId": "SOL-USDT-SWAP", "ordId": "222", "clOrdId": ""}
_OWN_ALGO = {"instId": "ETH-USDT-SWAP", "algoId": "A1",
             "algoClOrdId": "takeprofitETHUSDTSWAPshort173599"}
_MANUAL_ALGO_BLANK = {"instId": "BTC-USDT-SWAP", "algoId": "A2", "algoClOrdId": ""}
_MANUAL_ALGO_TAGGED = {"instId": "VVV-USDT-SWAP", "algoId": "A3", "algoClOrdId": "myManualTP"}


@pytest.fixture
def client():
    c = OKXClient(_CFG)
    c.get_orders = MagicMock(return_value=[_OWN_ORDER, _MANUAL_ORDER])
    c.get_algo_orders = MagicMock(side_effect=lambda ord_type="", **kw:
                                  [_OWN_ALGO, _MANUAL_ALGO_BLANK, _MANUAL_ALGO_TAGGED]
                                  if ord_type == "conditional" else [])
    c.cancel_order = MagicMock(return_value={"ordId": "ok"})
    c.cancel_algo_order = MagicMock(return_value={"algoId": "ok"})
    return c


class TestCancelAllOrdersScope:
    def test_default_only_cancels_own_orders_and_algos(self, client):
        """默认只撤本系统的普通挂单与条件单，用户手动单一笔不动。"""
        result = client.cancel_all_orders()

        assert {call.args for call in client.cancel_order.call_args_list} == {
            ("ETH-USDT-SWAP", "111")}
        assert {call.args for call in client.cancel_algo_order.call_args_list} == {
            ("ETH-USDT-SWAP", "A1")}
        assert result["cancelled_orders"] == 1
        assert result["cancelled_algos"] == 1
        assert result["skipped_foreign"] == 3
        assert result["errors"] == []

    def test_only_own_false_is_explicit_full_sweep(self, client):
        """显式 only_own=False 才全账户撤单（操作人自行确认无并存手动单）。"""
        result = client.cancel_all_orders(only_own=False)

        assert result["cancelled_orders"] == 2
        assert result["cancelled_algos"] == 3
        assert result["skipped_foreign"] == 0

    def test_prefix_follows_config(self, client):
        """前缀口径取自 execution.idempotency_prefix，不硬编码 okxqt。"""
        client._cl_ord_id_prefix = "mytag"
        client.get_orders = MagicMock(return_value=[
            {"instId": "BTC-USDT-SWAP", "ordId": "444", "clOrdId": "mytagX1"},
            _OWN_ORDER,
        ])
        client.get_algo_orders = MagicMock(return_value=[])

        result = client.cancel_all_orders()

        assert client.cancel_order.call_count == 1
        assert client.cancel_order.call_args.args == ("BTC-USDT-SWAP", "444")
        assert result["skipped_foreign"] == 1

    def test_manual_only_account_issues_no_cancel(self, client):
        """账户上只剩手动单时，一键撤单不得发出任何撤单请求。"""
        client.get_orders = MagicMock(return_value=[_MANUAL_ORDER])
        client.get_algo_orders = MagicMock(return_value=[])

        result = client.cancel_all_orders()

        client.cancel_order.assert_not_called()
        client.cancel_algo_order.assert_not_called()
        assert result["skipped_foreign"] == 1


class TestInterventionCancelResultParsing:
    """#92：撤单结果按真实返回体解析，不再恒报失败。"""

    @pytest.mark.asyncio
    async def test_success_shape(self, client):
        mgr = ManualInterventionManager({"execution": {}})
        mgr._okx_client = client

        result = await mgr._cancel_all_orders_internal()

        assert result["success"] is True
        assert result["cancelled"] == 2
        assert result["cancelled_orders"] == 1
        assert result["cancelled_algos"] == 1
        assert result["skipped_foreign"] == 3
        assert result["error"] == ""

    @pytest.mark.asyncio
    async def test_errors_surface_as_failure(self, client):
        client.cancel_order = MagicMock(return_value=None)
        client.cancel_algo_order = MagicMock(return_value=None)
        mgr = ManualInterventionManager({"execution": {}})
        mgr._okx_client = client

        result = await mgr._cancel_all_orders_internal()

        assert result["success"] is False
        assert result["cancelled"] == 0
        assert "撤单失败" in result["error"]


class TestCancelSymbolOrdersScope:
    """#95：按币种撤单同样只撤本系统的单（同 symbol 上的手动开仓单不动）。"""

    @pytest.mark.asyncio
    async def test_manual_order_on_same_symbol_survives(self, client):
        client.get_orders = MagicMock(return_value=[
            dict(_OWN_ORDER, instId="SOL-USDT-SWAP", ordId="111"),
            dict(_MANUAL_ORDER, ordId="222"),
        ])
        mgr = ManualInterventionManager(_CFG)
        mgr._okx_client = client

        result = await mgr._cancel_symbol_orders_internal("SOL-USDT-SWAP")

        assert [tuple(c.args) for c in client.cancel_order.call_args_list] == [
            ("SOL-USDT-SWAP", "111")]
        assert result["cancelled"] == 1


class _ReconcileSched(MonitoringMixin):
    """只带悬单清理所需依赖的最小宿主。"""

    def __init__(self, replayer, okx_client):
        self.event_replayer = replayer
        self.okx_client = okx_client


class TestOrphanCancelArgOrder:
    """#90：cancel_order(symbol, order_id) 实参顺序与 sCode 成败判定。"""

    def _sched(self, s_code="0"):
        replayer = MagicMock()
        replayer.reconcile.return_value = {
            "summary": {"orphan_placed_no_fill": 1},
            "orphan_placed_no_fill": [
                {"exchange_order_id": "777", "symbol": "ETH-USDT-SWAP", "placed_at": 1},
            ],
        }
        okx = MagicMock()
        okx.get_orders.return_value = [{"ordId": "777"}]
        okx.cancel_order.return_value = ({"sCode": s_code, "sMsg": ""}
                                         if s_code == "0" else {"sCode": "51400", "sMsg": "order already filled"})
        return _ReconcileSched(replayer, okx), okx

    def test_cancel_called_with_symbol_first(self):
        sched, okx = self._sched()

        sched._reconcile_event_order_state()

        okx.cancel_order.assert_called_once_with("ETH-USDT-SWAP", "777")

    def test_business_rejection_not_counted_as_cancelled(self):
        """sCode 非 0 属业务级拒绝，不得记为已撤（曾按不存在的 success 键判定）。"""
        sched, okx = self._sched(s_code="51400")

        with _captured_logs() as msgs:
            sched._reconcile_event_order_state()

        assert okx.cancel_order.call_count == 1
        assert not any("orphan order cancelled" in m for m in msgs)
        assert any("orphan order cancel failed" in m for m in msgs)

    def test_successful_cancel_reported(self):
        sched, okx = self._sched()

        with _captured_logs() as msgs:
            sched._reconcile_event_order_state()

        assert any("orphan order cancelled" in m for m in msgs)
