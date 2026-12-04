"""带单持仓分析只读 API 与看板静态接缝。"""
import sys
from pathlib import Path
from types import SimpleNamespace

from flask import Flask

from dashboard import copy_analysis_routes as routes
from dashboard.copy_analysis_routes import register_analysis_routes


class _Service:
    def __init__(self):
        self.latest_calls = 0
        self.evidence_calls = []

    def latest(self):
        self.latest_calls += 1
        return {"ok": True, "available": True, "mode": "shadow",
                "symbols": {"BTC-USDT-SWAP": {"direction": "long"}}}

    def evidence_for(self, symbol, direction, as_of=None):
        self.evidence_calls.append((symbol, direction, as_of))
        return {"schema": "copy_position.v1", "symbol": symbol,
                "requested_direction": direction, "direction": "neutral", "as_of": as_of}


def _client(monkeypatch):
    service = _Service()
    monkeypatch.setattr("dashboard.copy_analysis_routes._ANALYSIS", service)
    app = Flask(__name__)
    register_analysis_routes(app)
    return app.test_client(), service


def test_latest_and_pit_evidence_are_get_only_and_do_not_refresh(monkeypatch):
    client, service = _client(monkeypatch)

    latest = client.get("/api/copy/analysis/latest?refresh=1")
    assert latest.status_code == 200
    assert latest.get_json()["available"] is True
    assert service.latest_calls == 1
    assert client.post("/api/copy/analysis/latest").status_code == 405

    evidence = client.get(
        "/api/copy/analysis/evidence?symbol=btc-usdt-swap&direction=buy&as_of=2000000000")
    assert evidence.status_code == 200
    assert evidence.get_json()["schema"] == "copy_position.v1"
    assert service.evidence_calls == [("BTC-USDT-SWAP", "buy", "2000000000")]
    assert client.post("/api/copy/analysis/evidence").status_code == 405


def test_evidence_validates_required_symbol_and_direction(monkeypatch):
    client, service = _client(monkeypatch)
    assert client.get("/api/copy/analysis/evidence?direction=long").status_code == 400
    assert client.get("/api/copy/analysis/evidence?symbol=BTC-USDT-SWAP&direction=neutral").status_code == 400
    assert service.evidence_calls == []


def test_dashboard_panel_is_explicitly_read_only_and_wired_to_latest():
    html = (Path(__file__).parents[2] / "static" / "dashboard_v2.html").read_text(encoding="utf-8")
    assert html.count('id="copyAnalysisStats"') == 1
    assert html.count('id="copyAnalysisSymbols"') == 1
    assert "只读辅助，不自动跟单" in html
    assert "fetchAPI('/api/copy/analysis/latest')" in html
    assert "/api/copy/analysis/refresh" not in html


def test_standalone_reader_reloads_snapshot_instead_of_caching_stale_memory(monkeypatch):
    readers = [object(), object()]
    monkeypatch.setattr(routes, "_ANALYSIS", None)
    monkeypatch.setattr(routes, "_build_analysis", lambda: readers.pop(0))
    monkeypatch.setitem(sys.modules, "dashboard_api", SimpleNamespace(
        _get_scheduler_attr=lambda name: None))

    first = routes._analysis()
    second = routes._analysis()

    assert first is not second
    assert readers == []
