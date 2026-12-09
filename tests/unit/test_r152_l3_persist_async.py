"""r152 / L3：门禁期零 SQLite 阻塞 — per-trace 串行落盘链。

判据（r133 §2.3 L3 行）：
- 执行器热路径（`_prelude` INIT / 提交回执 PENDING / 拒单 / 终态 / 重挂单）不得在
  事件循环同步执行 SQLite——统一入队、`asyncio.to_thread` 执行；
- INIT 落盘与内存生命周期解耦（先入队、落盘异步化，失败补写一次）；
- 同 trace 严格 FIFO（INIT 先于 REJECTED/PENDING）：`transition_status` 行不存在时
  直接 False，顺序倒置会丢状态。

红证口径：A/B 组在父提交 c42b4f5 上红；C 组为绿锚点（父树已绿，防新链破坏旧契约）。
"""
import ast
import asyncio
import pathlib
import threading
import time

import pytest

from execution.order_executor._executor import OrderExecutor
from execution.order_persistence import OrderStore, PersistedOrderStatus

TRACE = "trc_r152_l3"
_ENTRY_DIR = pathlib.Path(__file__).resolve().parents[2] / "execution" / "order_executor"


def _order(trace_id=TRACE, **over):
    od = {
        "trace_id": trace_id,
        "symbol": "BTC-USDT-SWAP",
        "direction": "long",
        "price": 50000.0,
        "quantity": 0.01,
        "leverage": 10,
        "strategy_name": "scalping",
        "signal_type": "open_long",
        "order_id": "",
    }
    od.update(over)
    return od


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

    async def increment_order_attempts(self, _order_id):
        return 1


def _prelude_host(store):
    """装配 `_prelude` 全链协作者；落盘走真身。"""
    ex = object.__new__(OrderExecutor)
    ex._order_store = store
    ex._token_bucket = _Bucket()
    ex._lifecycle_manager = _Lifecycle()
    ex._order_queue = _Queue()

    async def _cb_open():
        return True  # `_prelude` 仅在 `not await ..._is_open()` 时拦单

    ex._circuit_breaker_is_open = _cb_open
    ex._is_symbol_blocked = lambda symbol, strategy: False
    return ex


class _SlowStore:
    """create_order 故意慢 0.25s 并记录执行线程。"""

    def __init__(self, delay=0.25):
        self.delay = delay
        self.calls = 0
        self.thread_ids = []

    def create_order(self, row):
        self.calls += 1
        self.thread_ids.append(threading.get_ident())
        time.sleep(self.delay)
        return row.get("trace_id", "")


# ═══════════════════════════════════════════════════════════════
# A. 异步落盘链行为（父提交红）
# ═══════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_a1_prelude_init_never_blocks_event_loop():
    """改前红：INIT（create_order 0.25s）在 `_prelude` 内同步执行，门禁被 SQLite 卡死。"""
    ex = _prelude_host(_SlowStore(delay=0.25))
    ticks = 0
    stop = False

    async def _ticker():
        nonlocal ticks
        while not stop:
            ticks += 1
            await asyncio.sleep(0.01)

    t = asyncio.create_task(_ticker())
    t0 = time.monotonic()
    fields = await ex._prelude(_order())
    elapsed = time.monotonic() - t0
    task = next(iter(getattr(ex, "_persist_chains", {}).values()), None)
    if task is not None:
        await task
    stop = True
    await t

    assert fields is not None
    assert elapsed < 0.15, (
        f"INIT 落盘阻塞门禁：_prelude 耗时 {elapsed:.3f}s（慢盘 0.25s 被同步执行）"
    )
    assert ticks >= 8, f"事件循环被 SQLite 卡住：0.25s 窗口内 ticker 只走了 {ticks} 步"
    assert ex._order_store.calls == 1
    assert threading.get_ident() not in ex._order_store.thread_ids, "落盘仍在事件循环线程执行"


@pytest.mark.asyncio
async def test_a2_same_trace_fifo_init_before_next_op():
    """改前红（无链 API）：同 trace 的 INIT 未完，后续 PENDING 必须排队而非并发超车。"""
    order_log = []

    def _slow_init(_od):
        time.sleep(0.12)
        order_log.append("init")
        return True

    def _pending(_od, _eid, _qty=None):
        order_log.append("pending")

    ex = object.__new__(OrderExecutor)
    ex._order_store = object()  # 非 None 即可，链机制不直连存储

    t1 = ex._enqueue_persist(TRACE, _slow_init, _order())
    t2 = ex._enqueue_persist(TRACE, _pending, _order(), "7788", 0.01)
    await t1
    await t2
    assert order_log == ["init", "pending"], f"落库顺序倒置：{order_log}"


