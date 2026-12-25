# -*- coding: utf-8 -*-
"""r259: order hot-path off-loop work must not starve behind background patrols.

Live 2026-12-25 13:40: a SUI order spent 15.3s in post_risk between agent audit
and fingerprint masking while `fetch_open_orders` held a default-executor
worker for 7.2s (proxy timeout). Order-critical blocking calls now run on a
dedicated ThreadPoolExecutor; plain test doubles keep asyncio.to_thread.
"""
import asyncio
import os
import threading
import time
from types import SimpleNamespace

import pytest

from execution.order_executor import OrderExecutor
from execution.order_executor._critical_io import CriticalIoMixin, critical_to_thread


def _thread_name():
    return threading.current_thread().name


def _blocker(ev):
    ev.wait(10)
    return True


@pytest.mark.asyncio
async def test_order_executor_routes_critical_io_to_dedicated_pool():
    ex = OrderExecutor.__new__(OrderExecutor)
    assert CriticalIoMixin in OrderExecutor.__mro__
    name = await critical_to_thread(ex, _thread_name)
    assert name.startswith("order-crit")
    ex.shutdown_critical_io()
    assert getattr(ex, "_order_critical_executor", None) is None


@pytest.mark.asyncio
async def test_non_executor_owner_falls_back_to_default_pool():
    owner = SimpleNamespace()
    name = await critical_to_thread(owner, _thread_name)
    assert not name.startswith("order-crit")


@pytest.mark.asyncio
async def test_critical_io_completes_while_default_pool_is_saturated():
    loop = asyncio.get_running_loop()
    workers = min(32, (os.cpu_count() or 1) + 4)
    ev = threading.Event()
    blockers = [loop.run_in_executor(None, _blocker, ev) for _ in range(workers)]
    try:
        await asyncio.sleep(0.05)  # let blockers occupy every default worker
        ex = OrderExecutor.__new__(OrderExecutor)
        try:
            name = await asyncio.wait_for(critical_to_thread(ex, _thread_name), timeout=2.0)
            assert name.startswith("order-crit")
        finally:
            ex.shutdown_critical_io()
    finally:
        ev.set()
        await asyncio.gather(*blockers, return_exceptions=True)


@pytest.mark.asyncio
async def test_mask_context_optional_fetches_are_time_bounded():
    class _SlowClient:
        async def get_instrument_info_async(self, symbol):
            await asyncio.sleep(3)
            return {"ctVal": "1"}

        async def get_price_limit_async(self, symbol):
            await asyncio.sleep(3)
            return {"buyLmt": "1"}

    ex = OrderExecutor.__new__(OrderExecutor)
    ex.okx_client = _SlowClient()
    t0 = time.perf_counter()
    ctx = await ex._load_mask_context("SUI-USDT-SWAP", "limit")
    elapsed = time.perf_counter() - t0
    assert ctx is None
    assert elapsed < 2.5, f"optional mask context stalled order chain for {elapsed:.2f}s"
