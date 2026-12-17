# -*- coding: utf-8 -*-
"""r184 USDT 永续 24h 涨幅榜（只读候选池参考）红证。

覆盖：纯函数口径（涨幅/过滤/回退链/排序/去重/Top-N/参考标注/失败降级）、
liquidity_tier 迁移一致、趋势扫描同轮复用接入（快照 gainers 段、零额外 API、
异常隔离）、只读路由 GET /api/trend/gainers 与既有 /api/trend/scan 兼容、
源码无交易动词/无交易依赖证明、看板 HTML 接线与旧服务优雅降级。
"""
import asyncio
import json
from pathlib import Path

import pytest


def _ticker(inst, last=100.0, open24=98.0, vol_ccy=100_000.0,
            bid=None, ask=None, **extra):
    """OKX SWAP ticker 形状；默认 volCcy24h*last=1000万 USDT、点差约 2bp。"""
    row = {
        "instId": inst,
        "last": str(last),
        "open24h": str(open24),
        "high24h": str(max(last, open24) * 1.01),
        "low24h": str(min(last, open24) * 0.99),
        "bidPx": str(last * 0.9999 if bid is None else bid),
        "askPx": str(last * 1.0001 if ask is None else ask),
        "vol24h": str(vol_ccy / max(last, 1e-9)),
        "volCcy24h": str(vol_ccy),
    }
    row.update(extra)
    return row


def _inst(inst, state="live"):
    return {"instId": inst, "state": state, "ctVal": "1", "lotSz": "1", "tickSz": "0.01"}


FOCUS_CFG = {
    "enabled": True,
    "focus_strategy": "auto",
    "focus_symbol": "XRP",
    "candidate_pool_mode": True,
    "candidate_pool": ["XRP-USDT-SWAP", "SUI", "ARB-USDT-SWAP"],
    "single_position": True,
}


# ─────────────────────── 纯函数口径 ───────────────────────

