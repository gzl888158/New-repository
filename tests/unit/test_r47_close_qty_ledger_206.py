"""第47轮：#206 平仓裁剪后的**实发量**必须进账本，且静默夹量必须可见。

机制（顺序，不是判据）：`_prelude` 在 `:1969` 用**策略层请求量**落 INIT，`:1990` 才把
`fields["quantity"]` 裁成交易所实际剩余；提交成功后 `_persist_order_pending` 只回填
side/pos_side/order_type，**不回填 quantity**，巡检与终态迁移也只动 `filled_quantity`。
⇒ 账本 `orders.quantity` 永远停在"没提交过的那个数"（裁剪/指纹混淆/缩减复检三处都会造成分叉）。

修法沿用 PENDING 回填的既有语义（INIT 落盘时字段尚未定稿 → 受理时回填定稿值），把真正
`_submit_order` 出去的量一并回填；`raw_json` 保留原始请求量，两个数都可追。

判据（不放宽任何既有语义）：
1. 提交受理 ⇒ `orders.quantity` == 实发量，`raw_json` 仍 == 请求量，status/create_time/filled 不被越权改写；
2. 夹量发生 ⇒ 留痕从 INFO 升 WARNING（实盘取证里 INFO 等于没发生，这就是"静默"二字的由来）；
3. 裁到 0 而丢弃平仓 ⇒ 落非空 `reject_reason`（#142 口径：拒单必须可归因），仍走 INIT→REJECTED；
4. 未传实发量 / 未夹量 / 查询失败 fail-open ⇒ 不写库、不升 WARNING（既有语义一字不动）。
"""
import json

import pytest
from loguru import logger

from execution.order_executor import OrderExecutor
from execution.order_persistence import OrderStore, PersistedOrderStatus

# 复用同族既有 harness：同一套「只装配被测协作者」的口径，避免两套真相
from tests.unit.test_order_executor_rejection import _order_data, _prelude_host

TRACE = "evt-test-0001"
REQUESTED = 0.05
SUBMITTED = 0.008  # 交易所实际剩余（币）：ETH 侧 0.08 张 × ctVal 0.1 → 0.008 币
REQUESTED_TEXT = f"{REQUESTED:.6f}"
SUBMITTED_TEXT = f"{SUBMITTED:.6f}"


@pytest.fixture
def logs():
    """真实 loguru sink 抓行（#191 的教训：伪造断言只能证明测试自己）。"""
    lines = []

    def _sink(message):
        lines.append(message.record["level"].name + " | " + message.record["message"])

    sink_id = logger.add(_sink, level="DEBUG", enqueue=False)
    try:
        yield lines
    finally:
        logger.remove(sink_id)


def _init_row(store, trace_id=TRACE, quantity=REQUESTED):
    """走生产 INIT 落盘（`_persist_order_init`），不手搓行，避免"测试自己造字段"。"""
    executor = object.__new__(OrderExecutor)
    executor._order_store = store
    executor._persist_order_init(_order_data(trace_id=trace_id, quantity=quantity))
    return store.get(trace_id)


def _submit_host(store):
    """装配 `_record_successful_submit` 用到的协作者；持久化与 pending 回填走真身。"""
    executor = object.__new__(OrderExecutor)
    executor._order_store = store
    executor._events = []
    executor._active_orders = {}
    executor._idempotency_enabled = False
    executor._persist_active_orders = False
    executor.sqlite_storage = None
    executor._publish_event = lambda etype, payload: executor._events.append(payload)
    executor._reset_symbol_fail = lambda symbol, strategy_name: None
    return executor


def _record_submit(store, order_data, submitted_qty):
    host = _submit_host(store)
    # r152/L3：PENDING 落盘走串行链（同步上下文直调；异步上下文返回链任务，调用方 await）
    return host, host._record_successful_submit(
        order_data, order_data["symbol"], order_data["direction"],
        order_data.get("pos_side", ""), "sell", "market", order_data["signal_type"],
        order_data["strategy_name"], submitted_qty, order_data["price"],
        order_data["leverage"], True, "", "7788", 0.0,
    )


# ═══════════════════════════════════════════════════════════════
# A. 账本记实发量（提交受理 = PENDING 回填）
#    改前必红：A1 / A2 ／ 改前即绿（反向锚点）：A3 / A4
# ═══════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_a1_submitted_quantity_is_backfilled(tmp_path):
    """改前红：受理落盘后 `orders.quantity` 仍是策略请求量。"""
    store = OrderStore(str(tmp_path / "orders.db"))
    try:
        before = _init_row(store)
        assert float(before["quantity"]) == REQUESTED
        _, task = _record_submit(store, _order_data(), SUBMITTED)
        if task is not None:
            await task
        row = store.get(TRACE)
        assert float(row["quantity"]) == SUBMITTED, (
            f"#206 账本仍记请求量：quantity={row['quantity']} 实发={SUBMITTED}"
        )
        assert row["status"] == PersistedOrderStatus.PENDING.value
        assert row["exchange_order_id"] == "7788"
    finally:
        store.close()


def test_a2_requested_quantity_stays_recoverable(tmp_path):
    """改前红（本轮的"不覆盖"判据）：改写 quantity 的同时 raw_json 必须仍能还原请求量。

    只把实发量盖进 quantity 而丢掉请求量，等于把 #206 换成另一种不可归因。
    """
    store = OrderStore(str(tmp_path / "orders.db"))
    try:
        _init_row(store)
        _record_submit(store, _order_data(), SUBMITTED)
        row = store.get(TRACE)
        assert float(row["quantity"]) == SUBMITTED
        raw = row["raw"] or json.loads(row["raw_json"] or "{}")
        assert float(raw["quantity"]) == REQUESTED, f"请求量丢失：raw={raw.get('quantity')}"
    finally:
        store.close()


