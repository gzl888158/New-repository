"""r125 现货行情完善（红证先行）：点差/日内口径/K线/盘口/详情。

现状（12-07 探针）：/api/v5/market/tickers?instType=SPOT 返回 1264 行、目录内 1258 行，
其中 1246 行有买卖一档；现实现只取 last/open24h/high24h/low24h/volCcy24h/ts，丢弃
bidPx/askPx/bidSz/askSz/vol24h/lastSz/sodUtc0/sodUtc8 →
  · 没有点差：实测 BTC-USDT 0.02bp、全场中位 42bp、p90 185bp、最差 19443bp（XVICR-USDT），
    而 TP/SL 的成本口径正是「价差 + 滑点」（12-06 统计：价差成本 2.94 USDT）；
  · 没有 UTC0/UTC8 开盘价口径的日内涨跌（1153/1258 个对的 sodUtc0 != open24h）；
  · 6 个 TEST*/XTEST* 假行情被静默丢弃，看板看不到「剔除了什么」；
  · 无 K 线与盘口 → 无法看趋势与可成交量。/market/candles、/market/history-candles、
    /market/books、/market/ticker 均已实测可用（公开接口）。
"""
import time

import pytest

from core.okx_spot_client import OkxSpotClient

INSTRUMENTS = "/api/v5/public/instruments"
TICKERS = "/api/v5/market/tickers"
TICKER = "/api/v5/market/ticker"
BOOKS = "/api/v5/market/books"
CANDLES = "/api/v5/market/candles"
HISTORY_CANDLES = "/api/v5/market/history-candles"

_INST_ROWS = [
    {"instId": "BTC-USDT", "instCategory": "1", "baseCcy": "BTC", "quoteCcy": "USDT",
     "state": "live", "minSz": "0.00001", "lotSz": "0.00000001", "tickSz": "0.1",
     "maxMktAmt": "1000000", "listTime": "1611907686000", "groupId": "12",
     "floatPxLmtPct": "0.005", "tradeQuoteCcyList": ["USDT"], "upcChg": []},
    {"instId": "PEOPLE-EUR", "instCategory": "1", "baseCcy": "PEOPLE", "quoteCcy": "EUR",
     "state": "live", "minSz": "1", "lotSz": "1", "tickSz": "0.00001",
     "maxMktAmt": "1000", "listTime": "1660000000000", "groupId": "3",
     "expTime": str(int(time.time() * 1000) + 3 * 86400000), "tradeQuoteCcyList": ["EUR"],
     "upcChg": [{"param": "tickSz", "newValue": "0.0001", "effTime": "1800000000000"}]},
]

_TICKER_ROWS = [
    # 实测样本（12-07）
    {"instId": "PEOPLE-EUR", "instType": "SPOT", "last": "0.00363", "lastSz": "13617.84576",
     "askPx": "0.00368", "askSz": "71108.459716", "bidPx": "0.003661", "bidSz": "33337.607327",
     "open24h": "0.003288", "high24h": "0.003691", "low24h": "0.003288",
     "volCcy24h": "5249.514928178945", "vol24h": "1465977.255398", "ts": "1796603648383",
     "sodUtc0": "0.00363", "sodUtc8": "0.003623"},
    {"instId": "BTC-USDT", "instType": "SPOT", "last": "46637.9", "lastSz": "0.00587981",
     "askPx": "46638", "askSz": "0.19873677", "bidPx": "46637.9", "bidSz": "0.34721527",
     "open24h": "43205", "high24h": "47312.4", "low24h": "42938.7",
     "volCcy24h": "914259735.207262358", "vol24h": "20102.00550945", "ts": "1796603840663",
     "sodUtc0": "46427.7", "sodUtc8": "46415.9"},
    {"instId": "NOBOOK-USDT", "instType": "SPOT", "last": "1", "lastSz": "0",
     "askPx": "", "askSz": "", "bidPx": "", "bidSz": "", "open24h": "1",
     "high24h": "1", "low24h": "1", "volCcy24h": "0", "vol24h": "0",
     "ts": "1796603840663", "sodUtc0": "1", "sodUtc8": "1"},
    {"instId": "TEST002-USDT", "instType": "SPOT", "last": "999", "lastSz": "1",
     "askPx": "1000", "askSz": "1", "bidPx": "998", "bidSz": "1", "open24h": "1",
     "high24h": "1000", "low24h": "1", "volCcy24h": "1000000", "vol24h": "1",
     "ts": "1796603840663", "sodUtc0": "1", "sodUtc8": "1"},
]

