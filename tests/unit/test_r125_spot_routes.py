"""r125 现货只读路由：目录信号筛选、行情排序/门槛、K线、盘口、详情（红证先行）。"""
import pytest
from flask import Flask

import dashboard.spot_routes as routes
from dashboard.spot_routes import register_routes

INSTRUMENTS = [
    {"inst_id": "BTC-USDT", "base": "BTC", "quote": "USDT", "category": 1,
     "category_label": "加密资产", "state": "live", "state_label": "正常交易",
     "min_sz": 0.00001, "fee_group": "12", "fee_group_label": "Spot group one",
     "is_new_listing": False, "is_delisting": False, "has_pending_changes": False,
     "listed_days": 1700.0},
    {"inst_id": "RVN-USDT", "base": "RVN", "quote": "USDT", "category": 1,
     "category_label": "加密资产", "state": "live", "state_label": "正常交易",
     "min_sz": 1.0, "fee_group": "12", "fee_group_label": "Spot group one",
     "is_new_listing": False, "is_delisting": True, "has_pending_changes": True,
     "delist_in_days": 5.0, "listed_days": 1700.0},
    {"inst_id": "XCSCO-USDC", "base": "XCSCO", "quote": "USDC", "category": 3,
     "category_label": "股票/ETF/指数", "state": "live", "state_label": "正常交易",
     "min_sz": 0.01, "fee_group": "18", "fee_group_label": "组 18（文档未列）",
     "is_new_listing": True, "is_delisting": False, "has_pending_changes": False,
     "listed_days": 2.6},
]

QUOTES = [
    {"inst_id": "BTC-USDT", "base": "BTC", "quote": "USDT", "category_label": "加密资产",
     "last": 46637.9, "chg24h_pct": 7.9, "chg_sod0_pct": 0.45, "vol_ccy24h": 9.1e8,
     "vol24h": 20102.0, "spread_bp": 0.0214, "has_book": True, "liquidity_tier": "主力",
     "is_delisting": False, "has_pending_changes": False},
    {"inst_id": "RVN-USDT", "base": "RVN", "quote": "USDT", "category_label": "加密资产",
     "last": 0.012, "chg24h_pct": -4.0, "chg_sod0_pct": -6.1, "vol_ccy24h": 5000.0,
     "vol24h": 420000.0, "spread_bp": 520.0, "has_book": True, "liquidity_tier": "冷门",
     "is_delisting": True, "has_pending_changes": True},
    {"inst_id": "XVICR-USDT", "base": "XVICR", "quote": "USDT", "category_label": "股票/ETF/指数",
     "last": 1.0, "chg24h_pct": 0.1, "chg_sod0_pct": 0.2, "vol_ccy24h": 30.0,
     "vol24h": 30.0, "spread_bp": 19442.97, "has_book": False, "liquidity_tier": "冷门",
     "is_delisting": False, "has_pending_changes": False, "is_zero_fee": True},
]

CATALOG = {"ok": True, "source": "cache", "synced_at": "2026-12-07T08:00:00",
           "count": 3, "counts": {"加密资产": 2, "股票/ETF/指数": 1},
           "quote_counts": {"USDT": 2, "USDC": 1}, "state_counts": {"正常交易": 3},
           "delisting_count": 1, "pending_change_count": 1, "new_listing_count": 1,
           "zero_fee_count": 0, "multi_quote_count": 1, "fee_groups": {"12": "Spot group one"},
           "delisting": [INSTRUMENTS[1]], "pending_changes": [INSTRUMENTS[1]],
           "newest": [INSTRUMENTS[2]["inst_id"]], "instruments": INSTRUMENTS}

BOARDS = {"median_spread_bp": 260.0, "p90_spread_bp": 10031.0, "no_book_count": 1,
          "zero_vol_count": 0, "tiers": {"主力": 1, "活跃": 0, "一般": 0, "冷门": 2},
          "top_gainers": [{"inst_id": "BTC-USDT", "chg24h_pct": 7.9}],
          "top_losers": [{"inst_id": "RVN-USDT", "chg24h_pct": -4.0}]}

QUOTES_PAYLOAD = {"ok": True, "source": "live", "count": 3, "up": 2, "down": 1, "flat": 0,
                  "avg_chg24h_pct": 1.33, "excluded_count": 6,
                  "excluded_sample": ["TEST002-USDT"], "board": BOARDS, "quotes": QUOTES}

CANDLES = {"ok": True, "inst_id": "BTC-USDT", "bar": "1H", "source": "live",
           "candles": [{"ts_ms": 1, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5,
                        "vol": 10.0, "vol_ccy": 100.0, "closed": True}],
           "summary": {"count": 1, "high": 2.0, "low": 0.5, "chg_pct": 50.0,
                       "atr_pct": 1.2, "last_close": 1.5}}