def test_a3_backfill_stays_narrow(tmp_path):
    """改前即绿（反向锚点）：回填只动 quantity，绝不越过状态机、绝不伪造成交量。"""
    store = OrderStore(str(tmp_path / "orders.db"))
    try:
        before = _init_row(store)
        assert store.transition_status(
            TRACE, PersistedOrderStatus.PENDING,
            exchange_order_id="7788", quantity=SUBMITTED,
        ) is True
        row = store.get(TRACE)
        assert float(row["quantity"]) == SUBMITTED
        assert row["create_time"] == before["create_time"], "回填不得改写创建时间"
        assert float(row["filled_quantity"]) == 0.0, "回填不得伪造成交量"
        assert row["status"] == PersistedOrderStatus.PENDING.value
    finally:
        store.close()


def test_a4_legacy_callers_write_nothing(tmp_path):
    """改前即绿（反向锚点）：不传实发量的旧调用不得被本轮改出副作用（None 不得写成 NULL）。"""
    store = OrderStore(str(tmp_path / "orders.db"))
    host = object.__new__(OrderExecutor)
    host._order_store = store
    try:
        _init_row(store)
        host._persist_order_pending(_order_data(), "7788")
        row = store.get(TRACE)
        assert row["quantity"] is not None, "缺省调用把 quantity 写成了 NULL"
        assert float(row["quantity"]) == REQUESTED
        assert row["status"] == PersistedOrderStatus.PENDING.value
        assert float(row["filled_quantity"]) == 0.0
    finally:
        store.close()


# ═══════════════════════════════════════════════════════════════
# B. 静默夹量 → 可见；零量丢弃 → 可归因
#    改前必红：B1 / B2 ／ 改前即绿（反向锚点）：B3 / B4
# ═══════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_b1_cap_notice_is_warning(tmp_path, logs):
    """改前红：夹量留痕在 INFO——实盘取证里 INFO 等于没发生（#206 的"静默"）。"""
    host = _cap_host([{"instId": "ETH-USDT-SWAP", "pos": "0.08", "posSide": "long"}])
    out = await host._cap_close_qty_to_exchange("ETH-USDT-SWAP", "long", REQUESTED)
    assert out == SUBMITTED
    hits = [l for l in logs if "cap close qty" in l]
    assert hits, f"裁剪未留痕：{logs[-5:]}"
    assert hits[0].startswith("WARNING"), f"夹量留痕级别过低（#206）：{hits[0]}"
    assert REQUESTED_TEXT in hits[0] and SUBMITTED_TEXT in hits[0], (
        f"留痕必须同时带请求量与实发量：{hits[0]}"
    )


@pytest.mark.asyncio
async def test_b2_zero_cut_records_reject_reason(tmp_path, monkeypatch):
    """改前红：裁到 0 被丢弃的平仓只留 REJECTED、不留原因——#142 口径漏了这条出口。"""
    monkeypatch.chdir(tmp_path)  # close_reject_events.jsonl 相对 data/ 落 tmp，不写实盘 data/
    store = OrderStore(str(tmp_path / "orders.db"))
    executor = _prelude_host(store, cap_qty=0.0)
    try:
        assert await executor._prelude(_order_data()) is None
        row = store.get(TRACE)
        assert row["status"] == PersistedOrderStatus.REJECTED.value
        reason = str(row.get("reject_reason") or "")
        assert reason, f"零量丢弃未落拒因（#142 口径）：{row.get('reject_reason')!r}"
        assert "qty" in reason.lower() or "position" in reason.lower(), f"拒因不可归因：{reason}"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_b3_larger_position_stays_quiet(tmp_path, logs):
    """改前即绿（反向锚点）：交易所剩余更大 ⇒ 不夹量，也就不该有任何夹量留痕。"""
    host = _cap_host([{"instId": "ETH-USDT-SWAP", "pos": "10", "posSide": "long"}], coins=1.0)
    out = await host._cap_close_qty_to_exchange("ETH-USDT-SWAP", "long", REQUESTED)
    assert out == REQUESTED
    assert [l for l in logs if "cap close qty" in l] == []


@pytest.mark.asyncio
async def test_b4_query_failure_fail_open_quiet(tmp_path, logs):
    """改前即绿（反向锚点）：查询异常仍返回原量且只留 debug——本轮不动 fail-open。"""
    host = object.__new__(OrderExecutor)
    host.config = {}
    from unittest.mock import MagicMock

    host._get_positions_checked = MagicMock(side_effect=RuntimeError("boom"))
    out = await host._cap_close_qty_to_exchange("ETH-USDT-SWAP", "long", REQUESTED)
    assert out == REQUESTED
    assert [l for l in logs if "CLOSE-QTY" in l and l.startswith(("WARNING", "ERROR"))] == []


def _cap_host(positions, coins=SUBMITTED):
    """装配真实裁剪逻辑所需的最小协作者（走 `_close_qty_guard` 的生产路径，不打桩裁剪本身）。"""
    from unittest.mock import MagicMock

    host = object.__new__(OrderExecutor)
    host.config = {}
    host._get_positions_checked = MagicMock(return_value=positions)
    host._contracts_to_coins_checked = MagicMock(return_value=coins)
    return host
