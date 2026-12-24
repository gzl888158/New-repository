"""r233: shared private-auth circuit after every API key was rejected at one exit.

Live 2026-12-23 19:54 → 2026-12-24 00:42: all 7 keys rejected 50110 at the
same egress for >4.8h.  Every REST request kept rotating the pool and the
private WS reset its retry counter before login, so the engine produced
thousands of 401 lines, competed with public market data and kept timing out.
The breaker is local to signed paths: public market endpoints must stay live.
"""
from __future__ import annotations

import json
import time

import pytest

import core.okx_client as oc
from core.okx_client import OKXClient
from kernel.ip_rejection_recovery import IpRejectionLedger

KEYS = [{"api_key": f"AK{i}PlAcEhOlDeRkEyMaTeRiAl{i:02d}",
         "secret_key": f"SK{i}PlAcEhOlDeRqUqUqUqUq{i:02d}",
         "passphrase": f"phr{i}placeholder"} for i in range(3)]
WHITELIST_MSG = ("Your IP 203.0.113.7 is not included in your API key's "
                 "okx_api_key IP whitelist.")
REJECT_50110 = {"code": "50110", "msg": WHITELIST_MSG, "data": []}
OK_BODY = {"code": "0", "data": [{"totalEq": "29.16"}]}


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


def _trip(ledger, keys=("SECRET-API-KEY-0", "SECRET-API-KEY-1", "SECRET-API-KEY-2"),
          ip="203.0.113.7"):
    for key in keys:
        ledger.note(ip, "/api/v5/account/balance", key)


def test_all_keys_open_private_only_circuit_and_keep_public_live():
    ledger, clock, rotations, log = _ledger()
    _trip(ledger)

    assert ledger.rejected_count() == 3
    assert len(rotations) == 3, "each rejected key still rotates within the discovery request"
    assert ledger.is_blocked() is True
    assert ledger.retry_after() == pytest.approx(30.0)
    assert ledger.allow_request("/api/v5/account/balance") is False
    assert ledger.allow_request("/api/v5/trade/orders-pending?instType=SWAP") is False
    assert ledger.allow_request("/api/v5/asset/balances") is False
    assert ledger.allow_request("/api/v5/market/ticker?instId=BTC-USDT-SWAP") is True
    assert ledger.allow_request("/api/v5/public/time") is True

    logs = "\n".join(log.warning_lines + log.critical_lines + log.info_lines)
    for key in ("SECRET-API-KEY-0", "SECRET-API-KEY-1", "SECRET-API-KEY-2"):
        assert key not in logs, "breaker logs must only carry key fingerprints"


def test_same_exit_reject_after_cooldown_reopens_with_exponential_cap():
    ledger, clock, rotations, log = _ledger()
    _trip(ledger)
    delays = []
    for _ in range(8):
        delays.append(ledger.retry_after())
        clock.advance(delays[-1])
        assert ledger.allow_request("/api/v5/account/balance") is True, "one probe window after cooldown"
        ledger.note("203.0.113.7", "/api/v5/account/balance", "SECRET-API-KEY-0")
        assert ledger.is_blocked() is True
    assert delays[:4] == [30.0, 60.0, 120.0, 240.0]
    assert all(d <= 300.0 for d in delays)
    assert delays[-1] == 300.0


def test_public_success_does_not_reset_but_private_success_does():
    ledger, clock, rotations, log = _ledger()
    _trip(ledger)
    clock.advance(5.0)
    ledger.note_success("/api/v5/market/ticker?instId=BTC-USDT-SWAP")
    assert ledger.is_blocked() is True
    assert ledger.rejected_count() == 3
    assert ledger.retry_after() == pytest.approx(25.0)

    ledger.note_success("/api/v5/account/balance")
    assert ledger.is_blocked() is False
    assert ledger.rejected_count() == 0
    assert ledger.retry_after() == 0.0
    assert ledger.allow_request("/api/v5/account/balance") is True


def test_rotating_exit_ip_does_not_clear_latch_or_restart_seven_key_discovery():
    ledger, clock, rotations, log = _ledger()
    _trip(ledger)
    assert ledger.is_blocked() is True
    # Live r233a evidence: the auto proxy changes exit on each dropped 401 session.
    # A probe after cooldown rejected by a *different* exit must still stay latched.
    clock.advance(30.0)
    ledger.note("198.51.100.9", "/api/v5/account/balance", "SECRET-API-KEY-0")
    assert ledger.rejected_count() == 3, "rotating exit must not reset the three-key discovery window"
    assert ledger.is_blocked() is True
    assert ledger.retry_after() == pytest.approx(60.0), "failed probe keeps exponential backoff"
    assert ledger.blocked_ip == "198.51.100.9"
    assert ledger.allow_request("/api/v5/account/balance") is False

    # Only an authenticated private success clears the latch.
    ledger.note_success("/api/v5/account/balance")
    assert ledger.is_blocked() is False
    assert ledger.rejected_count() == 0
    assert ledger.allow_request("/api/v5/account/balance") is True


