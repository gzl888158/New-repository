"""r149 L1 延迟批次：杠杆设置/验证完全缓存化（506s→≈0）红绿验证。

r133 §B2 L1 口径：
- 下单前只读缓存；缺失才同步设一次且限时 2s；
- REST 失败不阻塞下单（降级记录，不中止）；
- 启动后按显式清单（symbol×posSide×leverage）预热缓存，默认清单空=不写交易所；
- 成交后异步 verify（限流），刷新缓存。
"""
import asyncio
import time

import pytest


class FakeClient:
    def __init__(self, fail=False, delay=0.0):
        self.calls = []
        self.fail = fail
        self.delay = delay

    def set_leverage(self, symbol, leverage, pos_side=None):
        self.calls.append((symbol, leverage, pos_side))
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("boom")
        return {"lever": str(leverage)}


def _exec(client=None, ttl=1800.0, set_timeout=2.0, config=None):
    from execution.order_executor import OrderExecutor
    oe = object.__new__(OrderExecutor)
    oe.okx_client = client or FakeClient()
    oe._leverage_cache = {}
    oe._leverage_cache_ttl = ttl
    oe._exchange_api_timeout = 10.0
    oe._leverage_set_timeout_sec = set_timeout
    oe._leverage_degraded = {}
    oe._leverage_verify_at = {}
    oe._leverage_verify_ttl = 300.0
    oe.config = config or {}
    return oe


class TestSetLeverageCached:
    def test_cache_hit_skips_rest(self):
        oe = _exec()
        oe._leverage_cache["BTC-USDT-SWAP_long"] = (5, time.time())
        assert asyncio.run(oe._set_leverage("BTC-USDT-SWAP", 5, pos_side="long")) is True
        assert oe.okx_client.calls == []

    def test_cache_miss_sets_and_caches(self):
        oe = _exec()
        assert asyncio.run(oe._set_leverage("BTC-USDT-SWAP", 5, pos_side="long")) is True
        assert oe.okx_client.calls == [("BTC-USDT-SWAP", 5, "long")]
        assert oe._leverage_cache["BTC-USDT-SWAP_long"][0] == 5

    def test_cache_leverage_mismatch_triggers_rest(self):
        oe = _exec()
        oe._leverage_cache["BTC-USDT-SWAP_long"] = (3, time.time())
        assert asyncio.run(oe._set_leverage("BTC-USDT-SWAP", 5, pos_side="long")) is True
        assert len(oe.okx_client.calls) == 1

    def test_expired_cache_triggers_rest(self):
        oe = _exec(ttl=0.01)
        oe._leverage_cache["BTC-USDT-SWAP_long"] = (5, time.time() - 1.0)
        assert asyncio.run(oe._set_leverage("BTC-USDT-SWAP", 5, pos_side="long")) is True
        assert len(oe.okx_client.calls) == 1

    def test_rest_failure_non_blocking_and_degraded_recorded(self):
        oe = _exec(client=FakeClient(fail=True))
        assert asyncio.run(oe._set_leverage("ETH-USDT-SWAP", 5, pos_side="long")) is True
        assert "ETH-USDT-SWAP_long" in oe._leverage_degraded
        assert oe._leverage_cache == {}

    def test_timeout_is_capped_and_non_blocking(self):
        oe = _exec(client=FakeClient(delay=0.3), set_timeout=0.05)

        async def _run():
            t0 = time.monotonic()
            ok = await oe._set_leverage("SOL-USDT-SWAP", 5, pos_side="short")
            return ok, time.monotonic() - t0  # 协程内计时，排除 asyncio.run 关停等线程池

        ok, elapsed = asyncio.run(_run())
        assert ok is True
        assert elapsed < 0.2  # 未等满 delay，说明走了超时降级
        assert "SOL-USDT-SWAP_short" in oe._leverage_degraded

    def test_invalid_leverage_aborts_without_rest(self):
        oe = _exec()
        assert asyncio.run(oe._set_leverage("BTC-USDT-SWAP", 0, pos_side="long")) is False
        assert oe.okx_client.calls == []


class TestPrewarm:
    def test_prewarm_specs_parse_and_ignore_invalid(self):
        cfg = {"execution": {"leverage_prewarm": [
            {"symbol": "BTC-USDT-SWAP", "pos_side": "long", "leverage": 5},
            {"symbol": "ETH-USDT-SWAP", "leverage": 3},
            {"symbol": "", "leverage": 5},
            {"symbol": "BAD", "leverage": 0},
            "junk",
        ]}}
        oe = _exec(config=cfg)
        specs = oe._prewarm_specs()
        assert specs == [("BTC-USDT-SWAP", 5, "long"), ("ETH-USDT-SWAP", 3, None)]

    def test_default_config_has_no_prewarm(self):
        oe = _exec()
        assert oe._prewarm_specs() == []

    def test_prewarm_populates_cache(self):
        oe = _exec(config={"execution": {"leverage_prewarm": [
            {"symbol": "BTC-USDT-SWAP", "pos_side": "long", "leverage": 5},
            {"symbol": "BTC-USDT-SWAP", "pos_side": "short", "leverage": 5},
        ]}})
        res = asyncio.run(oe._prewarm_leverage())
        assert res == {"ok": 2, "failed": 0}
        assert len(oe.okx_client.calls) == 2
        assert "BTC-USDT-SWAP_long" in oe._leverage_cache
        assert "BTC-USDT-SWAP_short" in oe._leverage_cache

    def test_prewarm_skips_cached(self):
        oe = _exec(config={"execution": {"leverage_prewarm": [
            {"symbol": "BTC-USDT-SWAP", "pos_side": "long", "leverage": 5},
        ]}})
        oe._leverage_cache["BTC-USDT-SWAP_long"] = (5, time.time())
        res = asyncio.run(oe._prewarm_leverage())
        assert res == {"ok": 1, "failed": 0}
        assert oe.okx_client.calls == []

    def test_prewarm_failure_does_not_raise(self):
        oe = _exec(client=FakeClient(fail=True), config={"execution": {"leverage_prewarm": [
            {"symbol": "BTC-USDT-SWAP", "pos_side": "long", "leverage": 5},
            {"symbol": "ETH-USDT-SWAP", "pos_side": "long", "leverage": 5},
        ]}})
        res = asyncio.run(oe._prewarm_leverage())
        assert res == {"ok": 0, "failed": 2}


class TestVerifyAfterFill:
    def test_verify_refreshes_cache(self):
        oe = _exec()
        asyncio.run(oe._verify_leverage_after_fill("BTC-USDT-SWAP", "long", 5))
        assert oe.okx_client.calls == [("BTC-USDT-SWAP", 5, "long")]
        assert "BTC-USDT-SWAP_long" in oe._leverage_cache
        assert "BTC-USDT-SWAP_long" in oe._leverage_verify_at

    def test_verify_failure_is_silent(self):
        oe = _exec(client=FakeClient(fail=True))
        asyncio.run(oe._verify_leverage_after_fill("BTC-USDT-SWAP", "long", 5))  # 不应抛异常
        assert oe._leverage_cache == {}

    def test_verify_due_throttle(self):
        oe = _exec()
        key = "BTC-USDT-SWAP_long"
        assert oe._leverage_verify_due(key) is True
        oe._leverage_verify_at[key] = time.time()
        assert oe._leverage_verify_due(key) is False
        oe._leverage_verify_at[key] = time.time() - oe._leverage_verify_ttl - 1
        assert oe._leverage_verify_due(key) is True
