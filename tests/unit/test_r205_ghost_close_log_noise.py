"""r205：Ghost close 延后日志降噪（持仓仍在时不刷 DEBUG，r200 语义不变）。

实盘 2026-12-25 15:31–17:58：XRP long 的 open 记录与交易所持仓（1 币）始终对得上，
但 grid 挂着一笔 reduceOnly 卖单 ⇒ `has_inflight_close` 恒真，`Ghost close deferred`
DEBUG 每 ~12s 一条（530+ 条）。持仓仍在时本轮根本不会判幽灵，延后判定无意义；
改为「先比持仓键，只有本会被判幽灵的记录才查在途平仓单并留日志」。
"""
import asyncio

from loguru import logger

from execution.order_executor._ghost_cleanup import GhostCleanupMixin


class _Host(GhostCleanupMixin):
    def __init__(self, db_open, live_orders):
        self.okx_client = type("C", (), {
            "get_orders": staticmethod(lambda: list(live_orders)),
        })()
        self.sqlite_storage = type("S", (), {
            "get_trade_records_by_status": staticmethod(lambda status: list(db_open)),
        })()
        self._active_orders = {}
        self.closed_groups = None

    def _get_positions_checked(self):
        return []

    async def _close_ghosts_with_bill_backfill(self, ghost_groups):
        self.closed_groups = dict(ghost_groups)
        return len(ghost_groups)


def _xrp_open():
    return {"id": "rec-xrp-1", "symbol": "XRP-USDT-SWAP", "side": "long",
            "quantity": "1.0", "filled_price": "0.82"}


def _xrp_reduceonly_sell():
    return {"ordId": "grid-sell-1", "instId": "XRP-USDT-SWAP", "side": "sell",
            "posSide": "long", "reduceOnly": True, "state": "live"}


def _run(host):
    records = []
    sink = logger.add(lambda m: records.append(m.record["message"]),
                      level="DEBUG", format="{message}")
    try:
        asyncio.run(host._cleanup_ghost_positions([], host.okx_pos_keys))
    finally:
        logger.remove(sink)
    return records


def test_position_present_with_pending_reduceonly_order_logs_nothing():
    """持仓仍在（key 命中）＋交易所挂着 reduceOnly 卖单：不延后、不打日志。"""
    host = _Host([_xrp_open()], [_xrp_reduceonly_sell()])
    host.okx_pos_keys = {"XRP-USDT-SWAP:long"}
    records = _run(host)
    assert [m for m in records if "Ghost close deferred" in m] == []
    assert host.closed_groups == {}


def test_position_missing_with_inflight_close_still_defers_and_logs():
    """持仓缺失且平仓单在途：仍须延后 ghost_close 并留一条日志（r200 语义）。"""
    host = _Host([_xrp_open()], [_xrp_reduceonly_sell()])
    host.okx_pos_keys = set()
    records = _run(host)
    deferred = [m for m in records if "Ghost close deferred" in m]
    assert len(deferred) == 1
    assert "rec-xrp-1" in deferred[0]
    assert host.closed_groups == {}