def _cfg(keys=None):
    keys = keys or KEYS
    return {
        "okx": {
            "api_key": keys[0]["api_key"],
            "secret_key": keys[0]["secret_key"],
            "passphrase": keys[0]["passphrase"],
            "api_keys": [dict(k) for k in keys],
            "is_testnet": True,
            "proxy": "http://127.0.0.1:1",
            "proxy_list": ["http://127.0.0.1:1"],
            "rest_url": "https://www.okx.com",
            "websocket_url": "wss://ws.okx.com:8443/ws/v5/public",
            "websocket_private_url": "wss://ws.okx.com:8443/ws/v5/private",
        },
        "trading": {"total_capital": 100.0},
    }


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _AioResp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


class _Ctx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _Hub:
    def __init__(self, script, sink, aio=False):
        self.script = list(script)
        self.sink = sink
        self.aio = aio

    def take(self, kwargs):
        resp = self.script.pop(0) if self.script else (
            _AioResp(200, OK_BODY) if self.aio else _Resp(200, OK_BODY))
        self.sink.append((kwargs.get("headers") or {}).get("OK-ACCESS-KEY", ""))
        return resp


class _FakeSession:
    def __init__(self, hub):
        self._hub = hub
        self.closed = False

    def get(self, url, **kwargs):
        resp = self._hub.take(kwargs)
        return _Ctx(resp) if self._hub.aio else resp

    def post(self, url, **kwargs):
        return self.get(url, **kwargs)

    def close(self):
        if self._hub.aio:
            async def _done():
                self.closed = True
            return _done()
        self.closed = True


def _install(client, monkeypatch, script, sink, aio=False):
    hub = _Hub(script, sink, aio=aio)
    fake = _FakeSession(hub)
    if aio:
        client._async_session = fake
        client._build_async_session = lambda _t: _FakeSession(hub)
    else:
        client._session = fake
        monkeypatch.setattr(oc.requests, "Session", lambda: _FakeSession(hub))
    return fake


def test_sync_second_private_request_is_short_circuited(monkeypatch):
    client = OKXClient(_cfg())
    sink = []
    _install(client, monkeypatch, [_Resp(401, REJECT_50110) for _ in range(3)], sink)
    first = client._make_request("GET", "/api/v5/account/balance")
    assert first.get("code") == "401"
    assert len(sink) == 3
    assert client._ip_ledger.is_blocked() is True

    second = client._make_request("GET", "/api/v5/account/balance")
    assert second.get("code") == "auth_circuit_open"
    assert len(sink) == 3, "open breaker must not reach HTTP or rotate keys again"

    public = client._make_request("GET", "/api/v5/market/ticker?instId=BTC-USDT-SWAP")
    assert public.get("code") == "0"
    assert len(sink) == 4, "public market data is deliberately outside the private breaker"
    assert client._ip_ledger.is_blocked() is True

    client._ip_ledger._clock = lambda: time.monotonic() + 31.0
    third = client._make_request("GET", "/api/v5/account/balance")
    assert third.get("code") == "0"
    assert len(sink) == 5
    assert client._ip_ledger.is_blocked() is False
    assert client._ip_ledger.rejected_count() == 0


def test_seven_key_pool_stops_at_seventh_rejection_not_end_of_request(monkeypatch):
    keys7 = [{"api_key": f"AK{i}PlAcEhOlDeRkEyMaTeRiAl{i:02d}",
              "secret_key": f"SK{i}PlAcEhOlDeRqUqUqUqUq{i:02d}",
              "passphrase": f"phr{i}placeholder"} for i in range(7)]
    client = OKXClient(_cfg(keys7))
    sink = []
    _install(client, monkeypatch, [_Resp(401, REJECT_50110) for _ in range(12)], sink)

    first = client._make_request("GET", "/api/v5/account/balance")
    assert first.get("code") == "401" and len(sink) == 3
    second = client._make_request("GET", "/api/v5/account/balance")
    assert second.get("code") == "401" and len(sink) == 6
    third = client._make_request("GET", "/api/v5/account/balance")
    assert third.get("code") == "401" and len(sink) == 7, \
        "block opens on the 7th distinct key rejection; remaining retry budget must be discarded"
    assert len({s for s in sink}) == 7
    fourth = client._make_request("GET", "/api/v5/account/balance")
    assert fourth.get("code") == "auth_circuit_open"
    assert len(sink) == 7
    assert client._ip_ledger.is_blocked() is True


def test_async_second_private_request_is_short_circuited(monkeypatch):
    async def run():
        client = OKXClient(_cfg())
        sink = []
        aio = _install(client, monkeypatch,
                       [_AioResp(401, REJECT_50110) for _ in range(3)], sink, aio=True)
        first = await client._async_make_request("GET", "/api/v5/account/balance")
        assert first.get("code") == "401"
        assert len(sink) == 3
        assert aio.closed is True, "the pinned async session is dropped even when retry stops"
        assert client._ip_ledger.is_blocked() is True

        second = await client._async_make_request("GET", "/api/v5/account/balance")
        assert second.get("code") == "auth_circuit_open"
        assert len(sink) == 3

        public = await client._async_make_request("GET", "/api/v5/market/ticker?instId=BTC-USDT-SWAP")
        assert public.get("code") == "0"
        assert len(sink) == 4
        assert client._ip_ledger.is_blocked() is True

    import asyncio
    asyncio.run(run())
