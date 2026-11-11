"""O4a: post_only 入场单被交易所秒撤时按 fresh touch 重挂一次。
O4b: live post_only 入场挂单贴最新触价 amend（不改 ordId）。"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from execution.order_executor._post_only_requote import PostOnlyRequoteMixin


class _StubStorage:
    def __init__(self):
        self.updates = []
        self.saved = []

    def update_trade_record(self, rec_id, updates):
        self.updates.append((rec_id, updates))

    def save_trade_record(self, trade):
        self.saved.append(trade)


def _build_executor(bid, ask, place_result=None, order_info=None):
    ex = PostOnlyRequoteMixin()
    ex._active_orders = {}
    ex._o4_replace_cooldown = {}
    ex._o4_amend_cooldown = {}
    ex._deferred_conditional = {}
    ex._deferred_store = lambda: ex._deferred_conditional
    ex.sqlite_storage = _StubStorage()

    async def ticker(symbol):
        return {"bidPx": str(bid), "askPx": str(ask)}
    ex.okx_client = SimpleNamespace(get_ticker_async=ticker)
    if place_result is not None:
        # place_order is sync (run via to_thread) -> MagicMock returns it directly
        ex.okx_client.place_order = MagicMock(return_value=place_result)
    else:
        ex.okx_client.place_order = MagicMock(return_value={"ordId": "NEWID", "_failed": False})
    # amend_order is sync (run via to_thread) -> MagicMock；默认成功，失败用例自行覆盖
    ex.okx_client.amend_order = MagicMock(return_value={"ordId": "x", "sCode": "0"})

    ex._persist_active_order = MagicMock()
    ex._persist_order_pending = MagicMock()
    ex._defer_conditional = MagicMock()
    ex._save_entry_trade_record = MagicMock()
    return ex


def _order_info(**kw):
    base = {
        "symbol": "XRP-USDT-SWAP",
        "direction": "long",
        "side": "buy",
        "quantity": 10.0,
        "price": 1.30,
        "leverage": 10,
        "order_type": "post_only",
        "signal_type": "entry",
        "strategy_name": "grid",
        "trace_id": "t1",
        "pos_side": "long",
        "create_time": datetime.now() - timedelta(seconds=2),
        "reduce_only": False,
    }
    base.update(kw)
    return base


def test_replaces_instant_cancelled_post_only_entry():
    """秒撤 post_only 入场单 → 用 fresh ask 重挂并关闭旧记录。"""
    ex = _build_executor(bid=1.29, ask=1.30)
    info = _order_info(price=1.30)
    replaced = asyncio.run(ex._try_replace_post_only_on_instant_cancel("OLDID", info, "canceled"))
    assert replaced is True
    # 新订单登记到 _active_orders
    assert "NEWID" in ex._active_orders
    assert ex._active_orders["NEWID"]["_o4_replace_count"] == 1
    # 旧记录被关闭
    rec_id, upd = ex.sqlite_storage.updates[0]
    assert rec_id == "OLDID"
    assert upd["status"] == "closed"
    assert upd["exit_reason"] == "cancelled"
    # 重挂价格贴触价（long → bid）
    ex.okx_client.place_order.assert_called_once()
    kwargs = ex.okx_client.place_order.call_args.kwargs
    assert kwargs["order_type"] == "post_only"
    assert kwargs["price"] == 1.29
    assert kwargs["reduce_only"] is False


def test_skips_close_order():
    """平仓单（reduce_only）即使秒撤也不重挂。"""
    ex = _build_executor(bid=1.29, ask=1.30)
    info = _order_info(reduce_only=True, signal_type="close_position")
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("O", info, "canceled")) is False
    ex.okx_client.place_order.assert_not_called()


def test_skips_non_post_only():
    """非 post_only 不走重挂。"""
    ex = _build_executor(bid=1.29, ask=1.30)
    info = _order_info(order_type="limit")
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("O", info, "canceled")) is False
    ex.okx_client.place_order.assert_not_called()


def test_skips_failed_state():
    """state=failed 不重挂。"""
    ex = _build_executor(bid=1.29, ask=1.30)
    info = _order_info()
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("O", info, "failed")) is False


def test_skips_old_cancel():
    """存活超过 INSTANT_CANCEL_SEC 的普通撤单不重挂。"""
    ex = _build_executor(bid=1.29, ask=1.30)
    info = _order_info(create_time=datetime.now() - timedelta(seconds=60))
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("O", info, "canceled")) is False


def test_cooldown_blocks_second_replace():
    """同一 symbol 在冷却期内第二次秒撤不重挂。"""
    ex = _build_executor(bid=1.29, ask=1.30)
    info1 = _order_info()
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("O1", info1, "canceled")) is True
    info2 = _order_info()
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("O2", info2, "canceled")) is False


def test_replace_limit_blocks_loop():
    """已达每信号重挂上限（MAX_REPLACE_PER_SIGNAL=3）的订单不再重挂（防循环）。"""
    ex = _build_executor(bid=1.29, ask=1.30)
    info = _order_info(_o4_replace_count=3)
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("O", info, "canceled")) is False
    ex.okx_client.place_order.assert_not_called()


def test_second_replace_allowed_and_counted():
    """O4c: 第 2 次秒撤仍允许重挂，计数递增到 2。"""
    ex = _build_executor(bid=1.29, ask=1.30)
    info = _order_info(_o4_replace_count=1)
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("OLD2", info, "canceled")) is True
    assert ex._active_orders["NEWID"]["_o4_replace_count"] == 2


def test_place_failure_falls_back():
    """重挂下单失败 → 返回 False，回退原 cancelled 处理。"""
    ex = _build_executor(bid=1.29, ask=1.30, place_result={"_failed": True})
    info = _order_info()
    assert asyncio.run(ex._try_replace_post_only_on_instant_cancel("O", info, "canceled")) is False
    assert "NEWID" not in ex._active_orders
    assert ex.sqlite_storage.updates == []


# ────────────────────── O4b: live post_only 贴触价 amend ──────────────────────

def _aged(seconds=20):
    return datetime.now() - timedelta(seconds=seconds)


def test_amends_live_post_only_to_touch():
    """触价上移后 amend 跟随：long 旧价 1.30，bid/ask 漂到 1.31/1.32 → amend 到 1.31。"""
    ex = _build_executor(bid=1.31, ask=1.32)
    info = _order_info(price=1.30, create_time=_aged())
    ok = asyncio.run(ex._try_amend_post_only_to_touch("ORD1", info))
    assert ok is True
    ex.okx_client.amend_order.assert_called_once_with("XRP-USDT-SWAP", "ORD1", 1.31)
    assert info["price"] == 1.31
    ex._persist_active_order.assert_called_once()
    assert "XRP-USDT-SWAP" in ex._o4_amend_cooldown


def test_amend_crossed_short_uses_ask():
    """short 被穿越（bid >= 旧价）→ amend 到 fresh ask。"""
    ex = _build_executor(bid=1.20, ask=1.21)
    info = _order_info(
        direction="short", side="sell", price=1.20, pos_side="short",
        create_time=_aged(),
    )
    ok = asyncio.run(ex._try_amend_post_only_to_touch("ORD2", info))
    assert ok is True
    ex.okx_client.amend_order.assert_called_once_with("XRP-USDT-SWAP", "ORD2", 1.21)
    assert info["price"] == 1.21


def test_amend_skips_when_touch_unchanged():
    """触价未漂移（bid == 旧价）→ 不动，不发 amend。"""
    ex = _build_executor(bid=1.30, ask=1.31)
    info = _order_info(price=1.30, create_time=_aged())
    assert asyncio.run(ex._try_amend_post_only_to_touch("ORD3", info)) is False
    ex.okx_client.amend_order.assert_not_called()
    assert info["price"] == 1.30


def test_amend_skips_pending_tier():
    """等位挂单（pending_tier）不走 amend（其超时由 pending_timeout 治理）。"""
    ex = _build_executor(bid=1.31, ask=1.32)
    info = _order_info(price=1.30, pending_tier="T1", create_time=_aged())
    assert asyncio.run(ex._try_amend_post_only_to_touch("ORD4", info)) is False
    ex.okx_client.amend_order.assert_not_called()


def test_amend_skips_young_order():
    """存活 < AMEND_MIN_AGE_SEC 的新单不追价。"""
    ex = _build_executor(bid=1.31, ask=1.32)
    info = _order_info(price=1.30)  # create_time = now-2s
    assert asyncio.run(ex._try_amend_post_only_to_touch("ORD5", info)) is False
    ex.okx_client.amend_order.assert_not_called()


def test_amend_cooldown_blocks_second():
    """同 symbol 在 AMEND_COOLDOWN_SEC 内第二次 amend 被拦截。"""
    ex = _build_executor(bid=1.31, ask=1.32)
    info1 = _order_info(price=1.30, create_time=_aged())
    assert asyncio.run(ex._try_amend_post_only_to_touch("ORD6", info1)) is True
    info2 = _order_info(price=1.30, create_time=_aged())
    assert asyncio.run(ex._try_amend_post_only_to_touch("ORD7", info2)) is False
    ex.okx_client.amend_order.assert_called_once()


def test_amend_rejected_keeps_price():
    """amend 被拒（返回 None，如订单已终态）→ price 不变、不持久化。"""
    ex = _build_executor(bid=1.31, ask=1.32)
    ex.okx_client.amend_order = MagicMock(return_value=None)
    info = _order_info(price=1.30, create_time=_aged())
    assert asyncio.run(ex._try_amend_post_only_to_touch("ORD8", info)) is False
    assert info["price"] == 1.30
    ex._persist_active_order.assert_not_called()
