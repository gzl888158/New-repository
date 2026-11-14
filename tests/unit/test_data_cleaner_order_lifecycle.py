"""DataCleaner 对 OrderLifecycleManager 内存态的清理语义测试。

背景：`_orders` 只在超过 1000 条时才被清扫，但清扫条件读的是 `v['create_time']`——
OrderLifecycleManager.create_order 从来不写这个键（时间戳在 `v['timestamps']['created']`）。
取不到就落到默认值 `datetime.min`，于是 24 小时 cutoff 恒为假：**一旦触达阈值就把
全部在途订单一次清空**（含 PENDING 真挂单），超时跟踪与成交回填随即失去归属。
本测试锁住"新订单必须活过清扫、只有超期订单才被清扫"这条底线。
"""
from datetime import datetime, timedelta

import pytest

from core.data_cleaner import DataCleaner


class _Stats:
    def __init__(self):
        self.records = []

    def record(self, *args, **kwargs):
        self.records.append((args, kwargs))


class _OLM:
    def __init__(self, orders):
        self._orders = orders


def _order(age: timedelta, status: str = "pending"):
    return {"status": status, "timestamps": {"created": datetime.now() - age}}


def _cleaner(orders):
    cleaner = object.__new__(DataCleaner)
    cleaner.stats = _Stats()
    cleaner._order_lifecycle_manager = _OLM(orders)
    return cleaner


@pytest.mark.asyncio
async def test_recent_in_flight_orders_survive_memory_sweep():
    orders = {f"ORD{i:04d}": _order(timedelta(minutes=i)) for i in range(1001)}
    cleaner = _cleaner(orders)

    await cleaner._cleanup_order_lifecycle()

    left = cleaner._order_lifecycle_manager._orders
    assert len(left) == 1001, f"清扫误删在途订单：{1001 - len(left)} 条被丢弃"


@pytest.mark.asyncio
async def test_only_orders_beyond_cutoff_are_swept():
    orders = {f"O{i:05d}": _order(timedelta(minutes=1)) for i in range(1000)}
    orders["stale"] = _order(timedelta(hours=48))
    cleaner = _cleaner(orders)

    await cleaner._cleanup_order_lifecycle()

    left = cleaner._order_lifecycle_manager._orders
    assert "stale" not in left
    assert len(left) == 1000
