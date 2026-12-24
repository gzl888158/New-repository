# -*- coding: utf-8 -*-
"""r251: serialize ConditionalOrderManager.heartbeat_check across all callers.

The manager has an internal 15s heartbeat loop and is also called by scheduler
monitoring. Both could reconcile the same pre-replacement TP/SL snapshot at
once, creating duplicate reduceOnly orders. Keep the lock/decorator small and
outside the already oversized manager; bare __new__ test instances lazily get
their own asyncio.Lock.
"""
from __future__ import annotations

import asyncio
from functools import wraps


def serialized_heartbeat(method):
    @wraps(method)
    async def wrapper(self, *args, **kwargs):
        if not getattr(self, "_heartbeat_enabled", True):
            return 0
        lock = getattr(self, "_heartbeat_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._heartbeat_lock = lock
        async with lock:
            return await method(self, *args, **kwargs)
    return wrapper
