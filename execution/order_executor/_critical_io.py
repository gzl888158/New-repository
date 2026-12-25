"""r259: isolate order hot-path thread work from the shared default executor.

Background patrols (open-order sync, position sync, bill pagination) can block
5-15s on a flaky proxy and occupy the event loop's default ThreadPoolExecutor.
Order hot-path to_thread calls then queue behind them: live 2026-12-25 13:40 a
SUI order spent 15.3s in post_risk between agent audit and fingerprint masking
while `fetch_open_orders` held a default worker for 7.2s. Route order-critical
off-loop calls through a dedicated small pool so background I/O cannot starve
execution; instances built via `OrderExecutor.__new__` in tests fall back to a
lazily created pool with identical semantics.
"""
from __future__ import annotations

import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

_CRITICAL_IO_WORKERS = 4


class CriticalIoMixin:
    def _critical_io_executor(self) -> ThreadPoolExecutor:
        executor = getattr(self, "_order_critical_executor", None)
        if executor is None:
            executor = ThreadPoolExecutor(
                max_workers=_CRITICAL_IO_WORKERS, thread_name_prefix="order-crit")
            self._order_critical_executor = executor
        return executor

    async def _critical_to_thread(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run order-critical blocking I/O off-loop on the dedicated pool."""
        loop = asyncio.get_running_loop()
        call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else fn
        return await loop.run_in_executor(self._critical_io_executor(), call)

    def shutdown_critical_io(self) -> None:
        executor = getattr(self, "_order_critical_executor", None)
        if executor is not None:
            self._order_critical_executor = None
            executor.shutdown(wait=False)


async def critical_to_thread(owner: Any, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Route order hot-path off-loop work to the owner's dedicated pool.

    Non-OrderExecutor owners (test doubles, plain namespaces) keep the previous
    asyncio.to_thread behaviour so existing unit harnesses stay unchanged.
    """
    if isinstance(owner, CriticalIoMixin):
        return await owner._critical_to_thread(fn, *args, **kwargs)
    return await asyncio.to_thread(fn, *args, **kwargs)
