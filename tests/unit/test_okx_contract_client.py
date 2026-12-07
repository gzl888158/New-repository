"""OKX 永续/交割合约只读同步客户端单测（不触网）。"""

import time

import pytest

from core.okx_contract_client import OkxContractClient

SWAP_INST = "/api/v5/public/instruments?instType=SWAP"
FUT_INST = "/api/v5/public/instruments?instType=FUTURES"
SWAP_TICK = "/api/v5/market/tickers?instType=SWAP"
FUT_TICK = "/api/v5/market/tickers?instType=FUTURES"
SWAP_POS = "/api/v5/account/positions?instType=SWAP"
FUT_POS = "/api/v5/account/positions?instType=FUTURES"
SWAP_MARK = "/api/v5/public/mark-price?instType=SWAP"
FUT_MARK = "/api/v5/public/mark-price?instType=FUTURES"
SWAP_OI = "/api/v5/public/open-interest?instType=SWAP"
FUT_OI = "/api/v5/public/open-interest?instType=FUTURES"


def _ms(days):
    """相对当前时刻 N 天的毫秒时间戳（到期分桶类断言用，避免写死日期）。"""
    return str(int((time.time() + days * 86400) * 1000))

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


def _cfg(tmp_path, ttl=300, **extra):
    section = {"enabled": True, "cache_ttl_sec": ttl,
               "quote_ttl_sec": ttl,
               "cache_dir": str(tmp_path / "contracts")}
    section.update(extra)
    return {"okx_contract": section}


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


# ─── 二期：交割到期 / 资金费率 / 基差 / OI ───

def test_contract_expiry_buckets():
    from kernel.contracts_expiry import contract_expiry

    now = 1800000000.0
    none = contract_expiry("", now=now)
    assert none["expiry_bucket"] == "none" and none["days_to_expiry"] is None

    expired = contract_expiry(str(int((now - 86400) * 1000)), now=now)
    assert expired["expiry_bucket"] == "expired"
    assert expired["days_to_expiry"] == -1.0  # 负天数不得折成 0

    assert contract_expiry(str(int((now + 2 * 86400) * 1000)), now=now)["expiry_bucket"] == "imminent"
    assert contract_expiry(str(int((now + 5 * 86400) * 1000)), now=now)["expiry_bucket"] == "near"
    assert contract_expiry(str(int((now + 20 * 86400) * 1000)), now=now)["expiry_bucket"] == "month"
    assert contract_expiry(str(int((now + 60 * 86400) * 1000)), now=now)["expiry_bucket"] == "normal"
    # 秒级时间戳容忍
    assert contract_expiry(str(int(now + 2 * 86400)), now=now)["expiry_bucket"] == "imminent"
    assert contract_expiry("not-a-ts", now=now)["expiry_bucket"] == "none"


def test_instruments_carry_expiry_fields(tmp_path):
    futures = [dict(_FUTURES[0], expTime=_ms(1.5)),
               dict(_FUTURES[1], expTime=_ms(40))]
    fake = _FakeOkx({SWAP_INST: {"code": "0", "data": _SWAP},
                     FUT_INST: {"code": "0", "data": futures}})
    client = OkxContractClient(_cfg(tmp_path), okx_client=fake)
    data = client.sync_instruments(refresh=True)
    by_id = {i["inst_id"]: i for i in data["instruments"]}
    assert by_id["BTC-USDT-SWAP"]["expiry_bucket"] == "none"
    assert by_id["BTC-USDT-260626"]["expiry_bucket"] == "imminent"
    assert by_id["BTC-USDT-260626"]["expiry_label"].startswith("临交割")
    assert by_id["XAU-USDT-260626"]["expiry_bucket"] == "normal"
    assert by_id["XAU-USDT-260626"]["days_to_expiry"] > 30


