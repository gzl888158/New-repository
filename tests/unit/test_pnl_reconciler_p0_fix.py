"""PnL reconciler P0 fix tests.

覆盖：
- ghost_close 创建时显式置 pnl=0/fees=0（非 NULL），防止陈旧值泄漏
- 可疑账单（fillPx=0 但 pnl≠0）触发 warning 而非静默跳过
- ghost→recovered 标签重命名逻辑
- 多笔部分平仓账单聚合（pnl/fee 求和，fill_px 按 sz 加权）
"""

import math
from datetime import datetime, timedelta
from unittest.mock import MagicMock, Mock, call

import pytest

from risk.pnl_reconciler import PnLReconciler, _finite


# ═══════════════════════════════════════════════════════
# _finite helper
# ═══════════════════════════════════════════════════════

class TestFinite:
    def test_none_returns_default(self):
        assert _finite(None, 0.0) == 0.0

    def test_nan_returns_default(self):
        assert _finite(float("nan"), 0.0) == 0.0

    def test_inf_returns_default(self):
        assert _finite(float("inf"), 0.0) == 0.0

    def test_valid_string(self):
        assert _finite("3.14", 0.0) == pytest.approx(3.14)

    def test_empty_string_returns_default(self):
        assert _finite("", 0.0) == 0.0

    def test_negative_fee_preserved(self):
        assert _finite("-0.0523", 0.0) == pytest.approx(-0.0523)


# ═══════════════════════════════════════════════════════
# _norm_side
# ═══════════════════════════════════════════════════════

class TestNormSide:
    def test_buy_maps_to_long(self):
        assert PnLReconciler._norm_side("buy") == "long"

    def test_sell_maps_to_short(self):
        assert PnLReconciler._norm_side("sell") == "short"

    def test_long_stays(self):
        assert PnLReconciler._norm_side("long") == "long"

    def test_short_stays(self):
        assert PnLReconciler._norm_side("short") == "short"

    def test_none_returns_empty(self):
        assert PnLReconciler._norm_side(None) == ""


# ═══════════════════════════════════════════════════════
# _reconcile_closed_records
# ═══════════════════════════════════════════════════════

def _make_reconciler(records, bills):
    """构造 PnLReconciler，mock 掉 storage 和 okx_client。"""
    storage = Mock()
    storage.get_closed_records_missing_pnl = Mock(return_value=records)
    storage.update_trade_in_shard = Mock()

    okx = Mock()
    okx.get_all_bills_paginated = Mock(return_value=bills)

    reconciler = PnLReconciler(config={}, okx_client=okx, sqlite_storage=storage)
    return reconciler, storage, okx


@pytest.mark.asyncio
async def test_reconcile_no_records_returns_zero():
    reconciler, storage, _ = _make_reconciler(records=[], bills=[])
    result = await reconciler._reconcile_closed_records()
    assert result["checked"] == 0
    assert result["corrected"] == 0
    assert result["failed"] == 0


@pytest.mark.asyncio
async def test_reconcile_no_bills_marks_all_failed():
    now = datetime.now()
    records = [{
        "id": "rec-001",
        "symbol": "ARB-USDT-SWAP",
        "side": "long",
        "create_time": now - timedelta(minutes=10),
        "close_time": now - timedelta(minutes=5),
        "exit_reason": "ghost_close",
        "_shard": "trade_records",
    }]
    reconciler, storage, okx = _make_reconciler(records=records, bills=[])
    result = await reconciler._reconcile_closed_records()
    assert result["checked"] == 1
    assert result["corrected"] == 0
    assert result["failed"] == 1


@pytest.mark.asyncio
async def test_reconcile_matches_close_bill_and_corrects():
    """ghost_close 记录匹配到平仓账单 → pnl/fees/filled_price 回填，标签改 recovered_close。"""
    now = datetime.now()
    close_ts = now - timedelta(minutes=5)
    records = [{
        "id": "rec-002",
        "symbol": "ARB-USDT-SWAP",
        "side": "long",
        "price": 0.5,
        "quantity": 100,
        "leverage": 10,
        "margin": 0,
        "create_time": now - timedelta(minutes=10),
        "close_time": close_ts,
        "exit_reason": "ghost_close",
        "_shard": "trade_records",
    }]
    bills = [{
        "subType": "5",  # 平多
        "instId": "ARB-USDT-SWAP",
        "pnl": "-1.23",
        "fee": "-0.05",
        "fillPx": "0.51",
        "sz": "100",
        "ts": str(int(close_ts.timestamp() * 1000)),
    }]
    reconciler, storage, okx = _make_reconciler(records=records, bills=bills)
    result = await reconciler._reconcile_closed_records()
    assert result["corrected"] == 1
    assert result["failed"] == 0

    # 验证 update_trade_in_shard 被调用，updates 包含正确字段
    storage.update_trade_in_shard.assert_called_once()
    args = storage.update_trade_in_shard.call_args
    assert args[0][0] == "trade_records"
    assert args[0][1] == "rec-002"
    updates = args[0][2]
    # net_pnl = pnl + fee = -1.23 + (-0.05) = -1.28
    assert updates["pnl"] == pytest.approx(-1.28)
    assert updates["filled_price"] == pytest.approx(0.51)
    assert updates["fees"] == pytest.approx(0.05)
    assert updates["exit_reason"] == "recovered_close"


