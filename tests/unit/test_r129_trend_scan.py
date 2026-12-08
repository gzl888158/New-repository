# -*- coding: utf-8 -*-
"""r129 B1/1a 全局趋势扫描红证（红→绿）。

覆盖：纯函数口径（ADX/ATR/状态/强度/分层/排序）、宇宙筛选（USDT 永续/state/turnover/spread/topN/核心币恒含）、
扫描快照（schema/覆盖/降级/原子写）、默认开关、客户端批量方法与只读证明。
"""
import asyncio
import json
import math
import os
from pathlib import Path

import pytest


def _mk_klines(prices, start_ts=1_700_000_000, step=3600):
    """按升序价格生成 OKX 形状 K 线（倒序返回：最新在前）。"""
    rows = []
    for i, p in enumerate(prices):
        ts = start_ts + i * step
        rows.append([str(ts), str(p * 0.999), str(p * 1.002), str(p * 0.998), str(p),
                     "100", "100", "100", "1"])
    return list(reversed(rows))


def _rising(n=240, base=100.0, step=0.004):
    return [base * (1 + step) ** i for i in range(n)]


def _falling(n=240, base=100.0, step=0.004):
    return [base * (1 - step) ** i for i in range(n)]


def _flat(n=240, base=100.0):
    # 带轻微噪声的横盘，避免零波动导致 ADX 除零
    return [base * (1 + 0.0005 * ((-1) ** i)) for i in range(n)]


class FakeOkxClient:
    def __init__(self, tickers, instruments, klines=None, fail_symbols=()):
        self.tickers = tickers
        self.instruments = instruments
        self.klines = klines or {}
        self.fail_symbols = set(fail_symbols)
        self.kline_calls = 0

    async def get_swap_tickers_async(self):
        return self.tickers

    async def get_swap_instruments_async(self):
        return self.instruments

    async def get_kline_async(self, symbol, interval, limit=100):
        self.kline_calls += 1
        if symbol in self.fail_symbols:
            raise RuntimeError("boom")
        return self.klines.get((symbol, interval), [])


def _ticker(inst, last=100.0, vol_ccy=200_000.0, open24=98.0):
    """turnover = volCcy24h * last ≈ 2,000万 USDT，默认过滤通过。"""
    return {
        "instId": inst, "last": str(last), "open24h": str(open24),
        "bidPx": str(last * 0.9999), "askPx": str(last * 1.0001),
        "vol24h": str(vol_ccy / max(last, 1e-9)), "volCcy24h": str(vol_ccy),
    }


def _inst(inst, state="live"):
    return {"instId": inst, "state": state, "ctVal": "1", "lotSz": "1", "tickSz": "0.01"}


def _default_universe(n=24):
    tickers, instruments, klines = [], [], {}
    for i in range(n):
        sym = f"COIN{i:02d}-USDT-SWAP"
        tickers.append(_ticker(sym, last=10.0 + i, vol_ccy=1_000_000.0))
        instruments.append(_inst(sym))
        klines[(sym, "1H")] = _mk_klines(_rising())
        klines[(sym, "4H")] = _mk_klines(_rising(120))
    return tickers, instruments, klines


# ─────────────────────── 纯函数口径 ───────────────────────

class TestPureFunctions:
    def test_ema_converges_on_constant(self):
        from services.market_trend_scanner import ema
        assert ema([5.0] * 50, 20) == pytest.approx(5.0, abs=1e-9)

    def test_wilder_adx_uptrend(self):
        from services.market_trend_scanner import wilder_adx
        prices = _rising()
        highs = [p * 1.002 for p in prices]
        lows = [p * 0.998 for p in prices]
        adx, plus_di, minus_di = wilder_adx(highs, lows, prices)
        assert adx > 25
        assert plus_di > minus_di

    def test_atr_positive(self):
        from services.market_trend_scanner import atr
        prices = _rising()
        highs = [p * 1.002 for p in prices]
        lows = [p * 0.998 for p in prices]
        assert atr(highs, lows, prices) > 0

    def test_trend_state_classification(self):
        from services.market_trend_scanner import classify_trend_state
        assert classify_trend_state(110, 105, 100, 30, 28, 12) == "up"
        assert classify_trend_state(90, 95, 100, 30, 12, 28) == "down"
        assert classify_trend_state(101, 100.5, 100, 10, 15, 14) == "range"
        assert classify_trend_state(110, 105, 100, 12, 20, 10) == "up_weak"
        assert classify_trend_state(90, 95, 100, 12, 10, 20) == "down_weak"

    def test_score_trend_bounds(self):
        from services.market_trend_scanner import score_trend
        assert score_trend(0, 0) == pytest.approx(0.0, abs=1e-6)
        assert score_trend(100, 1) == pytest.approx(1.0, abs=1e-6)
        mid = score_trend(37.5, 0.5)
        assert 0.0 < mid < 1.0

    def test_liquidity_tier(self):
        from services.market_trend_scanner import liquidity_tier
        assert liquidity_tier(50_000_000, 2) == "A"
        assert liquidity_tier(8_000_000, 12) == "B"
        assert liquidity_tier(5_100_000, 19) == "C"

    def test_rank_score_weights(self):
        from services.market_trend_scanner import rank_score
        w = {"trend": 0.5, "momentum": 0.2, "liquidity": 0.3}
        lo = rank_score(0.0, -0.05, 0.0, w)
        hi = rank_score(1.0, 0.05, 1.0, w)
        assert 0.0 <= lo < hi <= 1.0