# 实测（12-07）/api/v5/market/books 的行只有 asks/bids/seqId/ts —— 没有 instId，
# 因此盘口结果的交易对标识必须回落到请求参数，否则前端拿到空串。
_BOOK_ROW = {"asks": [["46638", "0.19873677", "0", "2"], ["46640", "0.5", "0", "1"]],
             "bids": [["46637.9", "0.34721527", "0", "3"], ["46636", "1.0", "0", "1"]],
             "ts": "1796603766601", "seqId": 86392480830}

# OKX 返回新→旧：[ts, o, h, l, c, vol(base), volCcy(quote), volCcyUsd, confirm]
_CANDLE_ROWS = [
    ["1796601600000", "46427.7", "46698.4", "46370.1", "46637.9", "120", "5590000", "5590000", "0"],
    ["1796598000000", "45808.5", "46583.1", "45777.8", "46427.7", "300", "13900000", "13900000", "1"],
    ["1796594400000", "46000", "46100", "45600", "45808.5", "250", "11500000", "11500000", "1"],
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


def _client(tmp_path, extra=None):
    responses = {INSTRUMENTS: {"code": "0", "data": _INST_ROWS},
                 TICKERS: {"code": "0", "data": _TICKER_ROWS}}
    responses.update(extra or {})
    cfg = {"okx_spot": {"enabled": True, "cache_ttl_sec": 300, "quote_ttl_sec": 300,
                        "cache_dir": str(tmp_path / "spot")}}
    return OkxSpotClient(cfg, okx_client=_FakeOkx(responses))


def _quotes(tmp_path, extra=None):
    result = _client(tmp_path, extra).get_quotes(refresh=True)
    assert result["ok"] is True
    return result, {q["inst_id"]: q for q in result["quotes"]}


# ── 行情逐笔字段 ──────────────────────────────────────────────

def test_quotes_carry_best_bid_ask_and_spread(tmp_path):
    """点差是成本口径的地基：买一/卖一/中价/点差(bp) 必须成字段。"""
    _, q = _quotes(tmp_path)
    btc = q["BTC-USDT"]
    assert btc["bid_px"] == pytest.approx(46637.9)
    assert btc["ask_px"] == pytest.approx(46638.0)
    assert btc["mid_px"] == pytest.approx(46637.95)
    assert btc["spread_bp"] == pytest.approx(0.0214, abs=1e-3)
    assert btc["has_book"] is True
    people = q["PEOPLE-EUR"]
    assert people["spread_bp"] == pytest.approx((0.00368 - 0.003661) / 0.0036705 * 10000, abs=1e-3)


def test_quotes_carry_base_volume_and_sod_change(tmp_path):
    """vol24h（基础币量）与 UTC0/UTC8 开盘价口径的日内涨跌必须与 24h 滚动涨跌并列。"""
    _, q = _quotes(tmp_path)
    people = q["PEOPLE-EUR"]
    assert people["vol24h"] == pytest.approx(1465977.255398)
    assert people["last_sz"] == pytest.approx(13617.84576)
    assert people["sod_utc0"] == pytest.approx(0.00363)
    assert people["chg_sod0_pct"] == pytest.approx(0.0, abs=1e-9)
    assert people["chg_sod8_pct"] == pytest.approx((0.00363 - 0.003623) / 0.003623 * 100, abs=1e-3)
    assert people["chg24h_pct"] == pytest.approx((0.00363 - 0.003288) / 0.003288 * 100, abs=1e-3)
    assert people["amplitude_pct"] == pytest.approx(
        (0.003691 - 0.003288) / 0.003288 * 100, abs=1e-3)
    assert people["pos_in_range_pct"] == pytest.approx(
        (0.00363 - 0.003288) / (0.003691 - 0.003288) * 100, abs=1e-2)


def test_quotes_tag_liquidity_and_catalog_signals(tmp_path):
    """流动性分层 + 目录信号（即将下架/变更预告）随行情透出，供筛选排序。"""
    _, q = _quotes(tmp_path)
    assert q["BTC-USDT"]["liquidity_tier"] == "主力"
    assert q["PEOPLE-EUR"]["liquidity_tier"] == "冷门"
    assert q["PEOPLE-EUR"]["is_delisting"] is True
    assert q["PEOPLE-EUR"]["has_pending_changes"] is True
    assert q["BTC-USDT"]["is_delisting"] is False
    assert q["BTC-USDT"]["fee_group_label"] == "Spot group one"


def test_quote_rows_carry_every_signal_filter_quotes_accepts(tmp_path):
    """by_signal 认得 delist/change/new/zero 四个 flag，行情行必须全部带这些键。

    缺 is_zero_fee 时 /api/spot/quotes?flag=zero 会静默返回空表（看着像「没有零费率对」，
    实测目录里 4 个），所以这里锁结构而不是锁单个键：新增 flag 时本测试自动覆盖。

    顶层不 import core.okx_spot_market，保持 HEAD 树上「逐例行为级红」而不是收集期报错。
    """
    from core.okx_spot_market import SIGNAL_KEYS, filter_quotes, quote_extras

    out = quote_extras({"instId": "Z-USDC", "last": "1"},
                       {k: True for k in SIGNAL_KEYS.values()})
    assert set(SIGNAL_KEYS.values()) <= set(out)
    assert all(out[k] is True for k in SIGNAL_KEYS.values())
    assert [q["inst_id"] for q in filter_quotes([out], flag="zero")] == ["Z-USDC"]
    assert filter_quotes([out], flag="delist") == [out]
    assert filter_quotes([dict(out, is_zero_fee=False)], flag="zero") == []


def test_quotes_summary_reports_exclusion_and_spread_board(tmp_path):
    """剔除的非目录行情要如实计数；全场点差与流动性分层要给出汇总。"""
    result, _ = _quotes(tmp_path)
    assert result["count"] == 2                       # 目录内只有 BTC-USDT / PEOPLE-EUR
    assert result["excluded_count"] == 2              # NOBOOK-USDT（不在目录）+ TEST002-USDT
    assert "TEST002-USDT" in result["excluded_sample"]
    board = result["board"]
    assert board["no_book_count"] == 0
    assert board["median_spread_bp"] == pytest.approx((0.0214 + 51.77) / 2, abs=0.5)
    assert board["tiers"]["主力"] == 1 and board["tiers"]["冷门"] == 1
    assert board["top_gainers"][0]["inst_id"] == "PEOPLE-EUR"   # +10.4% > BTC +7.9%
    assert board["top_losers"] == []                            # 目录内无下跌对


def test_quotes_board_counts_missing_book_rows(tmp_path):
    """目录内但无买卖一档的对（实测 12 个）计入 no_book_count，不得算成 0 点差。"""
    rows = list(_TICKER_ROWS)
    rows[0] = dict(rows[0], instId="PEOPLE-EUR", bidPx="", askPx="", bidSz="", askSz="")
    result, q = _quotes(tmp_path, {TICKERS: {"code": "0", "data": rows}})
    assert q["PEOPLE-EUR"]["has_book"] is False
    assert q["PEOPLE-EUR"]["spread_bp"] is None
    assert result["board"]["no_book_count"] == 1


# ── K 线 ─────────────────────────────────────────────────────

def test_candles_normalized_ascending_with_summary(tmp_path):
    result = _client(tmp_path, {CANDLES: {"code": "0", "data": _CANDLE_ROWS}})
    candles = result.get_candles("BTC-USDT", bar="1H", limit=3, refresh=True)
    assert candles["ok"] is True and candles["bar"] == "1H"
    rows = candles["candles"]
    assert [r["ts_ms"] for r in rows] == [1796594400000, 1796598000000, 1796601600000]
    assert rows[0]["open"] == pytest.approx(46000.0)
    assert rows[0]["close"] == pytest.approx(45808.5)
    assert rows[0]["vol"] == pytest.approx(250.0)        # 基础币量
    assert rows[0]["vol_ccy"] == pytest.approx(11500000.0)  # 报价币量
    assert rows[0]["closed"] is True                     # confirm=1
    assert rows[2]["closed"] is False                    # 未收盘
    s = candles["summary"]
    assert s["high"] == pytest.approx(46698.4)
    assert s["low"] == pytest.approx(45600.0)
    assert s["chg_pct"] == pytest.approx((46637.9 - 46000) / 46000 * 100, abs=1e-3)
    assert s["last_close"] == pytest.approx(46637.9)
    assert s["count"] == 3
    assert s["atr_pct"] > 0


def test_candles_history_flag_uses_history_endpoint(tmp_path):
    fake = _FakeOkx({HISTORY_CANDLES: {"code": "0", "data": _CANDLE_ROWS}})
    cfg = {"okx_spot": {"enabled": True, "cache_dir": "/nonexistent-spot-cache"}}
    client = OkxSpotClient(cfg, okx_client=fake)
    result = client.get_candles("BTC-USDT", bar="1D", limit=3, history=True, refresh=True)
    assert result["ok"] is True
    assert any(HISTORY_CANDLES in path for _, path in fake.calls)


def test_candles_rejects_unknown_bar_and_injected_inst_id(tmp_path):
    client = _client(tmp_path, {CANDLES: {"code": "0", "data": _CANDLE_ROWS}})
    bad_bar = client.get_candles("BTC-USDT", bar="7Q")
    assert bad_bar["ok"] is False and bad_bar["error"] == "unsupported_bar"
    injected = client.get_candles("BTC-USDT?limit=1&instId=X")
    assert injected["ok"] is False and injected["error"] == "invalid_inst_id"


# ── 盘口 ─────────────────────────────────────────────────────

def test_book_exposes_depth_in_quote_terms(tmp_path):
    """盘口要给到「按金额可成交量」：0.02 张级别的实盘必须看得见深度是否够。"""
    client = _client(tmp_path, {BOOKS: {"code": "0", "data": [_BOOK_ROW]}})
    book = client.get_book("BTC-USDT", depth=2, refresh=True)
    assert book["ok"] is True
    assert book["inst_id"] == "BTC-USDT"          # 上游不给 instId，回落请求参数
    assert book["best_bid"] == pytest.approx(46637.9)
    assert book["best_ask"] == pytest.approx(46638.0)
    assert book["spread_bp"] == pytest.approx(0.0214, abs=1e-3)
    assert book["bid_depth_usdt"] == pytest.approx(46637.9 * 0.34721527 + 46636 * 1.0, rel=1e-9)
    assert book["ask_depth_usdt"] == pytest.approx(46638 * 0.19873677 + 46640 * 0.5, rel=1e-9)
    assert -1 <= book["imbalance"] <= 1
    assert book["bids"][0] == {"px": 46637.9, "sz": pytest.approx(0.34721527), "orders": 3}


def test_book_failure_is_failsafe(tmp_path):
    client = _client(tmp_path, {BOOKS: RuntimeError("rate limited")})
    result = client.get_book("BTC-USDT", refresh=True)
    assert result["ok"] is False and "rate limited" in result["error"]


# ── 详情聚合 ─────────────────────────────────────────────────

def test_detail_merges_catalog_ticker_book_and_candles(tmp_path):
    extra = {TICKER: {"code": "0", "data": [_TICKER_ROWS[1]]},
             BOOKS: {"code": "0", "data": [_BOOK_ROW]},
             CANDLES: {"code": "0", "data": _CANDLE_ROWS}}
    detail = _client(tmp_path, extra).get_detail("BTC-USDT", bar="1H", limit=3, refresh=True)
    assert detail["ok"] is True
    assert detail["inst_id"] == "BTC-USDT"
    assert detail["instrument"]["fee_group"] == "12"
    assert detail["quote"]["spread_bp"] == pytest.approx(0.0214, abs=1e-3)
    assert detail["book"]["bid_depth_usdt"] > 0
    assert detail["candles"]["summary"]["count"] == 3


def test_detail_survives_partial_failure(tmp_path):
    extra = {TICKER: {"code": "0", "data": [_TICKER_ROWS[1]]},
             BOOKS: RuntimeError("boom"),
             CANDLES: {"code": "0", "data": []}}
    detail = _client(tmp_path, extra).get_detail("BTC-USDT", refresh=True)
    assert detail["ok"] is True
    assert detail["book"]["ok"] is False and "boom" in detail["book"]["error"]
    assert detail["candles"]["ok"] is False


def test_new_market_paths_are_read_only_whitelisted(tmp_path):
    """新增端点必须仍在只读白名单内；写路径继续被拒。"""
    client = _client(tmp_path)
    for path in (CANDLES, HISTORY_CANDLES, BOOKS, TICKER):
        client._request(path)          # 不得抛 read_only_violation
    with pytest.raises(ValueError, match="read_only_violation"):
        client._request("/api/v5/trade/order")


def test_disabled_client_returns_error_for_new_endpoints(tmp_path):
    client = OkxSpotClient({"okx_spot": {"enabled": False}}, okx_client=_FakeOkx({}))
    assert client.get_candles("BTC-USDT") == {"ok": False, "error": "disabled"}
    assert client.get_book("BTC-USDT") == {"ok": False, "error": "disabled"}
    assert client.get_detail("BTC-USDT") == {"ok": False, "error": "disabled"}
