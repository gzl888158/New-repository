"""r181: WS 首次连接失败后进入监控/重连循环（修复永不重连）。

背景：`_connect_public_ws` / `_connect_private_ws` 仅在连接成功后创建
`_monitor_*` 任务；启动期若首次连接失败（如代理抖动），监控任务从未创建，
WS 永久断流只能依赖 REST fallback。修复：连接失败分支调用
`_start_ws_monitor` 单例启动监控循环，失败后按既有退避持续重试直至恢复；
单例守卫避免重复订阅/重连后出现多个监控循环。
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

from core import okx_client as okx_mod
from core.okx_client import OKXClient


def _public_client() -> OKXClient:
    c = object.__new__(OKXClient)
    c._ws_running = True
    c._ws_public = None
    c._ws_public_connected = False
    c._ws_public_reconnecting = False
    c._ws_reconnect_lock_public = asyncio.Lock()
    c._ws_public_tasks = []
    c._ws_public_retry_count = 0
    c._ws_public_last_retry = 0
    c._ws_public_last_data = 0.0
    c._ws_public_last_pong = 0.0
    c._ws_data_timeout = 120
    c._ws_heartbeat_interval = 30
    c._ws_pong_timeout = 30
    c._subscribed_public_channels = [{"channel": "books", "instId": "BTC-USDT-SWAP"}]
    c.ws_public_url = "wss://ws.okx.com:8443/ws/v5/public"
    c.allow_direct_fallback = False
    c._get_active_proxy = lambda: None
    c._is_ws_open = lambda ws: ws is not None
    return c


def _private_client() -> OKXClient:
    c = object.__new__(OKXClient)
    c._ws_running = True
    c._ws_private = None
    c._ws_private_connected = False
    c._ws_private_reconnecting = False
    c._ws_private_logged_in = False
    c._ws_reconnect_lock_private = asyncio.Lock()
    c._ws_private_tasks = []
    c._ws_private_retry_count = 0
    c._ws_private_last_retry = 0
    c._ws_private_last_data = 0.0
    c._ws_private_last_pong = 0.0
    c._ws_heartbeat_interval = 30
    c._ws_pong_timeout = 30
    c._subscribed_private_channels = [{"channel": "positions", "instType": "SWAP"}]
    c.ws_private_url = "wss://ws.okx.com:8443/ws/v5/private"
    c.allow_direct_fallback = False
    c._get_active_proxy = lambda: None
    c._is_ws_open = lambda ws: ws is not None
    return c


def test_public_connect_failure_starts_single_monitor_task(monkeypatch):
    """真实 _connect_public_ws 首次失败后，重复订阅只启动一个监控任务。"""
    c = _public_client()
    monkeypatch.setattr(okx_mod.websockets, "connect",
                        AsyncMock(side_effect=OSError("proxy down")))
    started = {"n": 0}
    release = asyncio.Event()

    async def fake_monitor():
        started["n"] += 1
        await release.wait()

    c._monitor_public_connection = fake_monitor

    async def run():
        await c._ensure_public_subscription()
        await c._ensure_public_subscription()
        task = getattr(c, "_ws_public_monitor_task", None)
        assert task is not None
        await asyncio.sleep(0)
        assert started["n"] == 1
        assert c._ws_public_tasks == [task]
        assert not task.done()
        release.set()
        await task

    asyncio.run(run())
    assert started["n"] == 1


def test_private_connect_failure_starts_single_monitor_task(monkeypatch):
    """真实 _connect_private_ws 首次失败后，重复订阅只启动一个监控任务。"""
    c = _private_client()
    monkeypatch.setattr(okx_mod.websockets, "connect",
                        AsyncMock(side_effect=OSError("proxy down")))
    started = {"n": 0}
    release = asyncio.Event()

    async def fake_monitor():
        started["n"] += 1
        await release.wait()

    c._monitor_private_connection = fake_monitor

    async def run():
        await c._ensure_private_subscription()
        await c._ensure_private_subscription()
        task = getattr(c, "_ws_private_monitor_task", None)
        assert task is not None
        await asyncio.sleep(0)
        assert started["n"] == 1
        assert c._ws_private_tasks == [task]
        assert not task.done()
        release.set()
        await task

    asyncio.run(run())
    assert started["n"] == 1


def test_public_monitor_retries_initial_connect_until_recovered(monkeypatch):
    """公共 WS 监控在首次连接失败后按循环重试，第二次连接成功即恢复。"""
    c = _public_client()
    fake_ws = MagicMock()
    calls = {"n": 0}
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay):
        await real_sleep(0)

    async def fake_connect():
        calls["n"] += 1
        if calls["n"] >= 2:
            c._ws_public = fake_ws
            c._ws_public_connected = True
            c._ws_running = False  # 成功后退出监控循环

    c._connect_public_ws = fake_connect
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    asyncio.run(asyncio.wait_for(c._monitor_public_connection(), timeout=2))
    assert calls["n"] == 2
    assert c._ws_public is fake_ws
    assert c._ws_public_connected is True


def test_private_monitor_retries_initial_connect_until_recovered(monkeypatch):
    """私有 WS 监控在首次连接失败后按循环重试，第二次连接成功即恢复。"""
    c = _private_client()
    fake_ws = MagicMock()
    calls = {"n": 0}
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay):
        await real_sleep(0)

    async def fake_connect():
        calls["n"] += 1
        if calls["n"] >= 2:
            c._ws_private = fake_ws
            c._ws_private_connected = True
            c._ws_running = False  # 成功后退出监控循环

    c._connect_private_ws = fake_connect
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    asyncio.run(asyncio.wait_for(c._monitor_private_connection(), timeout=2))
    assert calls["n"] == 2
    assert c._ws_private is fake_ws
    assert c._ws_private_connected is True


def test_start_ws_monitor_skips_when_not_running():
    """close_websocket 后 _ws_running=False 时不得新建监控任务。"""
    c = object.__new__(OKXClient)
    c._ws_running = False
    c._ws_public_tasks = []
    c._ws_private_tasks = []
    called = {"n": 0}

    async def fake_monitor():
        called["n"] += 1

    c._monitor_public_connection = fake_monitor
    c._monitor_private_connection = fake_monitor

    c._start_ws_monitor("public")
    c._start_ws_monitor("private")

    assert called["n"] == 0
    assert c._ws_public_tasks == []
    assert c._ws_private_tasks == []
    assert not hasattr(c, "_ws_public_monitor_task")
    assert not hasattr(c, "_ws_private_monitor_task")