BOOK = {"ok": True, "inst_id": "BTC-USDT", "depth": 5, "source": "live",
        "best_bid": 46637.9, "best_ask": 46638.0, "spread_bp": 0.0214,
        "bid_depth_usdt": 14300.0, "ask_depth_usdt": 9300.0, "imbalance": 0.21,
        "bids": [{"px": 46637.9, "sz": 0.34, "orders": 3}], "asks": []}


class _FakeSpot:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.calls = []

    def sync_instruments(self, refresh=False):
        self.calls.append(("instruments", refresh))
        return CATALOG if self.enabled else {"ok": False, "error": "disabled"}

    def get_quotes(self, refresh=False):
        self.calls.append(("quotes", refresh))
        return QUOTES_PAYLOAD if self.enabled else {"ok": False, "error": "disabled"}

    def get_candles(self, inst_id, bar="1H", limit=100, history=False, refresh=False):
        self.calls.append(("candles", inst_id, bar, limit, history, refresh))
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        if bar not in ("1H", "1D"):
            return {"ok": False, "error": "unsupported_bar", "inst_id": inst_id, "bar": bar}
        if inst_id != "BTC-USDT":
            return {"ok": False, "error": "invalid_inst_id", "inst_id": inst_id}
        return CANDLES

    def get_book(self, inst_id, depth=10, refresh=False):
        self.calls.append(("book", inst_id, depth, refresh))
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        return BOOK if inst_id == "BTC-USDT" else {"ok": False, "error": "invalid_inst_id",
                                                   "inst_id": inst_id}

    def get_detail(self, inst_id, bar="1H", limit=100, depth=10, refresh=False):
        self.calls.append(("detail", inst_id, bar, limit, depth, refresh))
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        return {"ok": True, "inst_id": inst_id, "instrument": INSTRUMENTS[0],
                "quote": QUOTES[0], "book": BOOK, "candles": CANDLES}


@pytest.fixture
def app(monkeypatch):
    fake = _FakeSpot()
    monkeypatch.setattr(routes, "_CLIENT", fake)
    flask_app = Flask(__name__)
    register_routes(flask_app)
    return flask_app.test_client(), fake


def test_instruments_expose_signal_counts_and_filters(app):
    client, _ = app
    body = client.get("/api/spot/instruments").get_json()
    assert body["ok"] is True and body["count"] == 3
    assert body["delisting_count"] == 1 and body["new_listing_count"] == 1
    assert [d["inst_id"] for d in body["delisting"]] == ["RVN-USDT"]
    assert body["delisting"][0]["delist_in_days"] == 5.0
    assert "board" in body                              # 行情看板随目录一起透出
    delist = client.get("/api/spot/instruments?flag=delist").get_json()
    assert [i["inst_id"] for i in delist["instruments"]] == ["RVN-USDT"]
    change = client.get("/api/spot/instruments?flag=change").get_json()
    assert [i["inst_id"] for i in change["instruments"]] == ["RVN-USDT"]
    new = client.get("/api/spot/instruments?flag=new").get_json()
    assert [i["inst_id"] for i in new["instruments"]] == ["XCSCO-USDC"]
    listed = client.get("/api/spot/instruments?sort=listed").get_json()
    assert [i["inst_id"] for i in listed["instruments"]][0] == "XCSCO-USDC"
    state = client.get("/api/spot/instruments?state=online").get_json()
    assert state["count"] == 3          # "online" 归一成现货实际口径 "live"


def test_quotes_support_spread_sort_and_thresholds(app):
    client, _ = app
    by_spread = client.get("/api/spot/quotes?sort=spread").get_json()
    assert [q["inst_id"] for q in by_spread["quotes"]] == [
        "XVICR-USDT", "RVN-USDT", "BTC-USDT"]
    by_sod = client.get("/api/spot/quotes?sort=sod").get_json()
    assert by_sod["quotes"][0]["inst_id"] == "BTC-USDT"
    tight = client.get("/api/spot/quotes?max_spread_bp=100").get_json()
    assert [q["inst_id"] for q in tight["quotes"]] == ["BTC-USDT"]
    liquid = client.get("/api/spot/quotes?min_vol_ccy=100000").get_json()
    assert [q["inst_id"] for q in liquid["quotes"]] == ["BTC-USDT"]
    flags = client.get("/api/spot/quotes?flag=delist").get_json()
    assert [q["inst_id"] for q in flags["quotes"]] == ["RVN-USDT"]
    body = client.get("/api/spot/quotes").get_json()
    assert body["excluded_count"] == 6 and body["board"]["no_book_count"] == 1


