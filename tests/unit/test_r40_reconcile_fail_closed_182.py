# -*- coding: utf-8 -*-
"""第 40 轮 #182：对账不得把「交易所报错返回空列表」当成「交易所确无挂单」。

背景（实盘取证，`logs/main_stderr_20261119.log` / `..._20261120.log`）：
`OKXClient.get_orders()` 在 `code!="0"` 与 `except` 两条路径上都 `return []`，
调用方拿不到「问到了、确无挂单」与「根本没问到」的区别。而
`OrderStateSynchronizer._perform_reconciliation()` 的修复分支是拿这份列表当权威集：
本地 `_live_orders` 里只要不在该集合中，就被 `discard` 并把状态改成 `CANCELLED`。
两日实盘里 `Error getting pending orders`（HTTPSConnectionPool，代理抖动）出现 29 次，
即触发面每天约 15 次；同期 8 个周期真的发生了 `auto-repaired 1 orders`。
本轮把这些改成 fail-closed：查询未成功＝本轮挂单侧一律不写本地状态。

配套（同一文件同一口径族）：`_full_sync_positions()` 原先把持仓同步事件记到
`order_rest` 通道——既给持仓实体抬了「订单版本」，又用持仓的成功掩盖挂单查询的失败，
正好削弱本轮 guard 的可观测性；持仓通道归 `PositionManager` 所有，此处不再记账。
"""
import asyncio
import inspect
import time
from typing import Any, Dict, List, Optional

import pytest

from core.okx_client import OKXClient
from execution.order_synchronizer import (
    OrderInfo,
    OrderState,
    OrderStateSynchronizer,
    PositionInfo,
)

LIVE_ID = "1234567890"
OTHER_ID = "9876543210"
INST = "XRP-USDT-SWAP"


# ═══════════════════════════════════════════════════════════════════
# 夹具
# ═══════════════════════════════════════════════════════════════════

class _Client:
    """只暴露 #182 之后的对账契约：checked 出口 + 兼容旧出口。"""

    def __init__(self, orders: Optional[List[Dict[str, Any]]] = None,
                 positions: Optional[List[Dict[str, Any]]] = None,
                 orders_exc: Optional[BaseException] = None,
                 positions_exc: Optional[BaseException] = None):
        self._orders = orders
        self._positions = positions
        self._orders_exc = orders_exc
        self._positions_exc = positions_exc

    def get_orders_checked(self, inst_type: str = "SWAP"):
        if self._orders_exc:
            raise self._orders_exc
        return self._orders

    def get_positions_checked(self):
        if self._positions_exc:
            raise self._positions_exc
        return self._positions

    def get_orders(self, inst_type: str = "SWAP"):
        """旧出口：失败被压成 []（#182 的成因），全量同步仍在用它。"""
        orders = self.get_orders_checked(inst_type)
        return orders if orders is not None else []

    def get_positions(self):
        positions = self.get_positions_checked()
        return positions if positions is not None else []

    def get_order_history(self, limit: int = 50, state: str = "filled"):
        return []


def _synchronizer(client, auto_repair: bool = True) -> OrderStateSynchronizer:
    return OrderStateSynchronizer(
        {"execution": {"order_synchronizer": {"auto_repair": auto_repair}}},
        okx_client=client,
    )


def _seed_live_order(sync: OrderStateSynchronizer, order_id: str = LIVE_ID) -> OrderInfo:
    order = OrderInfo(order_id=order_id, symbol=INST, side="sell", pos_side="short",
                      order_type="limit", price=0.52, quantity=1.0,
                      state=OrderState.LIVE, create_time=time.time(),
                      update_time=time.time(), strategy="grid",
                      client_order_id=f"okxqt{order_id}")
    sync._orders[order_id] = order
    sync._live_orders.add(order_id)
    return order


def _seed_local_position(sync: OrderStateSynchronizer, qty: float = -0.13) -> PositionInfo:
    pos = PositionInfo(symbol=INST, pos_side="short", quantity=qty,
                       avg_price=0.52, last_update=time.time())
    sync._positions.setdefault(INST, {})["short"] = pos
    return pos


# ═══════════════════════════════════════════════════════════════════
# 1) 客户端契约：失败 ≠ 空仓
# ═══════════════════════════════════════════════════════════════════

