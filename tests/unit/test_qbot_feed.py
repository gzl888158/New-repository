"""OKX 公共行情适配器：解析、瞬时失败重试、错误隔离。"""
from __future__ import annotations

import requests

from qbot.config import FeedCfg
from qbot.feed import OkxPublicFeed


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _FlakySession:
    def __init__(self):
        self.calls = 0

    def get(self, url, params=None, timeout=None, proxies=None):
        self.calls += 1
        if self.calls == 1:
            raise requests.ConnectionError("transient")
        if url.endswith("/api/v5/market/ticker"):
            return _Resp({"code": "0", "data": [{
                "instId": params["instId"], "bidPx": "100.0", "askPx": "100.1",
                "last": "100.05", "bidSz": "10", "askSz": "12",
                "ts": "1796366000000"}]})
        if url.endswith("/api/v5/market/trades"):
            return _Resp({"code": "0", "data": [{
                "tradeId": "1", "px": "100.0", "sz": "2", "side": "sell",
                "ts": "1796366000000"}]})
        return _Resp({"code": "0", "data": []})


def _cfg():
    return FeedCfg(base_url="https://example.invalid", proxy=None,
                   timeout_s=5.0, symbols=("BTC-USDT-SWAP",))


def test_poll_retries_transient_connection_error():
    session = _FlakySession()
    feed = OkxPublicFeed(_cfg(), session=session)
    snap = feed.poll(["BTC-USDT-SWAP"])
    assert snap.errors == {}
    assert snap.tickers["BTC-USDT-SWAP"].bid == 100.0
    assert snap.trades["BTC-USDT-SWAP"][0].side == "sell"
    assert session.calls == 3  # ticker 失败一次后重试成功 + trades 一次


def test_poll_reports_per_symbol_error_and_keeps_others():
    class _BoomSession:
        def get(self, url, params=None, timeout=None, proxies=None):
            raise requests.ConnectionError("down")

    feed = OkxPublicFeed(_cfg(), session=_BoomSession())
    snap = feed.poll(["BTC-USDT-SWAP"])
    assert "BTC-USDT-SWAP" in snap.errors
    assert snap.tickers == {}
    assert snap.exchange_age_s("BTC-USDT-SWAP") is None
