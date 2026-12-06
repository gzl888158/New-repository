"""账单认领上限（target_sz）：一条记录只领走自己那部分平仓量。

历史事故（Task #37）：match_bills 会把时间窗内**所有**同标的同方向账单一次性返回给一条记录，
而 ghost 路径的窗口是 [create_time−60s, now]（数小时宽）、grid 各层级又共用一个聚合持仓，
于是 FIFO 最早的记录吞掉全部账单（实测日志 "aggregated 10 bills"），其余记录只能落
pnl=0 的 ghost_close —— 这就是 ghost_close 7 天 80 笔、账单只命中 6 笔的主因。

口径：账单 sz 是张数、trade_records.quantity 是币数，上限必须先经 ctVal 换算；
换算不出来时返回 None，退化成旧的「窗口内全收」，宁可不封顶也不误删合法的多笔部分成交。
"""

from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from execution.order_executor._ghost_bill_backfill import GhostBillBackfillMixin
from kernel.pnl_bill_matching import match_bills
from risk.pnl_reconciler import PnLReconciler

T0 = datetime.now()


def _cand(minutes_after_t0, sz, pnl=1.0, side="long", inst="XRP-USDT-SWAP"):
    """构造 Candidate：(instId, 被平方向, 时间, pnl, fee, px, 张数)。"""
    return (inst, side, T0 + timedelta(minutes=minutes_after_t0), pnl, 0.0, 2.0, sz)


def _match(cands, target=None, anchor=None, consumed=None):
    return match_bills(cands, consumed or set(), "XRP-USDT-SWAP", "long", None,
                       T0 + timedelta(hours=6), target_sz=target,
                       anchor=anchor or T0)


# ═══════════════════════════════════════════════════════════════
# kernel 层：上限累加语义
# ═══════════════════════════════════════════════════════════════


def test_without_target_keeps_absorbing_whole_window():
    """未给 target_sz → 窗口内全收（换算失败时的 fail-open 口径，不得静默收紧）。"""
    idxs, reason = _match([_cand(0, 10), _cand(1, 10), _cand(2, 10)])
    assert idxs == [0, 1, 2]
    assert reason is None


def test_target_stops_at_own_size_and_leaves_rest():
    """target=10 张：三条各 10 张的账单只领最近的一条，余下两条留给别的记录。"""
    cands = [_cand(0, 10, pnl=1.0), _cand(1, 10, pnl=2.0), _cand(2, 10, pnl=3.0)]
    idxs, _ = _match(cands, target=10.0)
    assert idxs == [0]
    assert cands[idxs[0]][3] == 1.0


def test_anchor_selects_the_cluster_nearest_the_real_close():
    """anchor 决定取哪一组：真实 close_time 在窗口尾段时取离它最近的账单，而非最早的。"""
    cands = [_cand(0, 10, pnl=1.0), _cand(50, 10, pnl=2.0), _cand(100, 10, pnl=3.0)]
    idxs, _ = _match(cands, target=10.0, anchor=T0 + timedelta(minutes=95))
    assert idxs == [2]


def test_partial_fills_still_aggregate_up_to_target():
    """一次平仓被拆成 3 笔部分成交（4+4+4 张）：target=12 时三笔都要领，不得只认一笔。"""
    idxs, _ = _match([_cand(0, 4), _cand(1, 4), _cand(2, 4)], target=12.0)
    assert idxs == [0, 1, 2]


def test_oversized_single_bill_is_rejected_as_foreign():
    """单笔 50 张 >> target 10 张：外部整仓平仓不得整笔认领（r120：实测 151×/253× 吞掉跟单盈亏）。

    旧口径「至少领一笔」是 Task #37 为「记录数量陈旧」留的 fail-open，但它同时把别人的
    整仓平仓账单吸进本记录（+9.64 USDT 虚增）。现在超限直接判无法归因，交对账兜底。
    """
    idxs, reason = _match([_cand(0, 50)], target=10.0)
    assert idxs == []
    assert reason == "bill_size_mismatch"


def test_mild_rounding_overshoot_is_tolerated():
    """正常成交的取整偏差（10.05 张 vs target 10）仍在容差内，不得误杀。"""
    idxs, reason = _match([_cand(0, 10.05)], target=10.0)
    assert idxs == [0]
    assert reason is None


