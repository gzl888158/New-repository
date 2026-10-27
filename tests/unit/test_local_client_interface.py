"""LocalOKXClient 与 OKXClient 接口对齐回归测试（2-1 契约测试前置）。

覆盖 executor 契约测试所需、但 LocalOKXClient 此前缺失的方法：
instrument 元数据、币/张换算、lot 取整、异步包装、网络降级、别名方法。
"""
import pytest

from core.local_client import LocalOKXClient


@pytest.fixture
def client():
    return LocalOKXClient({"symbols": ["BTC-USDT-SWAP"], "seed": 7})


def test_get_instrument_info_known_and_unknown(client):
    info = client.get_instrument_info("BTC-USDT-SWAP")
    assert info is not None
    assert info["instId"] == "BTC-USDT-SWAP"
    assert float(info["ctVal"]) > 0
    assert float(info["lotSz"]) > 0

    assert client.get_instrument_info("NOPE-USDT-SWAP") is None


def test_coin_contracts_roundtrip(client):
    contracts = client.coin_to_contracts("BTC-USDT-SWAP", 1.0)
    assert contracts > 0
    # 币→张→币 往返应回到原币数
    back = client.contracts_to_coins("BTC-USDT-SWAP", contracts)
    assert back == pytest.approx(1.0)


def test_round_quantity_to_lot_floor(client):
    # ctVal=0.01 -> 1 coin = 100 contracts；lotSz=0.01 contracts
    q = client.round_quantity_to_lot("BTC-USDT-SWAP", 1.234)
    assert q == pytest.approx(1.23)


def test_round_quantity_to_lot_ceil(client):
    q = client.round_quantity_to_lot("BTC-USDT-SWAP", 1.231, round_up=True)
    assert q == pytest.approx(1.24)


@pytest.mark.asyncio
async def test_async_wrappers_return_sync_results(client):
    ticker = await client.get_ticker_async("BTC-USDT-SWAP")
    assert ticker is not None and "last" in ticker
    assert await client.get_positions_async() == []
    info = await client.get_account_info_async()
    assert info is not None and "totalEq" in info


def test_network_and_alias_methods(client):
    assert client.is_network_degraded() is False
    assert client.get_open_orders("SWAP") == []
    assert client.get_order_details("BTC-USDT-SWAP", "missing") is None


def test_place_order_accepts_executor_kwargs(client):
    """执行器以 clOrdId/pos_side/reduce_only 等 kwargs 调用 place_order，不能 TypeError。"""
    result = client.place_order(
        "BTC-USDT-SWAP", "buy", "market", 0.01, leverage=10,
        pos_side="long", reduce_only=False, clOrdId="okxqtgridBTC123",
    )
    assert result is not None and result.get("ordId")


def test_place_order_reduce_only_closes_position(client):
    client.place_order("BTC-USDT-SWAP", "buy", "market", 0.01, leverage=10)
    assert "BTC-USDT-SWAP" in client._positions

    result = client.place_order(
        "BTC-USDT-SWAP", "sell", "market", 0.01, leverage=10, reduce_only=True,
    )
    assert result is not None and result.get("ordId")


def test_place_order_reduce_only_without_position_returns_none(client):
    assert client.place_order(
        "BTC-USDT-SWAP", "sell", "market", 0.01, reduce_only=True,
    ) is None

