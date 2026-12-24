"""r234: keep the private-auth breaker quiet and make degraded risk state honest.

Live 2026-12-24 09:09–10:01: the r233b latch was open and stopped real signed
HTTP calls (10,082 skips, only 25 key rotations), yet callers still emitted
~10,900 ERROR copies of the structured auth_circuit_open result per hour.
The same window showed risk_gate_status.trading_paused=false while
risk_status.is_paused=true, because the exporter looked for a get_status()
method GlobalRiskControl did not have.  These tests pin the r234 fixes.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger

import core.okx_client as oc
from core.okx_client import OKXClient
from kernel import ip_rejection_recovery as ip_recovery
from kernel.auth_noise_filter import is_repeated_auth_circuit_error, keep_record_without_auth_circuit_noise
from kernel.ip_rejection_recovery import AUTH_GATE_SUMMARY_SEC, IpRejectionLedger, IpRejectionRecoveryMixin


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, sec):
        self.t += sec


class _Log:
    def __init__(self):
        self.warning_lines = []
        self.critical_lines = []
        self.info_lines = []

    def warning(self, message):
        self.warning_lines.append(str(message))

    def critical(self, message):
        self.critical_lines.append(str(message))

    def info(self, message):
        self.info_lines.append(str(message))


def _ledger(pool=3):
    clock = _Clock()
    rotations = []
    log = _Log()
    ledger = IpRejectionLedger(lambda: pool, lambda: rotations.append(1), log, clock)
    return ledger, clock, rotations, log


def _trip(ledger):
    for i in range(3):
        ledger.note("203.0.113.7", "/api/v5/account/balance", f"KEY-{i}")


def test_gate_summary_log_is_rate_limited_without_dropping_requests():
    ledger, clock, _, _ = _ledger()
    _trip(ledger)
    outcomes = [ledger.consume_gate_log() for _ in range(100)]
    assert outcomes[0] == (True, 0)
    assert all(not should_log for should_log, _ in outcomes[1:])
    clock.advance(AUTH_GATE_SUMMARY_SEC - 0.1)
    assert ledger.consume_gate_log() == (False, 0)
    clock.advance(0.2)
    should_log, suppressed = ledger.consume_gate_log()
    assert should_log is True
    assert suppressed == 100, "汇总行须给出上次落盘后真实被压下的短路次数"

    ledger.note_success("/api/v5/account/balance")
    assert ledger.is_blocked() is False
    assert ledger.consume_gate_log() == (True, 0), "恢复后下一故障窗的首条汇总应立即输出"


def test_mixin_uses_throttled_warning_and_still_returns_structured_circuit(monkeypatch):
    ledger, clock, _, _ = _ledger()
    _trip(ledger)
    warnings = []
    monkeypatch.setattr(ip_recovery.logger, "warning", lambda msg: warnings.append(str(msg)))

    class _Host(IpRejectionRecoveryMixin):
        pass

    host = _Host()
    host._ip_ledger = ledger
    for _ in range(25):
        result = host._auth_gate_blocked_response("/api/v5/account/balance")
        assert result["code"] == "auth_circuit_open"
    assert len(warnings) == 1
    assert "suppressed_since_last=0" in warnings[0]
    assert host.private_auth_blocked is True
    clock.advance(AUTH_GATE_SUMMARY_SEC + 1.0)
    host._auth_gate_blocked_response("/api/v5/account/positions")
    assert len(warnings) == 2
    assert "suppressed_since_last=24" in warnings[1]


def _rec(level, message):
    return {"level": SimpleNamespace(name=level), "message": message}


def test_auth_noise_filter_only_drops_error_records_with_structured_code():
    message = "Failed to get positions: {'code': 'auth_circuit_open', 'data': {}, 'msg': '...'}"
    assert is_repeated_auth_circuit_error(_rec("ERROR", message)) is True
    assert keep_record_without_auth_circuit_noise(_rec("ERROR", message)) is False
    for level in ("WARNING", "CRITICAL", "INFO", "DEBUG"):
        assert is_repeated_auth_circuit_error(_rec(level, message)) is False
    assert is_repeated_auth_circuit_error(_rec("ERROR", "real exchange error HTTP 50110")) is False
    assert keep_record_without_auth_circuit_noise(_rec("ERROR", "okx_api_down")) is True
    assert is_repeated_auth_circuit_error(_rec("ERROR", "breaker open: OKX-auth-circuit")) is False
    assert is_repeated_auth_circuit_error({"level": "error", "message": message}) is True


def test_main_logging_attaches_auth_noise_filter_to_all_engine_sinks():
    src = (Path(__file__).resolve().parents[2] / "main.py").read_text(encoding="utf-8")
    assert src.count("filter=_keep_log") == 3, "stderr + trading + error 三个 sink 必须同过滤"


def test_loguru_sink_filter_drops_circuit_error_but_keeps_real_error():
    captured = []
    sink = logger.add(lambda m: captured.append((m.record["level"].name, m.record["message"])),
                      level="WARNING", format="{message}", filter=keep_record_without_auth_circuit_noise)
    try:
        logger.error("caller saw 'code': 'auth_circuit_open' from local breaker")
        logger.error("real exchange failure: HTTP 50110")
        logger.warning("caller warning with auth_circuit_open must not be dropped")
    finally:
        logger.remove(sink)
    assert [m for _, m in captured] == [
        "real exchange failure: HTTP 50110",
        "caller warning with auth_circuit_open must not be dropped",
    ]


def _cfg():
    keys = [{"api_key": "AK0placeholderkeymaterialforr234test0",
             "secret_key": "SK0placeholderkeymaterialforr234test0",
             "passphrase": "phr0placeholder"}]
    return {
        "okx": {
            "api_key": keys[0]["api_key"], "secret_key": keys[0]["secret_key"],
            "passphrase": keys[0]["passphrase"], "api_keys": [dict(k) for k in keys],
            "is_testnet": True, "proxy": "http://127.0.0.1:1",
            "proxy_list": ["http://127.0.0.1:1"],
            "rest_url": "https://www.okx.com",
            "websocket_url": "wss://ws.okx.com:8443/ws/v5/public",
            "websocket_private_url": "wss://ws.okx.com:8443/ws/v5/private",
        },
        "trading": {"total_capital": 100.0},
    }


def test_positions_async_circuit_is_not_counted_as_network_failure(monkeypatch):
    client = OKXClient(_cfg())
    calls = []

    async def fake_request(method, path, body="", bypass_circuit=False):
        calls.append((method, path))
        return {"code": "auth_circuit_open", "data": {},
                "msg": "private API auth circuit open; retry after cooldown"}

    async def no_sleep(_seconds):
        raise AssertionError("本地门闩短路不应退避重试")

    monkeypatch.setattr(client, "_async_make_request", fake_request)
    monkeypatch.setattr(oc.asyncio, "sleep", no_sleep)
    captured = []
    sink = logger.add(lambda m: captured.append((m.record["level"].name, m.record["message"])), level="WARNING")
    try:
        result = asyncio.run(client.get_positions_async())
    finally:
        logger.remove(sink)
    assert result == []
    assert calls == [("GET", "/api/v5/account/positions")], "仅一次短路调用，不重复三次"
    assert client._network_fail_count == 0
    assert client._network_healthy is True
    assert not [x for x in captured if "get_positions" in x[1] or "Network degraded" in x[1]]


def test_account_manager_does_not_repeat_none_warning_while_auth_latch_is_open(monkeypatch):
    from core.account_manager import AccountManager

    class _Client:
        private_auth_blocked = True

        @staticmethod
        def get_account_info():
            return None

    am = object.__new__(AccountManager)
    am.okx_client = _Client()
    warnings = []
    monkeypatch.setattr("core.account_manager.logger.warning", lambda msg: warnings.append(str(msg)))
    assert am.get_account_info() is None
    assert warnings == []

    am.okx_client.private_auth_blocked = False
    assert am.get_account_info() is None
    assert warnings == ["Account info query returned None (empty response)"]


def test_real_global_risk_get_status_drives_risk_gate_export_to_paused():
    from orchestration.scheduler._monitoring import build_risk_gate_export
    from risk.global_risk import GlobalRiskControl

    gr = object.__new__(GlobalRiskControl)
    gr._is_paused = True
    gr._pause_reason = "Equity baseline unavailable; trading remains paused"
    gr._pause_time = datetime(2026, 12, 24, 9, 3, 44)
    gr._equity_initialized = False
    status = gr.get_status()
    assert status["is_paused"] is True
    assert status["pause_reason"] == gr._pause_reason
    assert status["pause_owner"] == "engine:equity_baseline"
    assert status["pause_time"] == "2026-12-24T09:03:44"
    out = build_risk_gate_export({}, status, now=datetime(2026, 12, 24, 10, 15))
    assert out["trading_paused"] is True, "真实 GlobalRiskControl 的暂停态必须并入单源导出"
    assert out["pause_source"] == "global"
    assert out["global"]["is_paused"] is True
    assert out["global"]["pause_reason"] == gr._pause_reason


def test_health_semantics_degrade_on_pause_kill_or_unknown_state():
    from dashboard.trading_health_view import derive_trading_health

    gate = {
        "trading_paused": True, "pause_source": "global",
        "global": {"is_paused": True, "pause_reason": "Equity baseline unavailable; trading remains paused"},
        "l4": {"trading_paused": False}, "l5": {"emergency_triggered": False},
        "last_update": "2026-12-24T10:15:00",
    }
    paused = derive_trading_health(gate, {"enabled": True})
    assert paused == {
        "trading_ready": False, "trading_paused": True, "pause_source": "global",
        "pause_reason": "Equity baseline unavailable; trading remains paused",
        "kill_switch_enabled": True, "risk_state_updated_at": "2026-12-24T10:15:00",
    }
    ok = derive_trading_health(
        {"trading_paused": False, "pause_source": "none", "global": {"is_paused": False},
         "l4": {"trading_paused": False}, "l5": {"emergency_triggered": False}, "last_update": "t"},
        {"enabled": False})
    assert ok["trading_ready"] is True and ok["trading_paused"] is False
    assert ok["pause_source"] == "none" and ok["kill_switch_enabled"] is False
    assert derive_trading_health(gate, {"enabled": True})["trading_ready"] is False
    assert derive_trading_health(gate, {"enabled": False})["trading_ready"] is False
    assert derive_trading_health(gate, None)["trading_ready"] is False
    missing = derive_trading_health(None, {"enabled": False})
    assert missing["trading_ready"] is False, "风险门快照缺失不得伪装为可交易"
    assert missing["trading_paused"] is None and missing["pause_source"] == "missing"
    assert derive_trading_health(None, None)["kill_switch_enabled"] is None


def test_assess_trading_health_reads_snapshots_and_fails_visible_when_missing(tmp_path):
    import json
    from dashboard.trading_health_view import assess_trading_health

    assert assess_trading_health(str(tmp_path))["trading_ready"] is False
    (tmp_path / "risk_gate_status.json").write_text(json.dumps({
        "trading_paused": True, "pause_source": "global",
        "global": {"is_paused": True, "pause_reason": "Equity baseline unavailable; trading remains paused"},
        "l4": {"trading_paused": False}, "l5": {"emergency_triggered": False}, "last_update": "t0",
    }), encoding="utf-8")
    (tmp_path / "kill_switch_state.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    out = assess_trading_health(str(tmp_path))
    assert out["trading_ready"] is False
    assert out["trading_paused"] is True and out["kill_switch_enabled"] is True
    assert out["pause_source"] == "global" and out["pause_reason"].startswith("Equity baseline unavailable")