def _client_returning(payload):
    client = object.__new__(OKXClient)

    def _make_request(method, path, params=None, body=None):
        if isinstance(payload, BaseException):
            raise payload
        return payload

    client._make_request = _make_request
    return client


@pytest.mark.parametrize("payload,expected", [
    ({"code": "0", "data": [{"ordId": LIVE_ID}]}, [{"ordId": LIVE_ID}]),
    ({"code": "0", "data": []}, []),                       # 问到了：确无挂单
    ({"code": "50011", "data": None}, None),               # 报错：没问到
    ({"code": "0"}, None),                                 # 缺 data：没问到
    ({"code": "0", "data": {"ordId": LIVE_ID}}, None),     # data 非列表：没问到
    (None, None),                                          # 请求返回空：没问到
])
def test_get_orders_checked_keeps_failure_apart_from_empty(payload, expected):
    got = _client_returning(payload).get_orders_checked()
    assert got == expected, f"checked 出口必须区分失败(None)与合法空列表([])，实得 {got!r}"


@pytest.mark.parametrize("payload", [
    {"code": "50011", "data": None}, {"code": "0"}, None, RuntimeError("boom"),
])
def test_get_orders_legacy_contract_is_unchanged(payload):
    """旧调用方仍拿到 []（不能因为新出口而改成 None，那会让全仓库的 `for od in get_orders()` 崩）。"""
    assert _client_returning(payload).get_orders() == []


def test_get_orders_checked_pair_mirrors_positions_pair():
    """持仓侧早有 `get_positions_checked`；挂单侧的孪生体必须同形（失败 None、成功列表）。"""
    src = inspect.getsource(OKXClient.get_orders_checked)
    assert "return None" in src and 'data["code"] == "0"' in src
    assert isinstance(OKXClient.get_positions_checked, type(OKXClient.get_orders_checked))


# ═══════════════════════════════════════════════════════════════════
# 2) 对账侧：没问到就不动本地状态
# ═══════════════════════════════════════════════════════════════════

async def test_flattened_failure_does_not_cancel_local_live_order():
    """核心红证：查询失败（checked 出口给 None）时，本地 LIVE 挂单必须原样保留。"""
    sync = _synchronizer(_Client(orders=None, positions=[]))
    order = _seed_live_order(sync)
    result = await sync._perform_reconciliation()

    assert order.state is OrderState.LIVE, "#182：交易所报错不得把本地挂单改判 CANCELLED"
    assert LIVE_ID in sync._live_orders, "#182：不得把在管挂单从 live 集合里丢掉"
    assert result.missing_exchange_orders == [], "未问到的轮次不该产出「交易所缺单」结论"


async def test_confirmed_empty_still_clears_the_ghost_order():
    """反向门禁：guard 不能变成「永不修复」——确无挂单（[]）时幽灵单照旧清理。"""
    sync = _synchronizer(_Client(orders=[], positions=[]))
    order = _seed_live_order(sync)
    result = await sync._perform_reconciliation()

    assert order.state is OrderState.CANCELLED
    assert LIVE_ID not in sync._live_orders
    assert result.missing_exchange_orders == [LIVE_ID]


async def test_query_failure_is_recorded_as_query_failed_receipt():
    sync = _synchronizer(_Client(orders=None, positions=[]))
    _seed_live_order(sync)
    result = await sync._perform_reconciliation()

    assert result.is_consistent is False
    entry = result.order_mismatches[0]
    assert entry["type"] == "query_failed"
    assert entry["error"], "#169 口径：error 字段不能是空串"
    assert result.orders_checked == 0, "没问到就不能声称核对过 N 笔"


async def test_network_error_keeps_the_exception_type_in_the_receipt():
    """代理抖动（HTTPSConnectionPool 型异常从 checked 出口抛出）也要留下类型名。"""
    sync = _synchronizer(_Client(orders_exc=ConnectionResetError("reset"), positions=[]))
    order = _seed_live_order(sync)
    result = await sync._perform_reconciliation()

    assert result.order_mismatches[0]["error"] == "ConnectionResetError: reset"
    assert order.state is OrderState.LIVE


