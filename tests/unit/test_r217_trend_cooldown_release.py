"""r217：只对交易所明确无单/终端未成交的过期pending释放1h冷却；未知/失败保持冷却。"""
from types import SimpleNamespace
import pytest
from strategies.trend._lifecycle import TrendLifecycleMixin


class _Probe(TrendLifecycleMixin):
    pass


def _probe(response=None, error=None, maker=True):
    p = _Probe()
    if maker:
        def _make_request(method, path, **kwargs):
            p.last_request = (method, path)
            if error:
                raise error
            return response
        p.okx_client = SimpleNamespace(_make_request=_make_request)
    else:
        p.okx_client = SimpleNamespace()
    return p


@pytest.mark.asyncio
async def test_r217_order_not_exist_releases():
    p = _probe({"code": "51603", "msg": "Order does not exist"})
    assert await p._release_cooldown_if_unsubmitted("SUI-USDT-SWAP", "cid1") is True
    assert "clOrdId=cid1" in p.last_request[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["canceled", "mmp_canceled", "rejected", "failed"])
async def test_r217_terminal_unfilled_releases(state):
    assert await _probe({"code": "0", "data": [{"state": state}]})._release_cooldown_if_unsubmitted("SUI-USDT-SWAP", "cid") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["live", "partially_filled", "filled"])
async def test_r217_existing_or_filled_order_keeps_cooldown(state):
    assert await _probe({"code": "0", "data": [{"state": state}]})._release_cooldown_if_unsubmitted("SUI-USDT-SWAP", "cid") is False


@pytest.mark.asyncio
async def test_r217_api_or_network_unknown_fails_closed():
    assert await _probe({"code": "50011", "msg": "rate limit"})._release_cooldown_if_unsubmitted("SUI-USDT-SWAP", "cid") is False
    assert await _probe(error=TimeoutError("timeout"))._release_cooldown_if_unsubmitted("SUI-USDT-SWAP", "cid") is False
    assert await _probe({"code": "0", "data": []})._release_cooldown_if_unsubmitted("SUI-USDT-SWAP", "cid") is False
    assert await _probe(maker=False)._release_cooldown_if_unsubmitted("SUI-USDT-SWAP", "cid") is False
    assert await _probe({"code": "51603"})._release_cooldown_if_unsubmitted("SUI-USDT-SWAP", "") is False
