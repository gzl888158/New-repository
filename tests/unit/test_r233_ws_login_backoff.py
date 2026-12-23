"""r233: private-WS auth failures must not reset exponential backoff before login.

Live 2026-12-23 20:00 → 2026-12-24 00:42: 567 login 4001/50110 failures, about one
reconnect every 30s for hours.  `_connect_private_ws` reset `_ws_private_retry_count=0`
as soon as TCP connected, before the signed login was accepted, so every auth reject
restarted at the shortest backoff and the monitor kept reconnecting.  Reset belongs
to a confirmed login success only.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from core import okx_client as okx_mod
from core.okx_client import OKXClient


class _FakeWS:
    def __init__(self, messages):
        self.messages = list(messages)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.messages:
            raise StopAsyncIteration
        return self.messages.pop(0)


def test_connect_does_not_reset_retry_count_before_login(monkeypatch):
    async def run():
        c = object.__new__(OKXClient)
        c._ws_running = True
        c._ws_private = None
        c._ws_private_connected = False
        c._ws_private_reconnecting = False
        c._ws_private_logged_in = False
        c._ws_reconnect_lock_private = asyncio.Lock()
        c._ws_private_tasks = []
        c._ws_private_retry_count = 2
        c._ws_private_last_retry = 0
        c._ws_private_last_pong = 0.0
        c._ws_private_last_data = 0.0
        c._ws_heartbeat_interval = 30
        c._ws_pong_timeout = 30
        c.ws_private_url = "wss://example.invalid/private"
        c.allow_direct_fallback = False
        c._get_active_proxy = lambda: None
        c._send_ws_login = AsyncMock()
        c._process_private_ws = AsyncMock()
        c._heartbeat_private = AsyncMock()
        c._start_ws_monitor = MagicMock()
        c._ensure_private_subscription = AsyncMock()
        c._reset_latency_state = MagicMock()
        fake_ws = MagicMock()
        monkeypatch.setattr(okx_mod.websockets, "connect", AsyncMock(return_value=fake_ws))

        await c._connect_private_ws()
        await asyncio.sleep(0)

        assert c._ws_private_retry_count == 3, \
            "TCP connect is not auth success; retry count must keep growing until login=0"
        assert c._ws_private is fake_ws
        c._send_ws_login.assert_awaited_once()

    asyncio.run(run())


def test_process_private_ws_resets_retry_only_on_confirmed_login_success():
    async def run():
        for code, expected in (("0", 0), ("60009", 5)):
            c = object.__new__(OKXClient)
            ws = _FakeWS([json.dumps({"event": "login", "code": code, "msg": "x"})])
            c._ws_private = ws
            c._ws_private_connected = True
            c._ws_private_retry_count = 5
            c._ws_private_logged_in = False
            c._ws_private_last_pong = 0.0
            c._ws_private_last_data = 0.0
            c.position_callback = None
            c.order_callback = None

            await c._process_private_ws()
            await asyncio.sleep(0)

            assert c._ws_private_retry_count == expected, \
                f"login code={code} should leave retry_count={expected}, got {c._ws_private_retry_count}"
            assert c._ws_private is ws
            if code == "0":
                assert c._ws_private_logged_in is True
            else:
                assert c._ws_private_logged_in is False

    asyncio.run(run())