def test_candles_route_maps_validation_errors_to_400(app):
    client, fake = app
    ok = client.get("/api/spot/candles?inst_id=BTC-USDT&bar=1H&limit=100")
    assert ok.status_code == 200
    assert ok.get_json()["summary"]["count"] == 1
    assert ("candles", "BTC-USDT", "1H", 100, False, False) in fake.calls
    bad_bar = client.get("/api/spot/candles?inst_id=BTC-USDT&bar=7Q")
    assert bad_bar.status_code == 400 and bad_bar.get_json()["error"] == "unsupported_bar"
    bad_id = client.get("/api/spot/candles?inst_id=BTC-USDT%3Flimit%3D1")
    assert bad_id.status_code == 400 and bad_id.get_json()["error"] == "invalid_inst_id"
    hist = client.get("/api/spot/candles?inst_id=BTC-USDT&bar=1D&history=1").get_json()
    assert hist["ok"] is True
    assert ("candles", "BTC-USDT", "1D", 100, True, False) in fake.calls


def test_book_and_detail_routes(app):
    client, _ = app
    book = client.get("/api/spot/book?inst_id=BTC-USDT&depth=5")
    assert book.status_code == 200
    assert book.get_json()["bid_depth_usdt"] == 14300.0
    bad = client.get("/api/spot/book?inst_id=BOOM")
    assert bad.status_code == 400 and bad.get_json()["error"] == "invalid_inst_id"
    detail = client.get("/api/spot/detail?inst_id=BTC-USDT&bar=1H&depth=10")
    assert detail.status_code == 200
    body = detail.get_json()
    assert body["instrument"]["inst_id"] == "BTC-USDT"
    assert body["book"]["ok"] is True and body["candles"]["ok"] is True


def test_disabled_module_returns_502(app, monkeypatch):
    client, fake = app
    fake.enabled = False
    for path in ("/api/spot/instruments", "/api/spot/quotes",
                 "/api/spot/candles?inst_id=BTC-USDT", "/api/spot/book?inst_id=BTC-USDT",
                 "/api/spot/detail?inst_id=BTC-USDT"):
        assert client.get(path).status_code == 502


def test_summary_carries_market_board(app, monkeypatch):
    fake = _FakeSpot()
    monkeypatch.setattr(fake, "get_summary", lambda refresh=False: {
        "ok": True, "enabled": True, "count": 3, "counts": {"加密资产": 2},
        "delisting_count": 1, "pending_change_count": 1, "new_listing_count": 1,
        "zero_fee_count": 0, "board": BOARDS, "quote_summary": {"up": 2, "down": 1},
        "balance_summary": {"total_eq_usdt": 611.4}}, raising=False)
    monkeypatch.setattr(routes, "_CLIENT", fake)
    body = app[0].get("/api/spot/summary").get_json()
    assert body["ok"] is True and body["board"]["median_spread_bp"] == 260.0
    assert body["delisting_count"] == 1


def test_summary_flattens_nested_signals(app, monkeypatch):
    """客户端把信号计数收在 signals / quote_summary 下，路由需摊平给前端一次取用。"""
    fake = _FakeSpot()
    monkeypatch.setattr(fake, "get_summary", lambda refresh=False: {
        "ok": True, "enabled": True, "count": 3,
        "signals": {"delisting_count": 2, "pending_change_count": 1,
                    "new_listing_count": 1, "zero_fee_count": 1,
                    "state_counts": {"正常交易": 4, "下架中": 1}},
        "quote_summary": {"up": 2, "down": 1, "board": BOARDS},
        "balance_summary": {"total_eq_usdt": 611.4}}, raising=False)
    monkeypatch.setattr(routes, "_CLIENT", fake)
    body = app[0].get("/api/spot/summary").get_json()
    assert body["delisting_count"] == 2 and body["zero_fee_count"] == 1
    assert body["state_counts"]["下架中"] == 1
    assert body["board"]["no_book_count"] == 1


def test_refresh_flag_still_reaches_client(app):
    client, fake = app
    client.get("/api/spot/instruments?refresh=1")
    assert fake.calls[0] == ("instruments", True)
    client.get("/api/spot/quotes?refresh=true")
    assert ("quotes", True) in fake.calls


def test_dashboard_html_wires_spot_market_fields():
    """页面必须真正消费新口径（点差/日内/区间/流动性/信号），并保留只读声明。"""
    from pathlib import Path
    html = (Path(__file__).parents[2] / "static" / "dashboard_v2.html").read_text(encoding="utf-8")
    for needle in ("/api/spot/detail", "loadSpotDetail", "spotBp", "spread_bp", "chg_sod0_pct",
                   "pos_in_range_pct", "liquidity_tier", "delisting_count", "excluded_count",
                   "bid_depth_usdt"):
        assert needle in html, needle
    assert "不加入交易池、不下单" in html


def test_no_write_routes_are_registered(app):
    """只读承诺：现货路由不得暴露任何 POST/PUT/DELETE 端点。"""
    client, _ = app
    for path in ("/api/spot/candles", "/api/spot/book", "/api/spot/detail",
                 "/api/spot/quotes", "/api/spot/instruments", "/api/spot/summary"):
        for method in (client.post, client.put, client.delete):
            assert method(path, json={"inst_id": "BTC-USDT", "sz": "1"}).status_code == 405
