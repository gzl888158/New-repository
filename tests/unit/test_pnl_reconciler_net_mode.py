"""PnL 对账 net_mode 兼容回归测试（2026-10-25 线上对账缺陷）。

覆盖：
- net_mode 平仓账单 subType=1/2（buy/sell），按「反向成交即平仓」方向语义匹配回填
- 开仓账单（方向相反、pnl=0、fee≠0）不得被误纳（net_mode 与双向持仓两种口径）
- 未匹配记录按原因分类聚合成单条 warning（no_bill_in_window / direction_mismatch / exception）
- get_all_bills_paginated 按 billId 去重，重复页零新增立即停止
"""

from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

import risk.pnl_reconciler as pnl_module
from core.okx_client import OKXClient
from risk.pnl_reconciler import PnLReconciler


def _make_reconciler(records, bills, update_side_effect=None):
    storage = Mock()
    storage.get_closed_records_missing_pnl = Mock(return_value=records)
    storage.update_trade_in_shard = Mock(side_effect=update_side_effect)
    okx = Mock()
    okx.get_all_bills_paginated = Mock(return_value=bills)
    return PnLReconciler(config={}, okx_client=okx, sqlite_storage=storage), storage


def _record(rec_id, symbol, side, close_dt, minutes_open=10):
    return {
        "id": rec_id,
        "symbol": symbol,
        "side": side,
        "price": 1.0,
        "quantity": 100,
        "leverage": 10,
        "margin": 5.0,
        "create_time": close_dt - timedelta(minutes=minutes_open),
        "close_time": close_dt,
        "exit_reason": "ghost_close",
        "_shard": "trade_records",
    }


def _bill(bill_id, symbol, side, ts, pnl="0", fee="0", subtype="1", fill_px="0", sz="0",
          pos_side="net"):
    return {
        "billId": bill_id,
        "instId": symbol,
        "side": side,
        "posSide": pos_side,
        "subType": subtype,
        "pnl": pnl,
        "fee": fee,
        "px": fill_px,
        "sz": sz,
        "ts": str(int(ts.timestamp() * 1000)),
    }