async def test_timeout_error_still_attributable_with_empty_message():
    """`str(asyncio.TimeoutError())==""`——旧写法在这里会同时丢归因和丢保护。"""
    sync = _synchronizer(_Client(orders_exc=asyncio.TimeoutError(), positions=[]))
    order = _seed_live_order(sync)
    result = await sync._perform_reconciliation()

    assert result.order_mismatches[0]["error"] == "TimeoutError: "
    assert order.state is OrderState.LIVE


async def test_non_list_response_is_treated_as_abstain_not_as_empty():
    sync = _synchronizer(_Client(orders={"code": "50011"}, positions=[]))
    order = _seed_live_order(sync)
    result = await sync._perform_reconciliation()

    assert order.state is OrderState.LIVE
    assert result.order_mismatches[0]["type"] == "query_failed"


async def test_abstain_is_announced_when_repair_is_armed():
    """实盘指纹：保护真的生效时必须在日志里说出来，否则「没动」与「没接线」不可区分。"""
    records: List[str] = []
    sink_id = _add_sink(records)
    try:
        sync = _synchronizer(_Client(orders=None, positions=[]), auto_repair=True)
        _seed_live_order(sync)
        await sync._perform_reconciliation()
    finally:
        _remove_sink(sink_id)
    text = "".join(records)
    assert "#182 对账放弃挂单侧修复" in text, f"实得 {text!r}"
    assert "1 笔在管挂单状态保持不变" in text


async def test_abstain_is_silent_when_repair_is_disarmed():
    """auto_repair=False 时本来就不会写状态，不该冒领「本轮保护了我没做的事」。"""
    records: List[str] = []
    sink_id = _add_sink(records)
    try:
        sync = _synchronizer(_Client(orders=None, positions=[]), auto_repair=False)
        _seed_live_order(sync)
        await sync._perform_reconciliation()
    finally:
        _remove_sink(sink_id)
    assert "#182 对账放弃挂单侧修复" not in "".join(records)


async def test_failure_then_confirmed_sequence_cancels_only_once_confirmed():
    """连续周期的状态迁移：抖动轮不动，确认轮才动。"""
    sync = _synchronizer(_Client(orders=None, positions=[]))
    order = _seed_live_order(sync)
    await sync._perform_reconciliation()
    assert order.state is OrderState.LIVE

    sync.okx_client = _Client(orders=[], positions=[])
    await sync._perform_reconciliation()
    assert order.state is OrderState.CANCELLED


async def test_missing_order_on_exchange_is_not_mislabeled_by_a_repair_pass():
    """交易所仍在的挂单绝不能被改状态（反向：修复分支只动真差异）。"""
    sync = _synchronizer(_Client(orders=[{"ordId": LIVE_ID, "state": "live"}], positions=[]))
    order = _seed_live_order(sync)
    result = await sync._perform_reconciliation()

    assert order.state is OrderState.LIVE
    assert result.is_consistent is True


# ═══════════════════════════════════════════════════════════════════
# 3) 持仓侧同一口径：没问到 ≠ 一致
# ═══════════════════════════════════════════════════════════════════

async def test_position_query_failure_is_not_reported_as_consistent():
    """旧写法失败时直接跳过持仓段，result 会谎称一致（本轮把两个口径并齐）。"""
    sync = _synchronizer(_Client(orders=[], positions=None))
    _seed_live_order(sync)
    _seed_local_position(sync)
    result = await sync._perform_reconciliation()

    assert result.position_mismatches[0]["type"] == "query_failed"
    assert result.is_consistent is False
    assert result.positions_checked == 0


async def test_position_query_failure_writes_no_local_state():
    sync = _synchronizer(_Client(orders=[], positions=None))
    pos = _seed_local_position(sync, qty=-0.13)
    await sync._perform_reconciliation()
    assert pos.quantity == -0.13, "持仓侧同样不得在没问到时改本地数量"


async def test_confirmed_position_difference_is_still_repaired():
    sync = _synchronizer(_Client(orders=[], positions=[
        {"instId": INST, "posSide": "short", "pos": "-0.20"}]))
    pos = _seed_local_position(sync, qty=-0.13)
    result = await sync._perform_reconciliation()

    assert pos.quantity == pytest.approx(-0.20)
    assert result.position_mismatches[0]["type"] == "quantity_mismatch"


# ═══════════════════════════════════════════════════════════════════
# 4) 改前反证：旧写法确实会整批改判
# ═══════════════════════════════════════════════════════════════════

