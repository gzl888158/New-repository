"""OKX TradFi 只读同步客户端单测（不触网，注入假 OKXClient）。"""

import pytest

from core.okx_tradfi_client import OkxTradfiClient

INSTRUMENTS = "/api/v5/public/instruments"
TICKERS = "/api/v5/market/tickers"
POSITIONS = "/api/v5/account/positions"

_SWAP_ROWS = [
    {"instId": "BTC-USDT-SWAP", "instCategory": "1", "instFamily": "BTC-USDT",
     "ctValCcy": "BTC", "settleCcy": "USDT", "state": "live", "ctVal": "0.01",
     "minSz": "0.01", "lotSz": "0.01", "tickSz": "0.1", "lever": "100"},
    {"instId": "AAPL-USDT-SWAP", "instCategory": "3", "instFamily": "AAPL-USDT",
     "ctValCcy": "AAPL", "settleCcy": "USDT", "state": "live", "ctVal": "1",
     "minSz": "0.01", "lotSz": "0.01", "tickSz": "0.01", "lever": "20"},
    {"instId": "XAU-USDT-SWAP", "instCategory": "4", "instFamily": "XAU-USDT",
     "ctValCcy": "XAU", "settleCcy": "USDT", "state": "preopen", "ctVal": "0.001",
     "minSz": "1", "lotSz": "1", "tickSz": "0.01", "lever": "20"},
]


class _FakeOkx:
    def __init__(self, responses):
        self._responses = responses
        self.calls = []

    def _make_request(self, method, path):
        self.calls.append((method, path))
        base = path.split("?", 1)[0]
        value = self._responses.get(base, {"code": "0", "data": []})
        if isinstance(value, Exception):
            raise value
        return value


def _cfg(tmp_path, ttl=300):
    return {"okx_tradfi": {"enabled": True, "cache_ttl_sec": ttl,
                           "quote_ttl_sec": ttl,
                           "cache_dir": str(tmp_path / "tradfi")}}


def test_sync_only_keeps_tradfi_categories(tmp_path):
    fake = _FakeOkx({INSTRUMENTS: {"code": "0", "data": _SWAP_ROWS}})
    client = OkxTradfiClient(_cfg(tmp_path), okx_client=fake)

    first = client.sync_instruments(refresh=True)
    assert first["ok"] and first["source"] == "live"
    assert first["count"] == 2  # 加密 BTC 被剔除
    assert first["counts"] == {"股票/ETF/指数": 1, "大宗商品": 1}
    ids = [i["inst_id"] for i in first["instruments"]]
    assert ids == ["AAPL-USDT-SWAP", "XAU-USDT-SWAP"]
    assert first["instruments"][1]["category_label"] == "大宗商品"

    second = client.sync_instruments(refresh=False)
    assert second["source"] == "cache"
    assert len(fake.calls) == 1  # 命中目录缓存


def test_quotes_merge_catalog_and_compute_change(tmp_path):
    fake = _FakeOkx({
        INSTRUMENTS: {"code": "0", "data": _SWAP_ROWS},
        TICKERS: {"code": "0", "data": [
            {"instId": "AAPL-USDT-SWAP", "last": "110", "open24h": "100",
             "high24h": "112", "low24h": "99", "volCcy24h": "500", "ts": "1"},
            {"instId": "XAU-USDT-SWAP", "last": "90", "open24h": "100",
             "high24h": "101", "low24h": "89", "volCcy24h": "300", "ts": "1"},
            {"instId": "BTC-USDT-SWAP", "last": "200", "open24h": "100",
             "high24h": "210", "low24h": "99", "volCcy24h": "9999", "ts": "1"},
        ]},
    })
    client = OkxTradfiClient(_cfg(tmp_path), okx_client=fake)

    result = client.get_quotes()
    assert result["ok"] and result["count"] == 2  # BTC 不属于 TradFi
    assert result["up"] == 1 and result["down"] == 1
    quotes = {q["inst_id"]: q for q in result["quotes"]}
    assert quotes["AAPL-USDT-SWAP"]["chg24h_pct"] == 10.0
    assert quotes["XAU-USDT-SWAP"]["chg24h_pct"] == -10.0
    assert result["avg_chg24h_pct"] == 0.0


def test_positions_filtered_and_summarized(tmp_path):
    fake = _FakeOkx({
        INSTRUMENTS: {"code": "0", "data": _SWAP_ROWS},
        POSITIONS: {"code": "0", "data": [
            {"instId": "AAPL-USDT-SWAP", "posSide": "long", "pos": "2",
             "avgPx": "100", "markPx": "110", "upl": "20", "uplRatio": "0.1",
             "margin": "40", "notionalUsd": "220", "lever": "20", "liqPx": "60",
             "mgnMode": "cross"},
            {"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "1",
             "upl": "999", "margin": "100", "notionalUsd": "1000"},
        ]},
    })
    client = OkxTradfiClient(_cfg(tmp_path), okx_client=fake)

    result = client.get_positions()
    assert result["ok"] and result["count"] == 1
    assert result["total_margin_usdt"] == 40.0
    assert result["total_upl"] == 20.0
    assert result["gross_notional_usdt"] == 220.0
    assert result["upl_to_margin_pct"] == 50.0
    assert result["positions"][0]["category_label"] == "股票/ETF/指数"


def test_stale_cache_on_network_failure(tmp_path):
    fake = _FakeOkx({INSTRUMENTS: {"code": "0", "data": _SWAP_ROWS}})
    client = OkxTradfiClient(_cfg(tmp_path, ttl=0), okx_client=fake)
    assert client.sync_instruments(refresh=True)["source"] == "live"

    fake._responses[INSTRUMENTS] = RuntimeError("network down")
    stale = client.sync_instruments(refresh=True)
    assert stale["ok"] is True and stale["source"] == "stale_cache"
    assert "network down" in stale["warning"]
    assert stale["count"] == 2


def test_failure_without_cache_returns_ok_false(tmp_path):
    client = OkxTradfiClient(
        _cfg(tmp_path), okx_client=_FakeOkx({INSTRUMENTS: RuntimeError("boom")}))
    result = client.sync_instruments(refresh=True)
    assert result["ok"] is False and "boom" in result["error"]


def test_write_path_is_rejected(tmp_path):
    client = OkxTradfiClient(_cfg(tmp_path), okx_client=_FakeOkx({}))
    with pytest.raises(ValueError, match="read_only_violation"):
        client._request("/api/v5/trade/order")


def test_disabled(tmp_path):
    disabled = OkxTradfiClient({"okx_tradfi": {"enabled": False}}, okx_client=_FakeOkx({}))
    assert disabled.get_summary() == {"ok": False, "error": "disabled"}
    assert disabled.sync_instruments() == {"ok": False, "error": "disabled"}