def test_positions_keep_unknown_catalog_instruments(tmp_path):
    # 交割合约已从目录下架/到期时，持仓不得因目录缺条目被静默丢弃
    fake = _FakeOkx({
        SWAP_INST: {"code": "0", "data": _SWAP}, FUT_INST: {"code": "0", "data": _FUTURES},
        SWAP_POS: {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "posSide": "long", "pos": "1",
             "avgPx": "100", "markPx": "110", "upl": "20", "margin": "40",
             "notionalUsd": "200", "lever": "5"},
        ]},
        FUT_POS: {"code": "0", "data": [
            {"instId": "XYZ-USDT-261231", "instType": "FUTURES", "posSide": "short", "pos": "-2",
             "avgPx": "50", "markPx": "52", "upl": "-5", "imr": "20",
             "notionalUsd": "100", "lever": "5"},
        ]},
    })
    client = OkxContractClient(_cfg(tmp_path), okx_client=fake)
    result = client.get_positions()
    assert result["count"] == 2  # 不再 1
    by_id = {p["inst_id"]: p for p in result["positions"]}
    assert by_id["XYZ-USDT-261231"]["category_label"] == "未知"
    assert by_id["XYZ-USDT-261231"]["expiry_bucket"] == "none"
    assert by_id["BTC-USDT-SWAP"]["category_label"] == "加密资产"


def test_funding_scope_annualized_and_partial_failure(tmp_path):
    fake = _FakeOkx({
        SWAP_INST: {"code": "0", "data": _SWAP}, FUT_INST: {"code": "0", "data": _FUTURES},
        SWAP_POS: {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "posSide": "long", "pos": "1",
             "avgPx": "100", "markPx": "110", "upl": "20", "margin": "40",
             "notionalUsd": "200", "lever": "5"},
        ]},
        FUT_POS: {"code": "0", "data": []},
        "/api/v5/public/funding-rate?instId=BTC-USDT-SWAP": {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "fundingRate": "0.0001", "premium": "0.0002",
             "nextFundingTime": _ms(0.01)}]},
        "/api/v5/public/funding-rate?instId=ETH-USDT-SWAP": RuntimeError("rate down"),
    })
    client = OkxContractClient(_cfg(tmp_path, funding_watchlist=["ETH-USDT-SWAP"]),
                               okx_client=fake)
    result = client.get_funding_rates()
    assert result["ok"] and result["source"] == "positions+watchlist"
    assert result["count"] == 1  # 持仓 BTC 成功，关注列表 ETH 失败
    entry = result["entries"][0]
    assert entry["inst_id"] == "BTC-USDT-SWAP"
    assert entry["funding_rate_pct"] == pytest.approx(0.01, abs=1e-9)
    assert entry["annualized_pct"] == pytest.approx(10.95, abs=1e-6)
    assert entry["next_funding_time"]
    assert result["failed"] == [{"inst_id": "ETH-USDT-SWAP", "error": "rate down"}]

    explicit = client.get_funding_rates(inst_ids=["DOGE-USDT"], refresh=True)
    assert explicit["count"] == 0  # 非 SWAP 一律不进入资金费率面


def test_marks_open_interest_and_basis(tmp_path):
    futures = [dict(_FUTURES[0], expTime=_ms(10))]
    fake = _FakeOkx({
        SWAP_INST: {"code": "0", "data": _SWAP}, FUT_INST: {"code": "0", "data": futures},
        FUT_POS: {"code": "0", "data": [
            {"instId": "BTC-USDT-260626", "instType": "FUTURES", "posSide": "long", "pos": "1",
             "avgPx": "100", "markPx": "101", "upl": "1", "imr": "20",
             "notionalUsd": "101", "lever": "5"},
        ]},
        SWAP_POS: {"code": "0", "data": []},
        SWAP_MARK: {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "markPx": "100.5", "ts": "1"}]},
        FUT_MARK: {"code": "0", "data": [
            {"instId": "BTC-USDT-260626", "instType": "FUTURES", "markPx": "102", "ts": "1"}]},
        SWAP_OI: {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "oi": "10", "oiCcy": "1",
             "oiUsd": "1000", "ts": "1"}]},
        FUT_OI: {"code": "0", "data": [
            {"instId": "BTC-USDT-260626", "instType": "FUTURES", "oi": "5", "oiCcy": "0.5",
             "oiUsd": "500", "ts": "1"}]},
        "/api/v5/market/index-tickers?instId=BTC-USDT": {"code": "0", "data": [
            {"instId": "BTC-USDT", "idxPx": "100", "ts": "1"}]},
    })
    client = OkxContractClient(_cfg(tmp_path), okx_client=fake)

    marks = client.get_mark_prices()
    assert marks["ok"] and marks["count"] == 2
    assert marks["marks"]["BTC-USDT-260626"]["mark_px"] == 102.0

    oi = client.get_open_interest()
    assert oi["count"] == 2 and oi["total_oi_usd"] == 1500.0
    assert oi["items"][0]["oi_usd"] == 1000.0  # 按 OI USD 降序

    basis = client.get_futures_basis()
    assert basis["ok"] and basis["count"] == 1
    entry = basis["entries"][0]
    assert entry["basis_pct"] == pytest.approx(2.0, abs=1e-9)
    assert entry["annualized_pct"] == pytest.approx(73.0, abs=1e-6)  # 2% × 365/10
    assert entry["days_to_expiry"] == pytest.approx(10.0, abs=0.05)