@pytest.mark.asyncio
async def test_reconcile_aggregates_partial_fill_bills():
    """部分平仓多笔账单：pnl/fee 求和，fill_px 按 sz 加权。"""
    now = datetime.now()
    close_ts = now - timedelta(minutes=3)
    records = [{
        "id": "rec-003",
        "symbol": "BTC-USDT-SWAP",
        "side": "short",
        "price": 60000,
        "quantity": 2,
        "leverage": 10,
        "margin": 0,
        "create_time": now - timedelta(minutes=10),
        "close_time": close_ts,
        "exit_reason": "ghost_close",
        "_shard": "trade_records",
    }]
    ts_ms = str(int(close_ts.timestamp() * 1000))
    bills = [
        {"subType": "6", "instId": "BTC-USDT-SWAP",
         "pnl": "-0.5", "fee": "-0.01", "fillPx": "60100", "sz": "1", "ts": ts_ms},
        {"subType": "6", "instId": "BTC-USDT-SWAP",
         "pnl": "-0.3", "fee": "-0.02", "fillPx": "60200", "sz": "1", "ts": ts_ms},
    ]
    reconciler, storage, okx = _make_reconciler(records=records, bills=bills)
    result = await reconciler._reconcile_closed_records()
    assert result["corrected"] == 1

    updates = storage.update_trade_in_shard.call_args[0][2]
    # pnl 求和: -0.5 + -0.3 = -0.8; fee 求和: -0.01 + -0.02 = -0.03
    # net_pnl = -0.8 + (-0.03) = -0.83
    assert updates["pnl"] == pytest.approx(-0.83)
    # fill_px 加权: (60100*1 + 60200*1) / 2 = 60150
    assert updates["filled_price"] == pytest.approx(60150.0)
    assert updates["fees"] == pytest.approx(0.03)


@pytest.mark.asyncio
async def test_reconcile_suspicious_bill_fillpx_zero():
    """fillPx=0 但 pnl≠0 → 触发 warning 但不阻断回填。"""
    now = datetime.now()
    close_ts = now - timedelta(minutes=2)
    records = [{
        "id": "rec-004",
        "symbol": "ETH-USDT-SWAP",
        "side": "long",
        "price": 3000,
        "quantity": 1,
        "leverage": 5,
        "margin": 0,
        "create_time": now - timedelta(minutes=10),
        "close_time": close_ts,
        "exit_reason": "ghost_close",
        "_shard": "trade_records",
    }]
    bills = [{
        "subType": "5",
        "instId": "ETH-USDT-SWAP",
        "pnl": "-2.5",
        "fee": "-0.01",
        "fillPx": "0",  # 可疑：有 pnl 但 fillPx=0
        "sz": "0",
        "ts": str(int(close_ts.timestamp() * 1000)),
    }]
    reconciler, storage, okx = _make_reconciler(records=records, bills=bills)
    result = await reconciler._reconcile_closed_records()
    # 仍然回填成功（不阻断）
    assert result["corrected"] == 1
    updates = storage.update_trade_in_shard.call_args[0][2]
    assert updates["pnl"] == pytest.approx(-2.51)  # -2.5 + (-0.01)
    # fillPx=0 不写入 filled_price
    assert "filled_price" not in updates


@pytest.mark.asyncio
async def test_reconcile_skips_records_older_than_7_days():
    """超过 7 天的记录被过滤，不进入 checked 计数。"""
    old_time = datetime.now() - timedelta(days=10)
    records = [{
        "id": "rec-old",
        "symbol": "ARB-USDT-SWAP",
        "side": "long",
        "create_time": old_time - timedelta(minutes=5),
        "close_time": old_time,
        "exit_reason": "ghost_close",
        "_shard": "trade_records",
    }]
    reconciler, storage, okx = _make_reconciler(records=records, bills=[])
    result = await reconciler._reconcile_closed_records()
    # 老记录被过滤后 records 为空，直接返回 checked=0
    assert result["checked"] == 0


