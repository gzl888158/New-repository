"""OKX 永续/交割合约只读同步客户端单测（不触网）。"""

import pytest

from core.okx_contract_client import OkxContractClient

SWAP_INST = "/api/v5/public/instruments?instType=SWAP"
FUT_INST = "/api/v5/public/instruments?instType=FUTURES"
SWAP_TICK = "/api/v5/market/tickers?instType=SWAP"
FUT_TICK = "/api/v5/market/tickers?instType=FUTURES"
SWAP_POS = "/api/v5/account/positions?instType=SWAP"
FUT_POS = "/api/v5/account/positions?instType=FUTURES"

_SWAP = [
    {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "instCategory": "1",
     "instFamily": "BTC-USDT", "ctValCcy": "BTC", "settleCcy": "USDT",
     "ctVal": "0.01", "ctMult": "1", "ctType": "linear", "state": "live",
     "minSz": "0.01", "lever": "100"},
    {"instId": "AAPL-USDT-SWAP", "instType": "SWAP", "instCategory": "3",
     "instFamily": "AAPL-USDT", "ctValCcy": "AAPL", "settleCcy": "USDT",
     "ctVal": "1", "ctMult": "1", "ctType": "linear", "state": "live",
     "minSz": "0.01", "lever": "20"},
]
_FUTURES = [
    {"instId": "BTC-USDT-260626", "instType": "FUTURES", "instCategory": "1",
     "instFamily": "BTC-USDT", "ctValCcy": "BTC", "settleCcy": "USDT",
     "ctVal": "0.01", "ctMult": "1", "ctType": "linear", "state": "live",
     "minSz": "0.01", "lever": "20", "expTime": "1782432000000"},
    {"instId": "XAU-USDT-260626", "instType": "FUTURES", "instCategory": "4",
     "instFamily": "XAU-USDT", "ctValCcy": "XAU", "settleCcy": "USDT",
     "ctVal": "0.001", "ctMult": "1", "ctType": "linear", "state": "live",
     "minSz": "1", "lever": "20", "expTime": "1782432000000"},
]


class _FakeOkx:
    def __init__(self, responses):
        self._responses = responses
        self.calls = []

    def _make_request(self, method, path):
        self.calls.append((method, path))
        value = self._responses.get(path, {"code": "0", "data": []})
        if isinstance(value, Exception):
            raise value
        return value


def _cfg(tmp_path, ttl=300):
    return {"okx_contract": {"enabled": True, "cache_ttl_sec": ttl,
                             "quote_ttl_sec": ttl,
                             "cache_dir": str(tmp_path / "contracts")}}


def test_sync_swap_and_futures_catalog(tmp_path):
    fake = _FakeOkx({SWAP_INST: {"code": "0", "data": _SWAP},
                     FUT_INST: {"code": "0", "data": _FUTURES}})
    client = OkxContractClient(_cfg(tmp_path), okx_client=fake)

    first = client.sync_instruments(refresh=True)
    assert first["ok"] and first["source"] == "live"
    assert first["count"] == 4
    assert first["type_counts"] == {"永续合约": 2, "交割合约": 2}
    assert first["category_counts"] == {"加密资产": 2, "股票/ETF/指数": 1, "大宗商品": 1}
    assert first["instruments"][0]["contract_label"] == "交割合约"  # FUTURES 字典序在前

    second = client.sync_instruments(refresh=False)
    assert second["source"] == "cache"
    assert len(fake.calls) == 2


def test_contract_quotes_and_change(tmp_path):
    fake = _FakeOkx({
        SWAP_INST: {"code": "0", "data": _SWAP}, FUT_INST: {"code": "0", "data": _FUTURES},
        SWAP_TICK: {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "last": "110", "open24h": "100", "volCcy24h": "500"},
            {"instId": "AAPL-USDT-SWAP", "last": "90", "open24h": "100", "volCcy24h": "300"},
        ]},
        FUT_TICK: {"code": "0", "data": [
            {"instId": "BTC-USDT-260626", "last": "100", "open24h": "100", "volCcy24h": "100"},
        ]},
    })
    client = OkxContractClient(_cfg(tmp_path), okx_client=fake)

    result = client.get_quotes()
    assert result["ok"] and result["count"] == 3
    assert result["up"] == 1 and result["down"] == 1 and result["flat"] == 1
    quotes = {q["inst_id"]: q for q in result["quotes"]}
    assert quotes["BTC-USDT-SWAP"]["chg24h_pct"] == 10.0
    assert quotes["AAPL-USDT-SWAP"]["chg24h_pct"] == -10.0
    assert quotes["BTC-USDT-260626"]["contract_label"] == "交割合约"


def test_contract_positions_summary(tmp_path):
    fake = _FakeOkx({
        SWAP_INST: {"code": "0", "data": _SWAP}, FUT_INST: {"code": "0", "data": _FUTURES},
        SWAP_POS: {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "posSide": "long", "pos": "1",
             "avgPx": "100", "markPx": "110", "upl": "20", "margin": "40",
             "notionalUsd": "200", "lever": "5"},
            {"instId": "AAPL-USDT-SWAP", "instType": "SWAP", "posSide": "long", "pos": "0"},
        ]},
        FUT_POS: {"code": "0", "data": [
            {"instId": "XAU-USDT-260626", "instType": "FUTURES", "posSide": "short", "pos": "-2",
             "avgPx": "50", "markPx": "52", "upl": "-5", "imr": "20",
             "notionalUsd": "100", "lever": "5"},
        ]},
    })
    client = OkxContractClient(_cfg(tmp_path), okx_client=fake)

    result = client.get_positions()
    assert result["ok"] and result["count"] == 2
    assert result["long_count"] == 1 and result["short_count"] == 1
    assert result["total_margin_usdt"] == 60.0
    assert result["total_upl"] == 15.0
    assert result["gross_notional_usdt"] == 300.0
    assert result["upl_to_margin_pct"] == 25.0
    assert result["positions"][0]["category_label"] == "加密资产"


def test_stale_cache_on_network_failure(tmp_path):
    fake = _FakeOkx({SWAP_INST: {"code": "0", "data": _SWAP},
                     FUT_INST: {"code": "0", "data": _FUTURES}})
    client = OkxContractClient(_cfg(tmp_path, ttl=0), okx_client=fake)
    assert client.sync_instruments(refresh=True)["source"] == "live"

    fake._responses[SWAP_INST] = RuntimeError("network down")
    stale = client.sync_instruments(refresh=True)
    assert stale["ok"] is True and stale["source"] == "stale_cache"
    assert "network down" in stale["warning"]
    assert stale["count"] == 4


def test_failure_without_cache_returns_ok_false(tmp_path):
    client = OkxContractClient(
        _cfg(tmp_path), okx_client=_FakeOkx({SWAP_INST: RuntimeError("boom")}))
    result = client.sync_instruments(refresh=True)
    assert result["ok"] is False and "boom" in result["error"]


def test_write_path_is_rejected(tmp_path):
    client = OkxContractClient(_cfg(tmp_path), okx_client=_FakeOkx({}))
    with pytest.raises(ValueError, match="read_only_violation"):
        client._request("/api/v5/trade/order")


def test_disabled(tmp_path):
    disabled = OkxContractClient({"okx_contract": {"enabled": False}}, okx_client=_FakeOkx({}))
    assert disabled.get_summary() == {"ok": False, "error": "disabled"}
    assert disabled.get_positions() == {"ok": False, "error": "disabled"}
