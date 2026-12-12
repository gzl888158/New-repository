"""r169 / R1-4：账户级风控单必须在**真正调用交易所前**再问一次归属。

实盘 2026-12-12 08:44 因果链（`logs/trading_2026-12-12.log`）：
- 08:44:12.843 risk_l3 为 AT-USDT-SWAP 建单（当时 liveness 已把 AT 判为 released）
- 08:44:22.553 AT 在交易所重新出现持仓 ⇒ 回到保护集合
- 08:44:27.376 `place_order` 仍然发出（prelude 里的 #124 复核发生在 08:44:18 左右，
  整条 prelude+pretrade 耗时 14.7s，复核与真实提交之间隔了 9s+）

修法：把 #124 的复核从 prelude 复制到 `_submit_and_finalize` 的最后一刻（shadow 抑制之后、
`_submit_order` 之前）；同时把豁免集合改为原子替换，读侧永远看不到 clear/update 之间的空集。

本文件在修前应为红：`_submit_and_finalize` 目前不复查归属。
"""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

import kernel.manual_override_scope as mos
from execution.order_executor._executor import OrderExecutor
from execution.order_lifecycle_manager import OrderStatus

MANUAL = "AT-USDT-SWAP"
OTHER = "SUI-USDT-SWAP"


@pytest.fixture(autouse=True)
def _clean_scope():
    mos.set_protected_symbols(())
    mos._notice_ts.clear()
    yield
    mos.set_protected_symbols(())
    mos._notice_ts.clear()


class _Bucket:
    async def acquire(self):
        return True


class _Lifecycle:
    def __init__(self):
        self.statuses = []

    async def create_order(self, _order_data):
        return True

    async def update_status(self, _order_id, status, _phase=None):
        self.statuses.append(status)
        return True


class _Queue:
    def __init__(self):
        self.statuses = []

    async def update_order_status(self, _order_id, status):
        self.statuses.append(status)


def _executor():
    ex = object.__new__(OrderExecutor)
    ex._token_bucket = _Bucket()
    ex._lifecycle_manager = _Lifecycle()
    ex._order_queue = _Queue()
    ex._shadow_mirror = None
    ex._latency_mark = lambda *a, **k: None
    ex._latency_finish = lambda *a, **k: None
    ex._submit_order = AsyncMock(return_value={"ordId": "EX-1"})
    ex._record_successful_submit = Mock()
    ex._run_post_trade = AsyncMock()
    ex._persist_order_rejected_async = AsyncMock()
    return ex


def _order_data(strategy="risk_l3", symbol=MANUAL):
    return {
        "strategy_name": strategy,
        "symbol": symbol,
        "direction": "buy",
        "signal_type": "reduce_position",
        "quantity": 75.0,
        "price": 0.152,
        "leverage": 10,
        "order_id": "ORD-1",
        "trace_id": "trace-1",
    }


def _ctx(strategy="risk_l3", symbol=MANUAL):
    return {
        "symbol": symbol,
        "direction": "buy",
        "price": 0.152,
        "quantity": 75.0,
        "leverage": 10,
        "strategy_name": strategy,
        "signal_type": "reduce_position",
        "order_id": "ORD-1",
        "is_close_signal": True,
        "pos_side": "short",
        "side": "buy",
        "order_type": "market",
        "prefetched_ticker": None,
        "clordid": "okxqttest1",
        "slippage_offset_applied": 0.0,
    }


@pytest.mark.asyncio
async def test_last_moment_recheck_drops_risk_order_after_protection_rearmed():
    """08:44 复现：prelude 已过，提交前 AT 回到保护集合 ⇒ 不得调用 place_order。"""
    mos.set_protected_symbols({MANUAL})
    ex = _executor()

    await ex._submit_and_finalize(_order_data(), _ctx())

    ex._submit_order.assert_not_awaited()
    assert ex._order_queue.statuses == ["cancelled"]
    assert ex._lifecycle_manager.statuses == [OrderStatus.CANCELLED]
    ex._persist_order_rejected_async.assert_awaited_once()


@pytest.mark.asyncio
async def test_last_moment_recheck_does_not_block_strategy_own_exit():
    """豁免表只收账户级风控单；策略自己账本里的出场照常提交。"""
    mos.set_protected_symbols({MANUAL})
    ex = _executor()

    await ex._submit_and_finalize(_order_data(strategy="grid"), _ctx(strategy="grid"))

    ex._submit_order.assert_awaited_once()
    ex._run_post_trade.assert_awaited_once()


@pytest.mark.asyncio
async def test_last_moment_recheck_does_not_block_unprotected_symbol():
    mos.set_protected_symbols({OTHER})
    ex = _executor()

    await ex._submit_and_finalize(_order_data(symbol=MANUAL), _ctx(symbol=MANUAL))

    ex._submit_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_protection_set_is_atomic_under_concurrent_reads():
    """发布集合必须整集替换；读侧不得看到 clear/update 之间的空集。"""
    stop = asyncio.Event()
    bad = []

    async def reader():
        while not stop.is_set():
            if not mos.protected_symbols():
                bad.append(1)
            await asyncio.sleep(0)

    task = asyncio.create_task(reader())
    for i in range(2000):
        mos.set_protected_symbols({MANUAL, OTHER} if i % 2 == 0 else {MANUAL})
        await asyncio.sleep(0)
    stop.set()
    await task

    assert not bad, f"读到空保护集 {len(bad)} 次（clear/update 非原子）"
