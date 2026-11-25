"""#361 OKX 白名单拒绝（50110）的自恢复行为契约。

生产实据（2026-11-25）：引擎 pid 66168 在 18:58–19:04 的 5.8 分钟里被 50110 拒 562 次
（出口固定为 2 个未加白 IP），而**同一代理**上另起新连接的取证探针 7 把密钥 21/21 全部 `code 0`
（`docs/ops/_r83_key_exit_matrix.txt`）⇒ 坏的不是密钥，是引擎把一条被坏出口钉死的长连接配上
一把密钥用到底：`_rotate_key()` 只在 except 分支调用，4xx 的正常返回分支（同步、异步两处）
既不切密钥也不丢连接，于是永久锁死。

钉住修复后的行为：① 白名单类 401 必须丢掉钉死的连接（并重建，只 close 等于没换）；
② 必须轮换密钥；③ 换完要在本轮请求里重试，而不是把失败直接交回上层；
④ 非白名单类 4xx 一律保持「即时返回」原语义（不得借修复扩大重试面）；
⑤ 归因行只带被拒出口与密钥指纹，禁止出现密钥明文。
"""
import json
from typing import List

import pytest
from loguru import logger

import core.okx_client as oc
from core.okx_client import OKXClient

KEYS = [{"api_key": f"AK{i}PlAcEhOlDeRkEyMaTeRiAl{i:02d}",
         "secret_key": f"SK{i}PlAcEhOlDeRqUqUqUqUq{i:02d}",
         "passphrase": f"phr{i}placeholder"} for i in range(3)]
WHITELIST_MSG = ("Your IP 203.0.113.7 is not included in your API key's "
                 "okx_api_key IP whitelist.")
REJECT_50110 = {"code": "50110", "msg": WHITELIST_MSG, "data": []}
OK_BODY = {"code": "0", "data": [{"totalEq": "29.16"}]}


def _cfg():
    return {
        "okx": {
            "api_key": KEYS[0]["api_key"],
            "secret_key": KEYS[0]["secret_key"],
            "passphrase": KEYS[0]["passphrase"],
            "api_keys": [dict(k) for k in KEYS],
            "is_testnet": True,
            "proxy": "http://127.0.0.1:1",      # 桩化：本文件绝不发真请求
            "proxy_list": ["http://127.0.0.1:1"],
            "rest_url": "https://www.okx.com",
            "websocket_url": "wss://ws.okx.com:8443/ws/v5/public",
            "websocket_private_url": "wss://ws.okx.com:8443/ws/v5/private",
        },
        "trading": {"total_capital": 100.0},
    }


@pytest.fixture()
def log_lines():
    """抓 loguru（实盘 INFO 级下 debug 等于无痕）。"""
    buf: List[str] = []
    sink_id = logger.add(lambda message: buf.append(str(message)), level="INFO")
    try:
        yield buf
    finally:
        logger.remove(sink_id)


@pytest.fixture()
def client():
    return OKXClient(_cfg())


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
    """一个「响应队列 + 请求记录」共享体：重建出来的新 session 接着用同一个队列，
    这样测试能看清「第二次请求是不是落在新对象上」，而不用把网络放进测试里。"""

    def __init__(self, script, sink, aio=False):
        self.script = list(script)
        self.sink = sink
        self.aio = aio

    def take(self, kwargs):
        if self.script:
            resp = self.script.pop(0)
        else:
            resp = _AioResp(200, OK_BODY) if self.aio else _Resp(200, OK_BODY)
        self.sink.append({"key": (kwargs.get("headers") or {}).get("OK-ACCESS-KEY", "")})
        return resp


class _FakeSession:
    def __init__(self, hub):
        self._hub = hub
        self.closed = False

    def get(self, url, **kwargs):
        resp = self._hub.take(kwargs)
        return _Ctx(resp) if self._hub.aio else resp

    def post(self, url, **kwargs):
        resp = self._hub.take(kwargs)
        return _Ctx(resp) if self._hub.aio else resp

    def close(self):
        if self._hub.aio:      # aiohttp 的 close() 是协程，生产码走 await，桩必须同形
            async def _done():
                self.closed = True
            return _done()
        self.closed = True


class _NoSleep:
    """抹掉重试退避的睡：本文件测的是「换连接+换密钥+重试」这条动作链，不是退避时长。"""

    def __enter__(self):
        self._orig = oc.asyncio.sleep

        async def _fast(_s):
            return None
        oc.asyncio.sleep = _fast
        return self

    def __exit__(self, *exc):
        oc.asyncio.sleep = self._orig
        return False


def _install(client, monkeypatch, script, sink, aio=False):
    hub = _Hub(script, sink, aio=aio)
    fake = _FakeSession(hub)
    if aio:
        client._async_session = fake
        client._build_async_session = lambda _t: _FakeSession(hub)
    else:
        client._session = fake
        # 生产码重建长连接走 requests.Session()：把它桩掉，重建出来的仍是接着排的假 session
        monkeypatch.setattr(oc.requests, "Session", lambda: _FakeSession(hub))
    return fake