# ─────────────────────── 宇宙筛选 ───────────────────────

class TestUniverseSelection:
    def test_filters_and_top_n(self):
        from services.market_trend_scanner import select_universe
        tickers = []
        instruments = []
        # 30 个合格币
        for i in range(30):
            sym = f"OK{i:02d}-USDT-SWAP"
            tickers.append(_ticker(sym, last=10 + i, vol_ccy=1_000_000 + i * 100_000))
            instruments.append(_inst(sym))
        # 干扰项：非 USDT 永续 / 非 live / 成交额不足 / 价差过宽
        tickers.append(_ticker("BAD-USDC-SWAP"))
        instruments.append(_inst("BAD-USDC-SWAP"))
        tickers.append(_ticker("STOP-USDT-SWAP"))
        instruments.append(_inst("STOP-USDT-SWAP", state="suspend"))
        tickers.append(_ticker("TINY-USDT-SWAP", vol_ccy=1000.0))
        instruments.append(_inst("TINY-USDT-SWAP"))
        wide = _ticker("WIDE-USDT-SWAP")
        wide["bidPx"] = "90"
        wide["askPx"] = "110"
        tickers.append(wide)
        instruments.append(_inst("WIDE-USDT-SWAP"))

        selected, meta = select_universe(tickers, instruments, top_n=24,
                                         min_turnover=5_000_000, max_spread_bp=20,
                                         core_symbols=())
        assert len(selected) == 24
        assert all(s.endswith("-USDT-SWAP") for s in selected)
        assert "BAD-USDC-SWAP" not in selected
        assert "STOP-USDT-SWAP" not in selected
        assert "TINY-USDT-SWAP" not in selected
        assert "WIDE-USDT-SWAP" not in selected
        assert meta["eligible"] >= 30

    def test_core_symbols_always_included(self):
        from services.market_trend_scanner import select_universe
        tickers, instruments = [], []
        for i in range(30):
            sym = f"OK{i:02d}-USDT-SWAP"
            tickers.append(_ticker(sym, last=10 + i, vol_ccy=10_000_000 + i * 1_000_000))
            instruments.append(_inst(sym))
        core = "OK00-USDT-SWAP"  # 成交额最小、本会被挤出 TopN
        tickers.append(_ticker(core, last=10, vol_ccy=5_100_000))
        instruments.append(_inst(core))
        selected, _meta = select_universe(tickers, instruments, top_n=24,
                                          min_turnover=5_000_000, max_spread_bp=20,
                                          core_symbols=(core,))
        assert core in selected
        assert len(selected) == 24


# ─────────────────────── 扫描与快照 ───────────────────────