@pytest.mark.asyncio
async def test_a3a_init_failure_is_compensated_once():
    """改前红（无链 API）：落盘失败必须补写一次（失败补写语义）。"""
    attempts = []

    def _flaky(_od):
        attempts.append(1)
        return len(attempts) >= 2  # 第一次失败，补写成功

    ex = object.__new__(OrderExecutor)
    ex._order_store = object()
    task = ex._enqueue_persist(TRACE, _flaky, _order())
    await task
    assert len(attempts) == 2, f"失败补写未生效：attempts={len(attempts)}"


def test_a3b_persist_init_reports_failure():
    """改前红：`_persist_order_init` 异常时返回 None，链无法识别失败（需 False）。"""

    class _BoomStore:
        def create_order(self, _row):
            raise RuntimeError("disk full")

    ex = object.__new__(OrderExecutor)
    ex._order_store = _BoomStore()
    assert ex._persist_order_init(_order()) is False, "INIT 写库异常未上报失败"


# ═══════════════════════════════════════════════════════════════
# B. 源码门禁（AST，父提交红）
# ═══════════════════════════════════════════════════════════════

_BANNED = ("_persist_order_init", "_persist_order_pending",
           "_persist_order_rejected", "_persist_order_terminal")


def test_b1_hot_path_has_no_bare_sync_persist_calls():
    """改前红：三文件热路径存在 14 处裸同步 persist 调用（SQLite 直接跑在循环上）。"""
    offenders = []
    for rel in ("_executor.py", "_order_tracking.py", "_post_only_requote.py"):
        tree = ast.parse((_ENTRY_DIR / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr in _BANNED:
                offenders.append(f"{rel}:{node.lineno}:{f.attr}")
    assert offenders == [], f"热路径仍同步落盘（应走 _async 包装/链）：{offenders}"


def test_b2_prelude_enqueues_init_without_await():
    """改前红：`_prelude` 必须用 `_persist_order_init_async` 入队且不 await（解耦）。"""
    tree = ast.parse((_ENTRY_DIR / "_executor.py").read_text(encoding="utf-8"))
    prelude = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_prelude"
    )
    enqueue_calls = [
        n for n in ast.walk(prelude)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "_persist_order_init_async"
    ]
    awaited = [
        n for n in ast.walk(prelude)
        if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
        and isinstance(n.value.func, ast.Attribute)
        and n.value.func.attr.startswith("_persist_order_init")
    ]
    assert enqueue_calls, "_prelude 未走 INIT 异步入队"
    assert not awaited, "_prelude 仍在 await INIT 落盘（未与内存生命周期解耦）"


# ═══════════════════════════════════════════════════════════════
# C. 绿锚点（父树已绿，防新链破坏旧契约）
# ═══════════════════════════════════════════════════════════════

def test_c1_sync_context_keeps_legacy_semantics(tmp_path):
    """父绿锚点：无事件循环（脚本/同步调用）时落盘语义与改前一致。"""
    store = OrderStore(str(tmp_path / "orders.db"))
    try:
        host = object.__new__(OrderExecutor)
        host._order_store = store
        od = _order()
        host._persist_order_init(od)
        host._persist_order_pending(od, "7788", 0.01)
        row = store.get(TRACE)
        assert row["status"] == PersistedOrderStatus.PENDING.value
        assert row["exchange_order_id"] == "7788"
        assert float(row["quantity"]) == 0.01
    finally:
        store.close()


@pytest.mark.asyncio
async def test_c2_reject_async_contract_preserved(tmp_path):
    """父绿锚点：`_reject_order_async` await 返回时拒单已落库（REJECTED＋拒因）。"""
    store = OrderStore(str(tmp_path / "orders.db"))
    try:
        host = object.__new__(OrderExecutor)
        host._order_store = store
        host._order_queue = _Queue()
        host._lifecycle_manager = _Lifecycle()
        od = _order()
        host._persist_order_init(od)
        await host._reject_order_async("", od, status="rejected_by_cost")
        row = store.get(TRACE)
        assert row["status"] == PersistedOrderStatus.REJECTED.value
        assert "rejected_by_cost" in (row.get("reject_reason") or "")
    finally:
        store.close()