async def test_legacy_reconciler_mass_cancelled_on_flattened_error():
    """旧 `_perform_reconciliation`（`get_orders()` 返回 [] 即当权威集）的复刻：本地 LIVE 单被改判 CANCELLED。

    这条不是在测生产代码，而是把「为什么必须区分失败与空」钉成可执行证据——
    若有人把 checked 契约改回裸列表，上面第 2 节的红证会立刻变红。
    """
    orders: Dict[str, OrderInfo] = {
        LIVE_ID: OrderInfo(order_id=LIVE_ID, symbol=INST, side="sell", pos_side="short",
                           order_type="limit", price=0.52, quantity=1.0,
                           state=OrderState.LIVE, update_time=time.time()),
        OTHER_ID: OrderInfo(order_id=OTHER_ID, symbol=INST, side="sell", pos_side="short",
                            order_type="limit", price=0.51, quantity=1.0,
                            state=OrderState.LIVE, update_time=time.time()),
    }
    live: set = {LIVE_ID, OTHER_ID}

    exchange_orders = await asyncio.to_thread(_client_legacy_flattened)  # 网络错误 → []
    exchange_ids = {od.get("ordId") for od in exchange_orders}
    for local_id in list(live):
        if local_id not in exchange_ids:
            live.discard(local_id)
            orders[local_id].state = OrderState.CANCELLED

    assert exchange_orders == [], "旧出口：报错与空仓同为 []"
    assert live == set(), "复刻旧行为：两笔在管挂单全被判 CANCELLED"
    assert [o.state for o in orders.values()] == [OrderState.CANCELLED, OrderState.CANCELLED]


def _client_legacy_flattened():
    """旧 `OKXClient.get_orders` 的失败面：异常被吞、退化成 []。"""
    client = _client_returning(RuntimeError("HTTPSConnectionPool: Max retries exceeded"))
    return client.get_orders()


# ═══════════════════════════════════════════════════════════════════
# 5) 通道归属：持仓同步不再冒名 order_rest
# ═══════════════════════════════════════════════════════════════════

class _FakeEngine:
    def __init__(self):
        self.records: List[Dict[str, Any]] = []
        self.versions: List[Dict[str, Any]] = []

    def record_sync(self, channel, success=True, latency_ms=0.0,
                    data_age_seconds=0.0, entities=None, error=""):
        self.records.append({"channel": channel, "success": success,
                             "entities": list(entities or []), "error": error})

    def update_entity_version(self, entity, source="", exchange_ts=0.0):
        self.versions.append({"entity": entity, "source": source})


async def test_full_sync_positions_does_not_pollute_order_rest_channel():
    sync = _synchronizer(_Client(orders=[], positions=[
        {"instId": INST, "posSide": "short", "pos": "-0.13"}]))
    engine = _FakeEngine()
    sync._sync_engine = engine
    await sync._full_sync_positions()

    assert engine.records == [], "持仓同步事件不该再记到 order_rest（通道归 PositionManager）"
    assert engine.versions == [], "持仓实体不该被抬成 order_rest 的版本"


async def test_full_sync_orders_still_reports_order_rest():
    sync = _synchronizer(_Client(orders=[{"ordId": LIVE_ID, "state": "live"}], positions=[]))
    engine = _FakeEngine()
    sync._sync_engine = engine
    await sync._full_sync_orders()

    channels = [r["channel"] for r in engine.records]
    assert channels and set(channels) == {"order_rest"}
    assert LIVE_ID in engine.records[-1]["entities"]


async def test_reconciliation_uses_only_the_checked_contract():
    """防回归：对账段里不能再出现裸 `get_orders()` / `get_positions()` 调用。"""
    src = inspect.getsource(OrderStateSynchronizer._perform_reconciliation)
    assert "get_orders_checked" in src and "get_positions_checked" in src
    assert "okx_client.get_orders)" not in src, "裸出口会把失败压成 []，#182 复现"
    assert "okx_client.get_positions)" not in src


# ── loguru sink 辅助（与第 39 轮同法，只收集，不改实盘日志）──

def _add_sink(bucket: List[str]) -> int:
    from loguru import logger
    return logger.add(lambda msg: bucket.append(str(msg)), level="WARNING")


def _remove_sink(sink_id: int) -> None:
    from loguru import logger
    logger.remove(sink_id)