class TestScanner:
    def test_scan_snapshot_schema_and_file(self, tmp_path):
        from services.market_trend_scanner import MarketTrendScanner, SCHEMA_VERSION
        tickers, instruments, klines = _default_universe(24)
        client = FakeOkxClient(tickers, instruments, klines)
        snap_path = tmp_path / "trend_scan_snapshot.json"
        scanner = MarketTrendScanner({"trend_scan": {"enabled": True, "top_n": 24}},
                                     client, snapshot_path=str(snap_path))
        snap = asyncio.run(scanner.scan_once())

        assert snap["schema_version"] == SCHEMA_VERSION
        assert snap["ts"]
        assert isinstance(snap["duration_sec"], float)
        assert snap["universe"]["selected"] == 24
        assert snap["universe"]["coverage_pct"] >= 95.0
        assert len(snap["rows"]) == 24
        ranks = [r["rank_score"] for r in snap["rows"]]
        assert ranks == sorted(ranks, reverse=True)
        row = snap["rows"][0]
        for key in ("symbol", "trend_state", "trend_score", "adx", "atr_pct",
                    "spread_bp", "turnover_24h", "liquidity_tier", "momentum_24h",
                    "rank_score", "stale", "error"):
            assert key in row
        on_disk = json.loads(snap_path.read_text(encoding="utf-8"))
        assert on_disk["schema_version"] == SCHEMA_VERSION
        assert len(on_disk["rows"]) == 24

    def test_scan_degrades_on_symbol_failure(self, tmp_path):
        from services.market_trend_scanner import MarketTrendScanner
        tickers, instruments, klines = _default_universe(12)
        fail = "COIN03-USDT-SWAP"
        client = FakeOkxClient(tickers, instruments, klines, fail_symbols={fail})
        scanner = MarketTrendScanner({"trend_scan": {"enabled": True, "top_n": 24}},
                                     client, snapshot_path=str(tmp_path / "s.json"))
        snap = asyncio.run(scanner.scan_once())
        bad = [r for r in snap["rows"] if r["symbol"] == fail]
        assert len(bad) == 1
        assert bad[0]["stale"] is True
        assert bad[0]["error"]
        assert snap["universe"]["coverage_pct"] < 100.0
        ok_rows = [r for r in snap["rows"] if not r["stale"]]
        assert len(ok_rows) == 11

    def test_disabled_scanner_does_not_start_loop(self, tmp_path):
        from services.market_trend_scanner import MarketTrendScanner
        scanner = MarketTrendScanner({"trend_scan": {"enabled": False}},
                                     FakeOkxClient([], []),
                                     snapshot_path=str(tmp_path / "s.json"))
        asyncio.run(scanner.start())
        try:
            assert getattr(scanner, "_task", None) is None
            assert not (tmp_path / "s.json").exists()
        finally:
            asyncio.run(scanner.stop())

    def test_snapshot_params_defaults(self, tmp_path):
        from services.market_trend_scanner import MarketTrendScanner
        tickers, instruments, klines = _default_universe(5)
        scanner = MarketTrendScanner({}, FakeOkxClient(tickers, instruments, klines),
                                     snapshot_path=str(tmp_path / "s.json"))
        snap = asyncio.run(scanner.scan_once())
        p = snap["params"]
        assert p["top_n"] == 24
        assert p["interval_sec"] == 60
        assert "rank_weights" in p


# ─────────────────────── 客户端与只读证明 ───────────────────────

class TestClientAndReadOnly:
    def test_client_bulk_methods_exist(self):
        from core.okx_client import OKXClient
        assert hasattr(OKXClient, "get_swap_tickers_async")
        assert hasattr(OKXClient, "get_swap_instruments_async")

    def test_scanner_source_has_no_trading_verbs(self):
        root = Path(__file__).resolve().parents[2]
        for rel in ("services/market_trend_scanner.py", "dashboard/trend_scan_routes.py"):
            src = (root / rel).read_text(encoding="utf-8")
            for verb in ("place_order", "cancel_order", "transfer(", "withdraw("):
                assert verb not in src, f"{rel} must stay read-only (found {verb})"

    def test_trend_routes_get_only(self):
        from flask import Flask
        from dashboard.trend_scan_routes import register_routes
        app = Flask(__name__)
        register_routes(app)
        rules = [r for r in app.url_map.iter_rules() if r.endpoint.startswith("trend_scan")]
        assert rules
        for r in rules:
            assert r.methods <= {"GET", "HEAD", "OPTIONS"}
        paths = {str(r.rule) for r in rules}
        assert "/api/trend/scan" in paths

    def test_route_serves_snapshot(self, tmp_path, monkeypatch):
        from flask import Flask
        import dashboard.trend_scan_routes as mod
        snap_path = tmp_path / "trend_scan_snapshot.json"
        snap_path.write_text(json.dumps({"schema_version": 1, "ts": "t",
                                         "rows": [{"symbol": "X", "rank_score": 1}]}),
                             encoding="utf-8")
        monkeypatch.setattr(mod, "_snapshot_path", lambda: str(snap_path))
        app = Flask(__name__)
        mod.register_routes(app)
        resp = app.test_client().get("/api/trend/scan")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["available"] is True
        assert body["snapshot"]["rows"][0]["symbol"] == "X"

    def test_route_missing_snapshot_graceful(self, tmp_path, monkeypatch):
        from flask import Flask
        import dashboard.trend_scan_routes as mod
        monkeypatch.setattr(mod, "_snapshot_path", lambda: str(tmp_path / "nope.json"))
        app = Flask(__name__)
        mod.register_routes(app)
        resp = app.test_client().get("/api/trend/scan")
        assert resp.status_code == 200
        assert resp.get_json()["available"] is False