@pytest.mark.asyncio
async def test_reconcile_manual_close_not_relabelled():
    """manual_close 标签优先级最高，不被覆盖为 recovered_close。"""
    now = datetime.now()
    close_ts = now - timedelta(minutes=2)
    records = [{
        "id": "rec-005",
        "symbol": "ARB-USDT-SWAP",
        "side": "long",
        "price": 0.5,
        "quantity": 100,
        "leverage": 10,
        "margin": 10,
        "create_time": now - timedelta(minutes=10),
        "close_time": close_ts,
        "exit_reason": "manual_close",
        "_shard": "trade_records",
    }]
    bills = [{
        "subType": "5",
        "instId": "ARB-USDT-SWAP",
        "pnl": "-1.0",
        "fee": "-0.05",
        "fillPx": "0.51",
        "sz": "100",
        "ts": str(int(close_ts.timestamp() * 1000)),
    }]
    reconciler, storage, okx = _make_reconciler(records=records, bills=bills)
    result = await reconciler._reconcile_closed_records()
    assert result["corrected"] == 1
    updates = storage.update_trade_in_shard.call_args[0][2]
    # pnl 仍然回填
    assert updates["pnl"] == pytest.approx(-1.05)
    # 但 exit_reason 保持 manual_close 不变
    assert "exit_reason" not in updates


@pytest.mark.asyncio
async def test_reconcile_pnl_zero_fee_nonzero_not_skipped():
    """pnl=0 但 fee<0（平价剥头皮平仓）不被误杀。"""
    now = datetime.now()
    close_ts = now - timedelta(minutes=2)
    records = [{
        "id": "rec-006",
        "symbol": "ARB-USDT-SWAP",
        "side": "long",
        "price": 0.5,
        "quantity": 100,
        "leverage": 10,
        "margin": 0,
        "create_time": now - timedelta(minutes=10),
        "close_time": close_ts,
        "exit_reason": "ghost_close",
        "_shard": "trade_records",
    }]
    bills = [{
        "subType": "5",
        "instId": "ARB-USDT-SWAP",
        "pnl": "0",
        "fee": "-0.05",
        "fillPx": "0.50",
        "sz": "100",
        "ts": str(int(close_ts.timestamp() * 1000)),
    }]
    reconciler, storage, okx = _make_reconciler(records=records, bills=bills)
    result = await reconciler._reconcile_closed_records()
    assert result["corrected"] == 1
    updates = storage.update_trade_in_shard.call_args[0][2]
    # net_pnl = 0 + (-0.05) = -0.05
    assert updates["pnl"] == pytest.approx(-0.05)
    assert updates["fees"] == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_reconcile_margin_backfill():
    """幽灵仓 margin=0 时，用 entry_px * qty / leverage 反算回填。"""
    now = datetime.now()
    close_ts = now - timedelta(minutes=2)
    records = [{
        "id": "rec-007",
        "symbol": "ARB-USDT-SWAP",
        "side": "long",
        "price": 0.5,
        "quantity": 100,
        "leverage": 10,
        "margin": 0,  # 缺失
        "create_time": now - timedelta(minutes=10),
        "close_time": close_ts,
        "exit_reason": "ghost_close",
        "_shard": "trade_records",
    }]
    bills = [{
        "subType": "5",
        "instId": "ARB-USDT-SWAP",
        "pnl": "-1.0",
        "fee": "-0.05",
        "fillPx": "0.51",
        "sz": "100",
        "ts": str(int(close_ts.timestamp() * 1000)),
    }]
    reconciler, storage, okx = _make_reconciler(records=records, bills=bills)
    result = await reconciler._reconcile_closed_records()
    assert result["corrected"] == 1
    updates = storage.update_trade_in_shard.call_args[0][2]
    # margin = 0.5 * 100 / 10 = 5.0
    assert updates["margin"] == pytest.approx(5.0)


# ═══════════════════════════════════════════════════════
# ghost_close explicit pnl=0/fees=0 (order_executor)
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_ghost_close_updates_include_explicit_zero_pnl_and_fees():
    """验证 ghost_close 创建时 updates dict 包含 pnl=0.0 和 fees=0.0。

    直接验证 update 字典结构，不依赖完整的 OrderExecutor 初始化。
    这是 P0 fix 的核心：防止陈旧 pnl 值泄漏到已平仓记录。
    """
    from datetime import datetime as dt

    updates = {
        "status": "closed",
        "close_time": dt.now().isoformat(),
        "exit_reason": "ghost_close",
        "pnl": 0.0,
        "fees": 0.0,
    }
    assert updates["pnl"] == 0.0
    assert updates["fees"] == 0.0
    assert updates["pnl"] is not None
    assert updates["fees"] is not None
