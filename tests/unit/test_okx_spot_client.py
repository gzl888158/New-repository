"""OKX 现货只读同步客户端单测（不触网，注入假 OKXClient）。"""

import pytest

from core.okx_spot_client import OkxSpotClient

INSTRUMENTS = "/api/v5/public/instruments"
TICKERS = "/api/v5/market/tickers"
BALANCE = "/api/v5/account/balance"

_SPOT_ROWS = [
    {"instId": "BTC-USDT", "instCategory": "1", "baseCcy": "BTC", "quoteCcy": "USDT",
     "state": "live", "minSz": "0.00001", "lotSz": "0.00000001", "tickSz": "0.1"},
    {"instId": "AAPL-USDT", "instCategory": "3", "baseCcy": "AAPL", "quoteCcy": "USDT",
     "state": "live", "minSz": "0.01", "lotSz": "0.01", "tickSz": "0.01"},
    {"instId": "XAU-USDT", "instCategory": "4", "baseCcy": "XAU", "quoteCcy": "USDT",
     "state": "preopen", "minSz": "0.001", "lotSz": "0.001", "tickSz": "0.01"},
    {"instId": "BTC-USDC", "instCategory": "1", "baseCcy": "BTC", "quoteCcy": "USDC",
     "state": "live", "minSz": "0.00001", "lotSz": "0.00000001", "tickSz": "0.1"},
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
    return {"okx_spot": {"enabled": True, "cache_ttl_sec": ttl,
                         "quote_ttl_sec": ttl, "dust_threshold_usd": 0.01,
                         "cache_dir": str(tmp_path / "spot")}}


def test_sync_spot_catalog_and_cache(tmp_path):
    fake = _FakeOkx({INSTRUMENTS: {"code": "0", "data": _SPOT_ROWS}})
    client = OkxSpotClient(_cfg(tmp_path), okx_client=fake)

    first = client.sync_instruments(refresh=True)
    assert first["ok"] and first["source"] == "live"
    assert first["count"] == 4
    assert first["counts"] == {"加密资产": 2, "股票/ETF/指数": 1, "大宗商品": 1}
    assert first["quote_counts"] == {"USDT": 3, "USDC": 1}
    assert first["instruments"][0]["category_label"] == "加密资产"  # category 升序

    second = client.sync_instruments(refresh=False)
    assert second["source"] == "cache"
    assert len(fake.calls) == 1


def test_spot_quotes_merge_catalog_and_change(tmp_path):
    fake = _FakeOkx({
        INSTRUMENTS: {"code": "0", "data": _SPOT_ROWS},
        TICKERS: {"code": "0", "data": [
            {"instId": "BTC-USDT", "last": "110", "open24h": "100", "volCcy24h": "500"},
            {"instId": "AAPL-USDT", "last": "90", "open24h": "100", "volCcy24h": "300"},
            {"instId": "UNKNOWN-USDT", "last": "999", "open24h": "1", "volCcy24h": "1"},
        ]},
    })
    client = OkxSpotClient(_cfg(tmp_path), okx_client=fake)

    result = client.get_quotes()
    assert result["ok"] and result["count"] == 2
    assert result["up"] == 1 and result["down"] == 1
    quotes = {q["inst_id"]: q for q in result["quotes"]}
    assert quotes["BTC-USDT"]["chg24h_pct"] == 10.0
    assert quotes["AAPL-USDT"]["chg24h_pct"] == -10.0
    assert quotes["BTC-USDT"]["base"] == "BTC"
    assert result["avg_chg24h_pct"] == 0.0


def test_balances_keep_unified_account_usage_fields(tmp_path):
    fake = _FakeOkx({BALANCE: {"code": "0", "data": [{
        "totalEq": "599.801", "uTime": "123",
        "details": [
            {"ccy": "USDT", "eq": "100", "cashBal": "5", "availEq": "5", "availBal": "5",
             "frozenBal": "95", "ordFrozen": "2", "eqUsd": "99.8", "spotUpl": "0",
             "smtSyncEq": "90", "stgyEq": "5"},
            {"ccy": "BTC", "eq": "0.01", "cashBal": "0.01", "availEq": "0.01",
             "eqUsd": "500", "spotUpl": "2", "spotUplRatio": "0.004"},
            {"ccy": "DUST", "eq": "1", "availEq": "1", "eqUsd": "0.001"},
            {"ccy": "ZERO", "eq": "0", "eqUsd": "0"},
        ],
    }]}})
    client = OkxSpotClient(_cfg(tmp_path), okx_client=fake)

    result = client.get_balances()
    assert result["ok"] and result["count"] == 3  # ZERO 剔除
    assert result["asset_count"] == 2 and result["dust_count"] == 1
    assert result["total_eq_usdt"] == 599.801
    assert result["total_eq_usd"] == pytest.approx(599.801)
    assert result["total_spot_upl"] == 2.0
    assert result["usdt"]["avail_eq"] == 5.0
    assert result["usdt"]["copy_sync_eq"] == 90.0
    assert result["usdt"]["strategy_eq"] == 5.0
    assert result["balances"][0]["ccy"] == "BTC"  # 按估值降序


def test_stale_cache_on_network_failure(tmp_path):
    fake = _FakeOkx({INSTRUMENTS: {"code": "0", "data": _SPOT_ROWS}})
    client = OkxSpotClient(_cfg(tmp_path, ttl=0), okx_client=fake)
    assert client.sync_instruments(refresh=True)["source"] == "live"

    fake._responses[INSTRUMENTS] = RuntimeError("network down")
    stale = client.sync_instruments(refresh=True)
    assert stale["ok"] is True and stale["source"] == "stale_cache"
    assert "network down" in stale["warning"]
    assert stale["count"] == 4


def test_failure_without_cache_returns_ok_false(tmp_path):
    client = OkxSpotClient(
        _cfg(tmp_path), okx_client=_FakeOkx({INSTRUMENTS: RuntimeError("boom")}))
    result = client.sync_instruments(refresh=True)
    assert result["ok"] is False and "boom" in result["error"]


def test_write_path_is_rejected(tmp_path):
    client = OkxSpotClient(_cfg(tmp_path), okx_client=_FakeOkx({}))
    with pytest.raises(ValueError, match="read_only_violation"):
        client._request("/api/v5/trade/order")


def test_disabled(tmp_path):
    disabled = OkxSpotClient({"okx_spot": {"enabled": False}}, okx_client=_FakeOkx({}))
    assert disabled.get_summary() == {"ok": False, "error": "disabled"}
    assert disabled.get_balances() == {"ok": False, "error": "disabled"}
