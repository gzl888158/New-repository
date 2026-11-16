"""断连恢复撤单的作用域边界 — 单元测试。

背景：_cancel_all_orders_after_disconnect 用 get_orders() 拿到账户上**全部**普通挂单
后逐个 cancel，不区分下单来源。同一账户可并存用户手动/第三方挂单（实盘 2026-11-16
即有一笔 clOrdId 为空的 SOL-USDT-SWAP 手动限价单），代理抖动后的「恢复即全撤」
会静默撤掉用户的单——属于以保护之名破坏用户交易。

修复后：仅撤销 clOrdId 带本系统 idempotency_prefix 的挂单，其余计入跳过并留痕。
前缀口径已在实盘验证：本系统到达交易所的订单 14/14 均带 okxqt 前缀。
"""

from unittest.mock import MagicMock

import pytest

from core.okx_client import OKXClient

_CFG = {
    "okx": {
        "api_key": "k", "secret_key": "s", "passphrase": "p",
        "is_testnet": True, "rest_url": "https://www.okx.com",
        "websocket_url": "", "websocket_private_url": "",
    },
    "execution": {"idempotency_prefix": "okxqt"},
}

_OWN = {"instId": "ETH-USDT-SWAP", "ordId": "111", "clOrdId": "okxqtgridETHUSDT1794grid"}
_MANUAL_EMPTY = {"instId": "SOL-USDT-SWAP", "ordId": "222", "clOrdId": ""}
_MANUAL_OKX_TAGGED = {"instId": "VVV-USDT-SWAP", "ordId": "333", "clOrdId": "O4101190020868944896"}


@pytest.fixture
def client():
    c = OKXClient(_CFG)
    c.cancel_order = MagicMock(return_value={"success": True})
    return c


def _pending(client, orders):
    client.get_orders = MagicMock(return_value=orders)


def test_only_prefixed_orders_are_cancelled(client):
    """自己的单被撤，空 clOrdId 与 OKX 自动生成的 O{ordId} 手动单都不被撤。"""
    _pending(client, [_OWN, _MANUAL_EMPTY, _MANUAL_OKX_TAGGED])

    client._cancel_all_orders_after_disconnect()

    cancelled = {(call.args[0], call.args[1]) for call in client.cancel_order.call_args_list}
    assert cancelled == {("ETH-USDT-SWAP", "111")}


def test_manual_order_survives_when_it_is_the_only_pending(client):
    """账户上只剩用户手动单时，断连恢复不得发出任何撤单请求。"""
    _pending(client, [_MANUAL_EMPTY])

    client._cancel_all_orders_after_disconnect()

    client.cancel_order.assert_not_called()


def test_prefix_follows_config_not_hardcoded(client):
    """前缀取自 execution.idempotency_prefix，改配置即改判定口径。"""
    client._cl_ord_id_prefix = "mytag"
    _pending(client, [{"instId": "BTC-USDT-SWAP", "ordId": "444", "clOrdId": "mytagXXXX1"}])

    client._cancel_all_orders_after_disconnect()

    assert client.cancel_order.call_count == 1