@pytest.mark.asyncio
async def test_net_mode_close_long_subtype2_backfills_pnl():
    """net_mode：平多账单 subType=2/side=sell（而非 5）→ 必须匹配并回填。"""
    close_dt = datetime.now() - timedelta(minutes=5)
    rec = _record("rec-long", "SUI-USDT-SWAP", "long", close_dt)
    bills = [_bill("b1", "SUI-USDT-SWAP", "sell", close_dt, pnl="-9.3614",
                   fee="-0.01", subtype="2", fill_px="1.9", sz="100")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 1
    assert result["failed"] == 0
    updates = storage.update_trade_in_shard.call_args[0][2]
    assert updates["pnl"] == pytest.approx(-9.3714)
    assert updates["fees"] == pytest.approx(0.01)
    assert updates["filled_price"] == pytest.approx(1.9)
    assert updates["exit_reason"] == "recovered_close"


@pytest.mark.asyncio
async def test_net_mode_close_short_subtype1_backfills_pnl():
    """net_mode：平空账单 subType=1/side=buy（而非 6）→ 必须匹配并回填。"""
    close_dt = datetime.now() - timedelta(minutes=4)
    rec = _record("rec-short", "BTC-USDT-SWAP", "short", close_dt)
    bills = [_bill("b2", "BTC-USDT-SWAP", "buy", close_dt, pnl="2.5",
                   fee="-0.02", subtype="1", fill_px="100", sz="10")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 1
    updates = storage.update_trade_in_shard.call_args[0][2]
    assert updates["pnl"] == pytest.approx(2.48)


@pytest.mark.asyncio
async def test_opening_bill_opposite_direction_not_included():
    """同一时间窗内的开仓账单（buy 开多，pnl=0/fee≠0）不得被聚合进平仓回填。"""
    close_dt = datetime.now() - timedelta(minutes=3)
    rec = _record("rec-open-mix", "ARB-USDT-SWAP", "long", close_dt)
    bills = [
        _bill("open", "ARB-USDT-SWAP", "buy", close_dt, pnl="0", fee="-0.05", subtype="1"),
        _bill("close", "ARB-USDT-SWAP", "sell", close_dt, pnl="-1.0", fee="-0.01", subtype="2"),
    ]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 1
    updates = storage.update_trade_in_shard.call_args[0][2]
    # 仅平仓账单入账：-1.0 + (-0.01)；开仓 fee -0.05 被方向语义排除
    assert updates["pnl"] == pytest.approx(-1.01)
    assert updates["fees"] == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_opening_bill_alone_yields_no_match():
    """只有开仓账单时 fail-closed：不回填、不计 corrected。"""
    close_dt = datetime.now() - timedelta(minutes=2)
    rec = _record("rec-open-only", "ETH-USDT-SWAP", "long", close_dt)
    bills = [_bill("open", "ETH-USDT-SWAP", "buy", close_dt, pnl="0", fee="-0.05", subtype="1")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 0
    assert result["failed"] == 1
    storage.update_trade_in_shard.assert_not_called()


@pytest.mark.asyncio
async def test_hedge_mode_opening_bill_not_treated_as_close():
    """双向持仓：buy+posSide=long 是开多（非平空），不得被误纳。"""
    close_dt = datetime.now() - timedelta(minutes=2)
    rec = _record("rec-hedge", "DOGE-USDT-SWAP", "short", close_dt)
    bills = [_bill("open", "DOGE-USDT-SWAP", "buy", close_dt, pnl="0", fee="-0.05",
                   subtype="3", pos_side="long")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 0
    assert result["failed"] == 1


@pytest.mark.asyncio
async def test_unmatched_failures_are_classified_in_single_warning(monkeypatch):
    """失败按原因分类计数并只输出一条聚合 warning。"""
    now = datetime.now()
    records = [
        _record("rec-a", "AAA-USDT-SWAP", "long", now - timedelta(minutes=5)),
        _record("rec-b", "BBB-USDT-SWAP", "long", now - timedelta(minutes=4)),
        _record("rec-c", "CCC-USDT-SWAP", "long", now - timedelta(minutes=3)),
    ]
    bills = [
        # BBB 同窗口只有反向、pnl≠0 的平仓账单（buy 平空）→ direction_mismatch
        _bill("b-bbb", "BBB-USDT-SWAP", "buy", now - timedelta(minutes=4),
              pnl="0.5", fee="-0.01", subtype="1"),
        # CCC 有可匹配平仓账单，但回写抛异常 → exception:RuntimeError
        _bill("b-ccc", "CCC-USDT-SWAP", "sell", now - timedelta(minutes=3),
              pnl="-1", fee="-0.01", subtype="2"),
    ]

    def _update(shard, rec_id, updates):
        if rec_id == "rec-c":
            raise RuntimeError("db write failed")

    reconciler, _ = _make_reconciler(records, bills, update_side_effect=_update)
    fake_logger = Mock()
    monkeypatch.setattr(pnl_module, "logger", fake_logger)

    result = await reconciler._reconcile_closed_records()

    assert result["failed"] == 3
    assert result["corrected"] == 0
    summary = [c.args[0] for c in fake_logger.warning.call_args_list
               if "Reconciler unmatched" in str(c.args[0])]
    assert len(summary) == 1
    text = summary[0]
    assert "no_bill_in_window=1" in text
    assert "direction_mismatch=1" in text
    assert "exception:RuntimeError=1" in text


@pytest.mark.asyncio
async def test_zero_pnl_net_mode_sell_not_treated_as_close():
    """net_mode：pnl=0/fee≠0 的 sell 可能只是开空，subType=2 不明确 → 丢弃不误纳。"""
    close_dt = datetime.now() - timedelta(minutes=3)
    rec = _record("rec-ambig", "SUI-USDT-SWAP", "long", close_dt)
    bills = [_bill("b-ambig", "SUI-USDT-SWAP", "sell", close_dt,
                   pnl="0", fee="-0.01", subtype="2")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 0
    assert result["failed"] == 1
    storage.update_trade_in_shard.assert_not_called()


@pytest.mark.asyncio
async def test_zero_pnl_explicit_close_subtype_still_backfills():
    """平价平仓：pnl=0/fee≠0 且 subType=5（明确平多）仍回填，net_pnl = fee。"""
    close_dt = datetime.now() - timedelta(minutes=2)
    rec = _record("rec-flat", "SUI-USDT-SWAP", "long", close_dt)
    bills = [_bill("b-flat", "SUI-USDT-SWAP", "sell", close_dt, pnl="0", fee="-0.01", subtype="5")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 1
    updates = storage.update_trade_in_shard.call_args[0][2]
    assert updates["pnl"] == pytest.approx(-0.01)


@pytest.mark.asyncio
async def test_nonzero_pnl_net_mode_sell_backfills():
    """pnl≠0 时 net_mode subType=2/sell 可可靠判为平多 → 回填 +1.48。"""
    close_dt = datetime.now() - timedelta(minutes=1)
    rec = _record("rec-pnl", "SUI-USDT-SWAP", "long", close_dt)
    bills = [_bill("b-pnl", "SUI-USDT-SWAP", "sell", close_dt, pnl="1.5", fee="-0.02", subtype="2")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 1
    updates = storage.update_trade_in_shard.call_args[0][2]
    assert updates["pnl"] == pytest.approx(1.48)
    assert updates["exit_reason"] == "recovered_close"


def _make_client(page_factory):
    client = object.__new__(OKXClient)
    calls = []

    def _get_bills(symbol=None, bill_type=None, limit=50, before=None, after=None):
        calls.append(before)
        return page_factory(before)

    client.get_bills = _get_bills
    return client, calls


def test_paginated_bills_dedup_and_stop_on_repeated_page():
    """同一页被 before 重复返回时：billId 去重 + 零新增立即停止。"""
    page = [{"billId": f"b{i}", "ts": "1000"} for i in range(100)]
    client, calls = _make_client(lambda before: list(page))

    out = client.get_all_bills_paginated(max_pages=10)

    assert len(out) == 100
    assert len({b["billId"] for b in out}) == 100
    assert len(calls) == 2  # 第二页零新增 → break，不会翻满 max_pages


def test_paginated_bills_overlapping_pages_no_duplicates():
    """相邻页存在重叠账单时，按 billId 去重且不重复入账。"""
    page1 = [{"billId": f"b{i}", "ts": "2000"} for i in range(100)]

    def _page(before):
        if before is None:
            return list(page1)
        # 第二页重复 1 条 + 99 条新账单，总长仍 100 触发继续翻页条件
        return [page1[-1]] + [{"billId": f"c{i}", "ts": "1900"} for i in range(99)]

    client, _ = _make_client(_page)

    out = client.get_all_bills_paginated(max_pages=3)

    ids = [b["billId"] for b in out]
    assert len(ids) == len(set(ids))
    assert len(out) == 199


def test_paginated_bills_fallback_key_when_bill_id_missing():
    """billId 缺失时用 (ts, instId, subType, tradeId) 组合去重。"""
    page = [{"ts": "1000", "instId": "A-USDT-SWAP", "subType": "2", "tradeId": "t1"}]
    client, _ = _make_client(lambda before: list(page) if before is None else None)

    out = client.get_all_bills_paginated(max_pages=3)

    assert len(out) == 1


def _bare_bill(bill_id, symbol, subtype, ts, pnl="0", fee="0", px="0", sz="0"):
    """线上实测账单形状：type=2 账单不下发 side/posSide，只有 subType(=下单方向) + px + pnl。"""
    return {
        "billId": bill_id, "instId": symbol, "instType": "SWAP", "type": "2",
        "subType": subtype, "pnl": pnl, "fee": fee, "px": px, "sz": sz,
        "ts": str(int(ts.timestamp() * 1000)),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("subtype,rec_side", [("2", "long"), ("1", "short")])
async def test_side_less_bill_uses_subtype_for_direction(subtype, rec_side):
    """无 side/posSide 时：pnl≠0 判定平仓，subType 是下单方向（sell=2 平多、buy=1 平空）。"""
    close_dt = datetime.now() - timedelta(minutes=6)
    rec = _record(f"rec-{rec_side}", "XRP-USDT-SWAP", rec_side, close_dt)
    bills = [_bare_bill("b-bare", "XRP-USDT-SWAP", subtype, close_dt,
                        pnl="-0.3758", fee="-0.0115", px="1.2828", sz="0.19")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 1, result
    updates = storage.update_trade_in_shard.call_args[0][2]
    assert updates["pnl"] == pytest.approx(-0.3873)
    assert updates["filled_price"] == pytest.approx(1.2828)
    assert updates["exit_reason"] == "recovered_close"


@pytest.mark.asyncio
async def test_side_less_opening_bill_is_not_recovered():
    """开仓账单同为 subType 1/2 但 pnl=0：方向无从判定，必须丢弃而不是当成平仓回填。"""
    close_dt = datetime.now() - timedelta(minutes=6)
    rec = _record("rec-open", "XRP-USDT-SWAP", "short", close_dt)
    bills = [_bare_bill("b-open", "XRP-USDT-SWAP", "2", close_dt,
                        pnl="0", fee="-0.0051", px="1.2828", sz="0.19")]
    reconciler, storage = _make_reconciler([rec], bills)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 0
    storage.update_trade_in_shard.assert_not_called()