def test_oversized_bill_is_skipped_while_legit_neighbor_is_taken():
    """最近的一笔是外部整仓（50 张），稍远的合法账单（10 张）仍应被认领。"""
    cands = [_cand(0, 50, pnl=9.9), _cand(5, 10, pnl=1.0)]
    idxs, reason = _match(cands, target=10.0)
    assert idxs == [1]
    assert reason is None


def test_window_short_of_target_returns_everything():
    """窗口内账单总量不足 target（其余成交在窗外）→ 全收，不为凑数而丢弃。"""
    idxs, _ = _match([_cand(0, 3), _cand(1, 3)], target=100.0)
    assert idxs == [0, 1]


def test_consumed_bills_are_not_reoffered():
    """前一条记录领走的账单不再重复出现在后一条的候选里。"""
    cands = [_cand(0, 10), _cand(1, 10)]
    first, _ = _match(cands, target=10.0)
    second, reason = _match(cands, target=10.0, consumed=set(first))
    assert first == [0] and second == [1]
    assert reason is None


@pytest.mark.asyncio
async def test_conversion_failure_yields_no_target():
    """换算不出张数（instrument 缺失 / 数量为 0）→ None，即不封顶，绝不退化成「只领一笔」。"""
    reconciler = PnLReconciler(config={}, okx_client=Mock(), sqlite_storage=Mock())
    assert await reconciler._bill_size_target("XRP-USDT-SWAP", 1000.0) is None
    assert await reconciler._bill_size_target("XRP-USDT-SWAP", 0.0) is None


@pytest.mark.asyncio
async def test_size_target_converts_coins_to_contracts():
    """quantity=1000 币、ctVal=100 → 上限 10 张（单位混用会把上限算错 100 倍）。"""
    okx = Mock()
    okx.coin_to_contracts = Mock(side_effect=lambda symbol, q: q / 100.0)
    reconciler = PnLReconciler(config={}, okx_client=okx, sqlite_storage=Mock())
    assert await reconciler._bill_size_target("XRP-USDT-SWAP", 1000.0) == pytest.approx(10.0)


# ═══════════════════════════════════════════════════════════════
# 集成：ghost 组按层级分配账单，而不是最早一条吞掉全部
# ═══════════════════════════════════════════════════════════════


def _rec(rec_id, minutes_ago, qty_coins):
    return {
        "id": rec_id, "symbol": "XRP-USDT-SWAP", "side": "long", "quantity": qty_coins,
        "price": 2.0, "create_time": (T0 - timedelta(minutes=minutes_ago)).isoformat(),
        "exit_reason": None,
    }


def _close_bill(minutes_ago, pnl, sz_contracts):
    """OKX 平多账单（subType=5）；价格字段实测只有 px，无 fillPx/side/posSide。"""
    return {
        "instId": "XRP-USDT-SWAP", "type": "2", "subType": "5",
        "ts": str(int((T0 - timedelta(minutes=minutes_ago)).timestamp() * 1000)),
        "pnl": str(pnl), "fee": "0", "px": "2.0", "sz": str(sz_contracts),
    }


@pytest.mark.asyncio
async def test_ghost_layers_split_bills_instead_of_absorbing_them():
    """3 条 open 层级（各 1000 币 = 10 张，ctVal=100）对 3 笔各 10 张的平仓账单：
    每层只领自己那 10 张、pnl 一一对应。旧行为是最早一条独占 3 笔（pnl=6）、其余落 ghost_close。"""
    records = [_rec("r-old", 200, 1000), _rec("r-mid", 150, 1000), _rec("r-new", 100, 1000)]
    storage = Mock()
    storage.get_all_open_records = Mock(return_value=records)
    storage.update_trade_record = Mock()
    okx = Mock()
    okx.get_positions_checked = Mock(return_value=[])  # 交易所已无持仓 → 整组幽灵
    okx.contracts_to_coins = Mock(side_effect=lambda s, q: q * 100.0)
    okx.coin_to_contracts = Mock(side_effect=lambda s, q: q / 100.0)
    okx.get_all_bills_paginated = Mock(return_value=[
        _close_bill(80, 1.0, 10), _close_bill(60, 2.0, 10), _close_bill(40, 3.0, 10),
    ])

    reconciler = PnLReconciler(config={}, okx_client=okx, sqlite_storage=storage)
    await reconciler._reconcile_open_positions()  # 首轮仅记漂移
    storage.update_trade_record.reset_mock()
    result = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 3
    assert result["bill_recovered"] == 3  # 旧行为这里只有 1
    written = {c.args[0]: c.args[1] for c in storage.update_trade_record.call_args_list}
    assert {round(w["pnl"], 6) for w in written.values()} == {1.0, 2.0, 3.0}
    assert all(w["exit_reason"] == "recovered_close" for w in written.values())