def test_derivatives_aggregate_and_expiring(tmp_path):
    futures = [dict(_FUTURES[0], expTime=_ms(2)),   # imminent
               dict(_FUTURES[1], expTime=_ms(5)),   # near
               dict(_FUTURES[1], instId="XAU-USDT-270101", expTime=_ms(60))]  # normal 不入
    fake = _FakeOkx({
        SWAP_INST: {"code": "0", "data": _SWAP}, FUT_INST: {"code": "0", "data": futures},
        SWAP_POS: {"code": "0", "data": []},
        FUT_POS: {"code": "0", "data": []},
        SWAP_MARK: {"code": "0", "data": []}, FUT_MARK: {"code": "0", "data": []},
        SWAP_OI: {"code": "0", "data": []}, FUT_OI: {"code": "0", "data": []},
    })
    client = OkxContractClient(_cfg(tmp_path), okx_client=fake)
    data = client.get_derivatives()
    assert data["ok"]
    assert data["expiring_soon_count"] == 2
    ids = [x["inst_id"] for x in data["expiring_soon"]]
    assert ids[0] == "BTC-USDT-260626"  # 剩余天数升序
    assert data["funding"]["count"] == 0 and data["basis"]["count"] == 0
    assert data["open_interest"]["total_oi_usd"] == 0.0


def test_routes_expiring_filter_and_derivatives(tmp_path, monkeypatch):
    import dashboard.contract_routes as cr
    import dashboard.contract_derivatives_routes as cdr

    class _Stub:
        def sync_instruments(self, refresh=False):
            return {"ok": True, "source": "live", "synced_at": "t", "count": 3,
                    "type_counts": {"交割合约": 3}, "category_counts": {"加密资产": 3},
                    "instruments": [
                        {"inst_id": "BTC-USDT-260626", "inst_type": "FUTURES",
                         "days_to_expiry": 1.0, "state": "live"},
                        {"inst_id": "BTC-USDT-261226", "inst_type": "FUTURES",
                         "days_to_expiry": 20.0, "state": "live"},
                        {"inst_id": "BTC-USDT-SWAP", "inst_type": "SWAP",
                         "days_to_expiry": None, "state": "live"},
                    ]}

        def get_derivatives(self, inst_ids=None, refresh=False):
            return {"ok": True, "seen_inst_ids": inst_ids}

    monkeypatch.setattr(cr, "_CLIENT", _Stub())
    import flask
    app = flask.Flask(__name__)
    cr.register_routes(app)
    cdr.register_routes(app)
    http = app.test_client()

    resp = http.get("/api/contracts/instruments?expiring_within=3")
    body = resp.get_json()
    assert body["count"] == 1 and body["instruments"][0]["inst_id"] == "BTC-USDT-260626"

    resp = http.get("/api/contracts/derivatives?inst_ids=ETH-USDT-SWAP,BTC-USDT-SWAP")
    body = resp.get_json()
    assert body["ok"] and body["seen_inst_ids"] == ["ETH-USDT-SWAP", "BTC-USDT-SWAP"]