class TestGainersPure:
    def test_ranking_and_change_formula(self):
        from services.swap_gainers import build_gainers_reference
        tickers = [
            _ticker("AAA-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=1_000_000.0),
            _ticker("BBB-USDT-SWAP", last=120.0, open24=100.0, vol_ccy=1_000_000.0),
            _ticker("CCC-USDT-SWAP", last=105.0, open24=100.0, vol_ccy=1_000_000.0),
        ]
        out = build_gainers_reference(tickers, [], ts="2026-12-17T10:00:00")
        assert out["schema_version"] == 1
        assert out["ts"] == "2026-12-17T10:00:00"
        assert out["readonly"] is True
        assert "okx_public" in out["source"]
        assert "只读参考" in out["note"]
        assert out["stale"] is False and out["errors"] == []
        rows = out["rows"]
        assert [r["symbol"] for r in rows] == [
            "BBB-USDT-SWAP", "AAA-USDT-SWAP", "CCC-USDT-SWAP"]
        assert [r["rank"] for r in rows] == [1, 2, 3]
        assert rows[0]["change_24h_pct"] == pytest.approx(20.0, abs=1e-6)
        assert rows[1]["change_24h_pct"] == pytest.approx(10.0, abs=1e-6)
        assert rows[2]["change_24h_pct"] == pytest.approx(5.0, abs=1e-6)
        for key in ("rank", "symbol", "base", "last", "open_24h", "high_24h",
                    "low_24h", "change_24h_pct", "turnover_24h", "spread_bp",
                    "liquidity_tier", "in_candidate_pool", "is_focus"):
            assert key in rows[0]
        assert out["summary"]["total_tickers"] == 3
        assert out["summary"]["eligible"] == 3
        assert out["summary"]["up"] == 3
        assert out["summary"]["down"] == 0
        assert out["summary"]["returned"] == 3
        assert out["filters"]["inst_suffix"] == "-USDT-SWAP"
        assert out["params"]["sort"] == "change_24h_pct_desc"

    def test_tie_break_turnover_then_symbol(self):
        from services.swap_gainers import build_gainers_reference
        tickers = [
            _ticker("ZZZ-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=400_000.0),
            _ticker("MMM-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=400_000.0),
            _ticker("AAA-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=400_000.0),
            _ticker("BIG-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=900_000.0),
        ]
        rows = build_gainers_reference(tickers, [])["rows"]
        assert [r["symbol"] for r in rows] == [
            "BIG-USDT-SWAP", "AAA-USDT-SWAP", "MMM-USDT-SWAP", "ZZZ-USDT-SWAP"]

    def test_top_n_limit(self):
        from services.swap_gainers import build_gainers_reference
        tickers = [
            _ticker("A-USDT-SWAP", last=110.0, open24=100.0),
            _ticker("B-USDT-SWAP", last=120.0, open24=100.0),
            _ticker("C-USDT-SWAP", last=130.0, open24=100.0),
        ]
        out = build_gainers_reference(tickers, [], top_n=2)
        assert [r["symbol"] for r in out["rows"]] == ["C-USDT-SWAP", "B-USDT-SWAP"]
        assert out["summary"]["eligible"] == 3
        assert out["summary"]["returned"] == 2
        assert out["params"]["top_n"] == 2

    def test_filter_rules_keep_valid_only(self):
        from services.swap_gainers import build_gainers_reference
        tickers = [
            _ticker("GOOD-USDT-SWAP", last=110.0, open24=100.0),           # 唯一合格
            _ticker("NOINST-USDT-SWAP", last=110.0, open24=100.0),         # 无 instrument 记录视为 live
            _ticker("NONUSDT-USDC-SWAP", last=110.0, open24=100.0),
            _ticker("HALT-USDT-SWAP", last=110.0, open24=100.0),
            _ticker("ZERO-USDT-SWAP", last=0.0, open24=100.0),
            _ticker("NOOPEN-USDT-SWAP", last=110.0, open24=0.0),
            _ticker("XED-USDT-SWAP", last=100.0, open24=90.0, bid=101.0, ask=99.0),
            _ticker("WIDE-USDT-SWAP", last=110.0, open24=100.0, bid=90.0, ask=110.0),
            _ticker("TINY-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=1_000.0),
        ]
        instruments = [
            _inst("GOOD-USDT-SWAP"),
            _inst("NONUSDT-USDC-SWAP"),
            _inst("HALT-USDT-SWAP", state="suspend"),
            _inst("ZERO-USDT-SWAP"), _inst("NOOPEN-USDT-SWAP"),
            _inst("XED-USDT-SWAP"), _inst("WIDE-USDT-SWAP"), _inst("TINY-USDT-SWAP"),
        ]
        out = build_gainers_reference(tickers, instruments)
        syms = {r["symbol"] for r in out["rows"]}
        assert syms == {"GOOD-USDT-SWAP", "NOINST-USDT-SWAP"}
        assert out["summary"]["total_tickers"] == 9
        assert out["summary"]["eligible"] == 2
        # 无 instrument 记录：state 缺失默认 live（与 select_universe 一致）
        assert all(r["symbol"] != "HALT-USDT-SWAP" for r in out["rows"])

    def test_turnover_fallback_chain(self):
        from services.swap_gainers import build_gainers_reference
        a = _ticker("A-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=0.0,
                    turnover_24h="8000000")
        b = _ticker("B-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=200_000.0)
        b["turnover_24h"] = ""
        c = _ticker("C-USDT-SWAP", last=110.0, open24=100.0, vol_ccy=0.0)
        c["vol24h"] = "100000"
        out = build_gainers_reference([a, b, c], [])
        by = {r["symbol"]: r for r in out["rows"]}
        assert by["A-USDT-SWAP"]["turnover_24h"] == 8_000_000
        assert by["B-USDT-SWAP"]["turnover_24h"] == pytest.approx(22_000_000, abs=1)
        assert by["C-USDT-SWAP"]["turnover_24h"] == pytest.approx(11_000_000, abs=1)

    def test_duplicate_symbol_last_wins(self):
        from services.swap_gainers import build_gainers_reference
        tickers = [
            _ticker("A-USDT-SWAP", last=110.0, open24=100.0),
            _ticker("A-USDT-SWAP", last=130.0, open24=100.0),
        ]
        out = build_gainers_reference(tickers, [])
        assert len(out["rows"]) == 1
        assert out["rows"][0]["change_24h_pct"] == pytest.approx(30.0, abs=1e-6)
        assert out["summary"]["total_tickers"] == 1

    def test_positive_only_false_includes_negative(self):
        from services.swap_gainers import build_gainers_reference
        tickers = [
            _ticker("UP-USDT-SWAP", last=110.0, open24=100.0),
            _ticker("DOWN-USDT-SWAP", last=80.0, open24=100.0),
            _ticker("FLAT-USDT-SWAP", last=100.0, open24=100.0),
        ]
        pos = build_gainers_reference(tickers, [])
        assert [r["symbol"] for r in pos["rows"]] == ["UP-USDT-SWAP"]
        assert pos["summary"]["up"] == 1
        assert pos["summary"]["down"] == 1
        assert pos["summary"]["flat"] == 1
        allr = build_gainers_reference(tickers, [], positive_only=False)
        assert [r["symbol"] for r in allr["rows"]] == [
            "UP-USDT-SWAP", "FLAT-USDT-SWAP", "DOWN-USDT-SWAP"]
        assert allr["rows"][-1]["change_24h_pct"] == pytest.approx(-20.0, abs=1e-6)

    def test_focus_reference_and_flags(self):
        from services.swap_gainers import build_focus_reference, build_gainers_reference
        out = build_gainers_reference(
            [_ticker("XRP-USDT-SWAP", last=110.0, open24=100.0),
             _ticker("SUI-USDT-SWAP", last=120.0, open24=100.0),
             _ticker("BTC-USDT-SWAP", last=105.0, open24=100.0)],
            [], focus_cfg=FOCUS_CFG)
        fr = out["focus_reference"]
        assert fr["enabled"] is True
        assert fr["focus_symbol"] == "XRP"
        assert fr["candidate_pool_mode"] is True
        assert fr["candidate_pool"] == ["XRP", "SUI", "ARB"]
        assert fr["single_position"] is True
        assert "只读" in fr["note"]
        by = {r["base"]: r for r in out["rows"]}
        assert by["XRP"]["in_candidate_pool"] is True and by["XRP"]["is_focus"] is True
        assert by["SUI"]["in_candidate_pool"] is True and by["SUI"]["is_focus"] is False
        assert by["BTC"]["in_candidate_pool"] is False and by["BTC"]["is_focus"] is False
        # 安全输入：None / 字符串 pool
        assert build_focus_reference(None)["candidate_pool"] == []
        assert build_focus_reference(None)["focus_symbol"] == ""
        assert build_focus_reference({"candidate_pool": "xrp"})["candidate_pool"] == ["XRP"]

    def test_malformed_inputs_fail_safe(self):
        from services.swap_gainers import build_gainers_reference
        for bad in (None, "oops", 123, [None, "x", 5], {"instId": "X"}):
            out = build_gainers_reference(bad, None)
            assert out["rows"] == []
            assert out["stale"] is True
            assert out["errors"]
        nanrow = {"instId": "NAN-USDT-SWAP", "last": "nan", "open24h": "100",
                  "bidPx": "99", "askPx": "101", "volCcy24h": "200000"}
        infrow = {"instId": "INF-USDT-SWAP", "last": "inf", "open24h": "100",
                  "bidPx": "99", "askPx": "101", "volCcy24h": "200000"}
        ok = build_gainers_reference([nanrow, infrow], "not-a-list")
        assert ok["rows"] == []
        # 行情拉取成功但行值无效：过滤为空榜，不伪造上游错误
        assert ok["stale"] is False
        assert ok["summary"]["eligible"] == 0

    def test_degraded_gainers_and_error_param(self):
        from services.swap_gainers import build_gainers_reference, degraded_gainers
        d = degraded_gainers(error="market_data:boom", ts="t0", focus_cfg=FOCUS_CFG)
        assert d["stale"] is True and d["rows"] == []
        assert d["errors"] == ["market_data:boom"]
        assert d["ts"] == "t0"
        assert d["focus_reference"]["focus_symbol"] == "XRP"
        assert d["params"]["positive_only"] is True
        d2 = degraded_gainers()
        assert d2["stale"] is True and d2["errors"]
        e = build_gainers_reference(
            [_ticker("A-USDT-SWAP", last=110.0, open24=100.0)], [],
            error="market_data:upstream")
        assert e["stale"] is True and "market_data:upstream" in e["errors"]

    def test_liquidity_tier_moved_and_consistent(self):
        from services.swap_gainers import liquidity_tier
        from services.market_trend_scanner import liquidity_tier as scanner_lt
        assert scanner_lt is liquidity_tier
        assert liquidity_tier(20_000_000, 5) == "A"
        assert liquidity_tier(50_000_000, 2) == "A"
        assert liquidity_tier(5_000_000, 15) == "B"
        assert liquidity_tier(8_000_000, 12) == "B"
        assert liquidity_tier(5_100_000, 19) == "C"
        assert liquidity_tier(19_000_000, 19) == "C"


# ─────────────────────── 趋势扫描同轮接入 ───────────────────────

def _mk_klines(prices, start_ts=1_700_000_000, step=3600):
    rows = []
    for i, p in enumerate(prices):
        ts = start_ts + i * step
        rows.append([str(ts), str(p * 0.999), str(p * 1.002), str(p * 0.998), str(p),
                     "100", "100", "100", "1"])
    return list(reversed(rows))


def _rising(n=240, base=100.0, step=0.004):
    return [base * (1 + step) ** i for i in range(n)]


class FakeOkxClient:
    def __init__(self, tickers, instruments, klines=None, fail_tickers=False):
        self.tickers = tickers
        self.instruments = instruments
        self.klines = klines or {}
        self.fail_tickers = fail_tickers
        self.ticker_calls = 0
        self.instrument_calls = 0
        self.kline_calls = 0

    async def get_swap_tickers_async(self):
        self.ticker_calls += 1
        if self.fail_tickers:
            raise RuntimeError("market down")
        return self.tickers

    async def get_swap_instruments_async(self):
        self.instrument_calls += 1
        return self.instruments

    async def get_kline_async(self, symbol, interval, limit=100):
        self.kline_calls += 1
        return self.klines.get((symbol, interval), [])


def _mk_market(specs):
    """specs: [(base, last, open24, vol_ccy)] → tickers/instruments/klines。"""
    tickers, instruments, klines = [], [], {}
    for base, last, open24, vol_ccy in specs:
        sym = f"{base}-USDT-SWAP"
        tickers.append(_ticker(sym, last=last, open24=open24, vol_ccy=vol_ccy))
        instruments.append(_inst(sym))
        klines[(sym, "1H")] = _mk_klines(_rising())
        klines[(sym, "4H")] = _mk_klines(_rising(120))
    return tickers, instruments, klines


class TestScannerIntegration:
    def test_snapshot_contains_gainers_and_reuses_market_data(self, tmp_path):
        from services.market_trend_scanner import MarketTrendScanner
        tickers, instruments, klines = _mk_market([
            ("XRP", 110.0, 100.0, 1_000_000.0),
            ("SUI", 120.0, 100.0, 1_000_000.0),
            ("BTC", 105.0, 100.0, 1_000_000.0),
        ])
        client = FakeOkxClient(tickers, instruments, klines)
        snap_path = tmp_path / "trend_scan_snapshot.json"
        scanner = MarketTrendScanner(
            {"trend_scan": {"enabled": True, "top_n": 24},
             "focused_allocation": FOCUS_CFG},
            client, snapshot_path=str(snap_path))
        snap = asyncio.run(scanner.scan_once())
        # 复用同轮已拉取的 tickers/instruments：零额外 API
        assert client.ticker_calls == 1
        assert client.instrument_calls == 1
        assert len(snap["rows"]) == 3
        g = snap["gainers"]
        assert isinstance(g, dict)
        assert g["readonly"] is True and g["stale"] is False
        assert g["ts"] == snap["ts"]
        assert [r["base"] for r in g["rows"]] == ["SUI", "XRP", "BTC"]
        by = {r["base"]: r for r in g["rows"]}
        assert by["SUI"]["in_candidate_pool"] is True and by["SUI"]["is_focus"] is False
        assert by["XRP"]["is_focus"] is True and by["XRP"]["in_candidate_pool"] is True
        assert by["BTC"]["in_candidate_pool"] is False and by["BTC"]["is_focus"] is False
        assert g["summary"]["eligible"] == 3
        assert g["focus_reference"]["candidate_pool"] == ["XRP", "SUI", "ARB"]
        on_disk = json.loads(snap_path.read_text(encoding="utf-8"))
        assert on_disk["gainers"]["rows"][0]["base"] == "SUI"
        assert on_disk["gainers"]["ts"] == on_disk["ts"]
        assert len(on_disk["rows"]) == 3

    def test_gainers_config_overrides(self, tmp_path):
        from services.market_trend_scanner import MarketTrendScanner
        tickers, instruments, klines = _mk_market([
            ("TOP", 130.0, 100.0, 1_000_000.0),   # turnover=130M 合格
            ("MID", 120.0, 100.0, 1_000.0),        # turnover=120K 低于下限
        ])
        client = FakeOkxClient(tickers, instruments, klines)
        scanner = MarketTrendScanner(
            {"trend_scan": {"enabled": True, "top_n": 24,
                            "gainers_top_n": 1,
                            "gainers_min_turnover_usdt": 5_000_000,
                            "gainers_max_spread_bp": 10}},
            client, snapshot_path=str(tmp_path / "s.json"))
        snap = asyncio.run(scanner.scan_once())
        g = snap["gainers"]
        assert g["params"]["top_n"] == 1
        assert g["params"]["min_turnover_usdt"] == 5_000_000
        assert g["params"]["max_spread_bp"] == 10
        assert [r["base"] for r in g["rows"]] == ["TOP"]
        assert g["summary"]["eligible"] == 1
        assert g["summary"]["returned"] == 1

    def test_market_data_failure_marks_gainers_degraded(self, tmp_path):
        from services.market_trend_scanner import MarketTrendScanner
        client = FakeOkxClient([], [], {}, fail_tickers=True)
        snap_path = tmp_path / "s.json"
        scanner = MarketTrendScanner({"trend_scan": {"enabled": True}},
                                     client, snapshot_path=str(snap_path))
        snap = asyncio.run(scanner.scan_once())
        assert snap["stale"] is True
        assert snap["errors"][0].startswith("market_data:")
        g = snap["gainers"]
        assert g["stale"] is True and g["rows"] == []
        assert g["errors"][0].startswith("market_data:")
        on_disk = json.loads(snap_path.read_text(encoding="utf-8"))
        assert on_disk["gainers"]["stale"] is True
        assert on_disk["gainers"]["rows"] == []

    def test_empty_tickers_marks_gainers_degraded(self, tmp_path):
        from services.market_trend_scanner import MarketTrendScanner
        client = FakeOkxClient([], [])
        snap_path = tmp_path / "s.json"
        scanner = MarketTrendScanner({"trend_scan": {"enabled": True}},
                                     client, snapshot_path=str(snap_path))
        snap = asyncio.run(scanner.scan_once())
        assert snap["gainers"]["stale"] is True
        assert snap["gainers"]["errors"] == ["market_data:empty_tickers"]
        assert snap_path.exists()

    def test_gainers_builder_exception_isolated(self, tmp_path, monkeypatch):
        import services.market_trend_scanner as scanner_mod
        from services.market_trend_scanner import MarketTrendScanner

        def _boom(*_a, **_kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(scanner_mod, "build_gainers_reference", _boom)
        tickers, instruments, klines = _mk_market([
            ("XRP", 110.0, 100.0, 1_000_000.0),
            ("SUI", 120.0, 100.0, 1_000_000.0),
        ])
        client = FakeOkxClient(tickers, instruments, klines)
        snap_path = tmp_path / "s.json"
        scanner = MarketTrendScanner(
            {"trend_scan": {"enabled": True, "top_n": 24},
             "focused_allocation": FOCUS_CFG},
            client, snapshot_path=str(snap_path))
        snap = asyncio.run(scanner.scan_once())
        # 趋势扫描不受榜单计算异常影响
        assert len(snap["rows"]) == 2
        assert all(not r["stale"] for r in snap["rows"])
        g = snap["gainers"]
        assert g["stale"] is True and g["rows"] == []
        assert any("gainers:boom" in e for e in g["errors"])
        assert g["focus_reference"]["focus_symbol"] == "XRP"
        on_disk = json.loads(snap_path.read_text(encoding="utf-8"))
        assert on_disk["gainers"]["stale"] is True
        assert len(on_disk["rows"]) == 2


# ─────────────────────── 只读路由 ───────────────────────

class TestGainersRoutes:
    def _app(self):
        from flask import Flask
        import dashboard.trend_scan_routes as mod
        app = Flask(__name__)
        mod.register_routes(app)
        return app, mod

    def test_routes_get_only_include_gainers(self):
        app, _mod = self._app()
        rules = [r for r in app.url_map.iter_rules()
                 if r.endpoint.startswith("trend_scan")]
        assert rules
        for r in rules:
            assert r.methods <= {"GET", "HEAD", "OPTIONS"}
        paths = {str(r.rule) for r in rules}
        assert "/api/trend/scan" in paths
        assert "/api/trend/gainers" in paths
        endpoints = {r.endpoint for r in rules}
        assert "trend_scan_current" in endpoints
        assert "trend_scan_gainers" in endpoints

    def test_gainers_route_available(self, tmp_path, monkeypatch):
        _, mod = self._app()
        snap_path = tmp_path / "snap.json"
        gainers = {"schema_version": 1, "ts": "t1", "stale": False,
                   "rows": [{"rank": 1, "base": "XRP", "change_24h_pct": 5.0}],
                   "summary": {"returned": 1}}
        snap_path.write_text(json.dumps({"ts": "t1", "rows": [], "gainers": gainers}),
                             encoding="utf-8")
        monkeypatch.setattr(mod, "_snapshot_path", lambda: str(snap_path))
        app, _ = self._app()
        resp = app.test_client().get("/api/trend/gainers")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["available"] is True
        assert body["gainers"] == gainers
        assert body["snapshot_ts"] == "t1"
        assert body["path"] == str(snap_path)
        # 既有 /api/trend/scan 响应结构保持不变
        resp2 = app.test_client().get("/api/trend/scan")
        assert resp2.status_code == 200
        b2 = resp2.get_json()
        assert b2["available"] is True and "snapshot" in b2
        assert b2["snapshot"]["ts"] == "t1"

    def test_gainers_route_legacy_snapshot(self, tmp_path, monkeypatch):
        _, mod = self._app()
        snap_path = tmp_path / "old.json"
        snap_path.write_text(json.dumps({"ts": "t-old", "rows": [{"symbol": "X"}]}),
                             encoding="utf-8")
        monkeypatch.setattr(mod, "_snapshot_path", lambda: str(snap_path))
        app, _ = self._app()
        body = app.test_client().get("/api/trend/gainers").get_json()
        assert body["available"] is False
        assert body["reason"] == "gainers_not_available"
        assert body["snapshot_ts"] == "t-old"
        assert body["path"] == str(snap_path)

    def test_gainers_route_missing_unreadable_and_nondict(self, tmp_path, monkeypatch):
        _, mod = self._app()
        monkeypatch.setattr(mod, "_snapshot_path", lambda: str(tmp_path / "nope.json"))
        app, _ = self._app()
        b = app.test_client().get("/api/trend/gainers").get_json()
        assert b["available"] is False and b["reason"] == "snapshot_not_found"

        bad = tmp_path / "bad.json"
        bad.write_text("{not-json", encoding="utf-8")
        monkeypatch.setattr(mod, "_snapshot_path", lambda: str(bad))
        b2 = app.test_client().get("/api/trend/gainers").get_json()
        assert b2["available"] is False and b2["reason"] == "snapshot_unreadable"

        arr = tmp_path / "arr.json"
        arr.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(mod, "_snapshot_path", lambda: str(arr))
        b3 = app.test_client().get("/api/trend/gainers").get_json()
        assert b3["available"] is False and b3["reason"] == "gainers_not_available"
        assert b3["snapshot_ts"] is None

    def test_gainers_route_rejects_writes(self, tmp_path, monkeypatch):
        _, mod = self._app()
        monkeypatch.setattr(mod, "_snapshot_path", lambda: str(tmp_path / "s.json"))
        app, _ = self._app()
        client = app.test_client()
        for method in ("post", "put", "delete", "patch"):
            resp = getattr(client, method)("/api/trend/gainers")
            assert resp.status_code == 405


# ─────────────────────── 只读证明与看板接线 ───────────────────────

class TestReadOnlyAndWiring:
    def test_sources_have_no_trading_verbs_or_trading_deps(self):
        root = Path(__file__).resolve().parents[2]
        for rel in ("services/swap_gainers.py",
                    "services/market_trend_scanner.py",
                    "dashboard/trend_scan_routes.py"):
            src = (root / rel).read_text(encoding="utf-8")
            for verb in ("place_order", "cancel_order", "transfer(", "withdraw("):
                assert verb not in src, f"{rel} must stay read-only (found {verb})"
        gsrc = (root / "services/swap_gainers.py").read_text(encoding="utf-8")
        for dep in ("capital_adaptive_allocator", "order_executor", "CandidatePool",
                    "create_order", "trade_executor"):
            assert dep not in gsrc, f"swap_gainers must not depend on {dep}"

    def test_dashboard_html_gainers_wiring(self):
        root = Path(__file__).resolve().parents[2]
        html = (root / "static" / "dashboard_v2.html").read_text(encoding="utf-8")
        for token in (
            "/api/trend/gainers", "/api/trend/scan",
            "loadGainersTab", "renderGainersTab", "renderGainersTable",
            "gainersCache", 'id="gainersTable"', 'id="gainersBadge"',
            'id="gainersSummary"', 'id="gainersFilter"',
            'value="pool"', 'value="tierA"',
            "in_candidate_pool", "is_focus", "focus_reference",
            "gainers_not_available", "涨幅榜接口尚未加载",
            "不参与聚焦分配、候选池判定与下单",
        ):
            assert token in html, f"dashboard_v2.html missing wiring token: {token}"
        # 进入趋势页签时同时加载涨幅榜
        assert "loadTrendTab(force) {\n    loadGainersTab(force);" in html