class TestSyncWhitelistRecovery:
    def test_50110_drops_the_pinned_connection(self, client, monkeypatch):
        sink = []
        first = _install(client, monkeypatch, [_Resp(401, REJECT_50110)], sink)
        client._make_request("GET", "/api/v5/account/balance")
        assert first.closed is True, "50110 后不关 session ⇒ 连接池继续复用同一坏出口（探针实证）"
        assert client._session is not first, "必须重建 session，只 close 不重建等于没换"

    def test_50110_rotates_key_and_retries(self, client, monkeypatch):
        sink = []
        _install(client, monkeypatch, [_Resp(401, REJECT_50110), _Resp(200, OK_BODY)], sink)
        out = client._make_request("GET", "/api/v5/account/balance")
        keys = [s["key"] for s in sink]
        assert len(keys) >= 2, f"50110 后应重试，实际只发出 {len(keys)} 个请求"
        assert keys[0] != keys[1], f"重试仍用同一把密钥 {keys[0][:4]}… ⇒ 轮换没发生"
        assert str(out.get("code")) == "0", f"换连接+换密钥成功后仍回吐 401: {out}"

    def test_retry_lands_on_a_fresh_connection_object(self, client, monkeypatch):
        hub_sink = []
        hub = _Hub([_Resp(401, REJECT_50110), _Resp(200, OK_BODY)], hub_sink)
        a = _FakeSession(hub)
        b = _FakeSession(hub)
        client._session = a
        monkeypatch.setattr(oc.requests, "Session", lambda: b)
        client._make_request("GET", "/api/v5/account/balance")
        assert b.closed is False, "新连接不应被顺手关掉"
        assert a.closed is True

    def test_all_keys_rejected_consumes_budget_then_reports_401(self, client, monkeypatch):
        sink = []
        _install(client, monkeypatch, [_Resp(401, REJECT_50110) for _ in range(6)], sink)
        out = client._make_request("GET", "/api/v5/account/balance")
        assert str(out.get("code")) == "401", out
        assert len(sink) >= 2, "全拒也不能一次就放弃：api_attempts 的重试预算要用满"
        distinct = {s["key"] for s in sink}
        assert len(distinct) == len(sink), \
            f"每次重试都要换密钥，实际 {len(sink)} 次只用了 {len(distinct)} 把"

    def test_log_lines_never_carry_key_material(self, client, monkeypatch, log_lines):
        _install(client, monkeypatch, [_Resp(401, REJECT_50110), _Resp(200, OK_BODY)], [])
        client._make_request("GET", "/api/v5/account/balance")
        blob = "\n".join(log_lines)
        for k in KEYS:
            assert k["api_key"] not in blob, "密钥明文进日志＝把实盘凭证写进可外传的取证面"
            assert k["secret_key"] not in blob


class TestNonWhitelistFourXxUnchanged:
    @pytest.mark.parametrize("status,payload", [
        (404, {"code": "51001", "msg": "Instrument ID does not exist", "data": []}),
        (400, {"code": "51004", "msg": "Parameter orderPx doesn't comply", "data": []}),
    ])
    def test_plain_4xx_returns_immediately_without_recycling(self, client, monkeypatch,
                                                             status, payload):
        sink = []
        first = _install(client, monkeypatch, [_Resp(status, payload)], sink)
        out = client._make_request("GET", "/api/v5/public/instruments")
        assert str(out.get("code")) == str(status), out
        assert len(sink) == 1, "非白名单类 4xx 不得扩大重试面"
        assert first.closed is False
        assert client._session is first


class TestAsyncWhitelistRecovery:
    async def test_async_50110_drops_connection_and_rotates_key(self, client, monkeypatch):
        sink = []
        aio = _install(client, monkeypatch,
                       [_AioResp(401, REJECT_50110), _AioResp(200, OK_BODY)], sink, aio=True)
        with _NoSleep():
            out = await client._async_make_request("GET", "/api/v5/account/balance")
        assert aio.closed is True, "异步路径同样必须丢掉钉死出口的长连接"
        assert client._async_session is not aio, "异步侧重建后的 session 不能还是那个 closed 的"
        keys = [s["key"] for s in sink]
        assert len(keys) >= 2 and keys[0] != keys[1], f"异步 50110 未轮换密钥: {keys}"
        assert str(out.get("code")) == "0", out

    async def test_async_plain_4xx_not_recycled(self, client, monkeypatch):
        sink = []
        aio = _install(client, monkeypatch,
                       [_AioResp(400, {"code": "51004", "msg": "bad", "data": []})], sink, aio=True)
        out = await client._async_make_request("GET", "/api/v5/public/instruments")
        assert str(out.get("code")) == "400", out
        assert len(sink) == 1
        assert aio.closed is False
        assert client._async_session is aio


class TestAttribution:
    def test_rejection_line_names_exit_ip_and_stays_deduped(self, client, monkeypatch, log_lines):
        for _ in range(3):
            _install(client, monkeypatch, [_Resp(401, REJECT_50110), _Resp(200, OK_BODY)], [])
            client._make_request("GET", "/api/v5/account/balance")
        hits = [m for m in log_lines if "50110" in m]
        assert hits, "白名单拒绝必须现形（运营者令「审计记真实身份」）"
        assert any("203.0.113.7" in m for m in hits), \
            "被拒出口 IP 要写进归因行，否则运营者无从加白（#357）"
        loud = [m for m in log_lines if "无可用白名单" in m]
        assert len(loud) <= 1, f"整通道不可用的告警在同一窗口内不得刷屏: {loud}"
        assert not any("AK0" in m or "AK1" in m or "AK2" in m for m in hits)