@pytest.mark.asyncio
async def test_ghost_layer_still_absorbs_all_when_conversion_unavailable():
    """拿不到 ctVal 时不封顶：宁可让最早一条把账单都领走（旧口径），也不能因上限=0 而全部漏配。"""
    records = [_rec("r-old", 200, 1000), _rec("r-mid", 150, 1000)]
    storage = Mock()
    storage.get_all_open_records = Mock(return_value=records)
    storage.update_trade_record = Mock()
    okx = Mock()
    okx.get_positions_checked = Mock(return_value=[])
    okx.contracts_to_coins = Mock(side_effect=lambda s, q: q * 100.0)
    okx.get_all_bills_paginated = Mock(return_value=[_close_bill(60, 2.0, 10)])

    reconciler = PnLReconciler(config={}, okx_client=okx, sqlite_storage=storage)
    await reconciler._reconcile_open_positions()
    storage.update_trade_record.reset_mock()
    result = await reconciler._reconcile_open_positions()

    assert result["bill_recovered"] == 1
    written = [c.args[1] for c in storage.update_trade_record.call_args_list]
    assert 2.0 in {round(w["pnl"], 6) for w in written if "pnl" in w}


# ═══════════════════════════════════════════════════════════════
# 同一条口径在 execution/order_executor/_ghost_bill_backfill.py 也有一份实现
# （O3 前置回填），那里还多一层 filtered→原始索引映射，一并锁住。
# ═══════════════════════════════════════════════════════════════


class _Host(GhostBillBackfillMixin):
    def __init__(self, okx_client, storage):
        self.okx_client = okx_client
        self.sqlite_storage = storage


def _exec_host(bills, ct_val=100.0):
    okx = Mock()
    okx.coin_to_contracts = Mock(side_effect=lambda s, q: q / ct_val)
    okx.get_all_bills_paginated = Mock(return_value=bills)
    storage = Mock()
    return _Host(okx, storage), storage


def _layer(rec_id, hours_ago, qty_coins):
    return {"id": rec_id, "symbol": "XRP-USDT-SWAP", "side": "buy", "quantity": qty_coins,
            "price": 2.0, "create_time": T0 - timedelta(hours=hours_ago)}


def _exec_bill(minutes_ago, pnl, sz_contracts):
    return {"instId": "XRP-USDT-SWAP", "type": "2", "subType": "5",
            "ts": str(int((T0 - timedelta(minutes=minutes_ago)).timestamp() * 1000)),
            "pnl": str(pnl), "fee": "0", "px": "2.0", "sz": str(sz_contracts)}


@pytest.mark.asyncio
async def test_executor_ghost_layers_split_bills_too():
    """O3 前置回填同样受认领上限约束：两条 10 张的层级各领各的账单，不再前者吞两笔、后者落 ghost。"""
    host, storage = _exec_host([_exec_bill(30, 1.0, 10), _exec_bill(20, 2.0, 10)])
    groups = {"XRP-USDT-SWAP:long": [_layer("L1", 4, 1000), _layer("L2", 3, 1000)]}

    await host._close_ghosts_with_bill_backfill(groups)

    written = {c.args[0]: c.args[1] for c in storage.update_trade_record.call_args_list}
    assert set(written) == {"L1", "L2"}
    assert {round(w["pnl"], 6) for w in written.values()} == {1.0, 2.0}
    assert all(w["exit_reason"] == "recovered_close" for w in written.values())


@pytest.mark.asyncio
async def test_consumed_persistent_still_blocks_reuse_across_rounds():
    """跨轮次去重不能被上限逻辑改坏：同一笔账单在下一轮不得再回填给别的记录（历史事故 SUI -9.55 回填 3 次）。"""
    host, storage = _exec_host([_exec_bill(30, -9.55, 10)])
    groups = {"XRP-USDT-SWAP:long": [_layer("L1", 4, 1000)]}
    await host._close_ghosts_with_bill_backfill(groups)
    storage.update_trade_record.reset_mock()

    await host._close_ghosts_with_bill_backfill({"XRP-USDT-SWAP:long": [_layer("L2", 4, 1000)]})

    written = [c.args[1] for c in storage.update_trade_record.call_args_list]
    assert written and written[0]["exit_reason"] == "ghost_close"
    assert written[0]["pnl"] == 0.0
