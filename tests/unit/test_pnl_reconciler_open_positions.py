"""PnLReconciler._reconcile_open_positions 数量聚合对账测试（止血项1：统一持仓真相）。

口径：交易所 (symbol, side) 净持仓（张 × ctVal → 币数）为准，本地 open 记录按 (symbol, side) 聚合。
- 交易所无该方向持仓 → 整组 ghost_close（需连续两轮确认，过滤在途订单/瞬时缺数）
- 本地聚合量 > 交易所净量 → 超额按 create_time FIFO ghost_close，单条超过超额则跳过不误关
- 本地聚合量 < 交易所净量 → 仅告警不动库（欠账方向误关会杀真实持仓）
- manual_close 记录不入账也不清理
- API 失败（None）→ fail-closed 不动库
- 交易所 pos（张）必须经 contracts_to_coins（ctVal）换算后再与本地币数比较
"""

from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from risk.pnl_reconciler import PnLReconciler


def _rec(rec_id, symbol, side, qty, minutes_ago=60, exit_reason=None):
    return {
        "id": rec_id,
        "symbol": symbol,
        "side": side,
        "quantity": qty,
        "price": 1.0,
        "create_time": (datetime.now() - timedelta(minutes=minutes_ago)).isoformat(),
        "exit_reason": exit_reason,
    }


def _pos(symbol, side, contracts):
    return {"instId": symbol, "posSide": side, "pos": str(contracts)}


def _make(open_records, positions, ct_val=1.0):
    storage = Mock()
    storage.get_all_open_records = Mock(return_value=open_records)
    storage.update_trade_record = Mock()
    okx = Mock()
    okx.get_positions_checked = Mock(return_value=positions)
    okx.contracts_to_coins = Mock(side_effect=lambda symbol, qty: qty * ct_val)
    reconciler = PnLReconciler(config={}, okx_client=okx, sqlite_storage=storage)
    return reconciler, storage, okx


def _closed_ids(storage):
    return [c.args[0] for c in storage.update_trade_record.call_args_list]


@pytest.mark.asyncio
async def test_api_failure_is_fail_closed():
    """get_positions_checked 返回 None → 不动库，返回 error。"""
    records = [_rec("r1", "SUI-USDT-SWAP", "short", 26)]
    reconciler, storage, okx = _make(records, [])
    okx.get_positions_checked = Mock(return_value=None)

    result = await reconciler._reconcile_open_positions()

    assert result["error"] == "okx_positions_none"
    storage.update_trade_record.assert_not_called()


@pytest.mark.asyncio
async def test_matching_quantity_no_action():
    """本地聚合量 == 交易所净量 → 不动库、不告警漂移。"""
    records = [_rec("r1", "SUI-USDT-SWAP", "short", 10, 60),
               _rec("r2", "SUI-USDT-SWAP", "short", 9, 30)]
    reconciler, storage, _ = _make(records, [_pos("SUI-USDT-SWAP", "short", 19)])

    result = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 0
    storage.update_trade_record.assert_not_called()


@pytest.mark.asyncio
async def test_first_cycle_only_records_drift_no_write():
    """本地 > 交易所：首轮仅记录漂移计数，不动库（过滤在途订单）。"""
    records = [_rec("r1", "SUI-USDT-SWAP", "short", 10, 60),
               _rec("r2", "SUI-USDT-SWAP", "short", 9, 30)]
    reconciler, storage, _ = _make(records, [_pos("SUI-USDT-SWAP", "short", 10)])

    result = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 0
    storage.update_trade_record.assert_not_called()
    assert reconciler._qty_drift_cycles.get(("SUI-USDT-SWAP", "short")) == 1


@pytest.mark.asyncio
async def test_excess_closed_fifo_on_second_cycle():
    """第二轮确认后：超额按 create_time FIFO 关闭，保留较新层级；pnl 留空待账单回填。"""
    records = [_rec("r-old", "SUI-USDT-SWAP", "short", 10, 60),
               _rec("r-mid", "SUI-USDT-SWAP", "short", 9, 30),
               _rec("r-new", "SUI-USDT-SWAP", "short", 26, 10)]
    reconciler, storage, _ = _make(records, [_pos("SUI-USDT-SWAP", "short", 20)])

    await reconciler._reconcile_open_positions()  # 首轮：仅计数
    result = await reconciler._reconcile_open_positions()  # 次轮：清理

    # local=45, exch=20, excess=25：r-old(10)、r-mid(9) 关闭后 excess=6，r-new(26)>6 跳过
    assert result["ghost_positions_cleaned"] == 2
    assert _closed_ids(storage) == ["r-old", "r-mid"]
    updates = storage.update_trade_record.call_args_list[0].args[1]
    assert updates["status"] == "closed"
    assert updates["exit_reason"] == "ghost_close"
    assert "pnl" not in updates  # pnl 保持 null 待 bills 回填
    # 清理后漂移计数已重置
    assert ("SUI-USDT-SWAP", "short") not in reconciler._qty_drift_cycles


@pytest.mark.asyncio
async def test_oversize_single_record_skipped_not_closed():
    """单条记录数量超过超额 → 跳过不关（避免把真实持仓误标 closed），漂移下轮继续观察。"""
    records = [_rec("r-big", "SUI-USDT-SWAP", "short", 60, 60)]
    reconciler, storage, _ = _make(records, [_pos("SUI-USDT-SWAP", "short", 20)])

    await reconciler._reconcile_open_positions()
    result = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 0
    storage.update_trade_record.assert_not_called()


@pytest.mark.asyncio
async def test_side_mismatch_detected_despite_same_symbol():
    """交易所只有 short 持仓时，本地 long open 记录不得因 symbol 相同而豁免（旧 symbol 口径漏检）。"""
    records = [_rec("r-long", "SUI-USDT-SWAP", "long", 10, 60)]
    reconciler, storage, _ = _make(records, [_pos("SUI-USDT-SWAP", "short", 20)])

    await reconciler._reconcile_open_positions()
    result = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 1
    assert _closed_ids(storage) == ["r-long"]


@pytest.mark.asyncio
async def test_full_ghost_group_closed_on_second_cycle():
    """交易所无任何持仓：整组 ghost_close（buy/sell 方向归一化为 long/short 参与聚合）。"""
    records = [_rec("r1", "XRP-USDT-SWAP", "sell", 8, 60),
               _rec("r2", "XRP-USDT-SWAP", "sell", 7, 30)]
    reconciler, storage, _ = _make(records, [])

    await reconciler._reconcile_open_positions()
    result = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 2
    assert set(_closed_ids(storage)) == {"r1", "r2"}


@pytest.mark.asyncio
async def test_manual_close_records_skipped_and_not_counted():
    """exit_reason=manual_close 的 open 记录不入聚合也不清理（保留人工核对）。"""
    records = [_rec("r-manual", "SUI-USDT-SWAP", "short", 26, 60, exit_reason="manual_close")]
    reconciler, storage, _ = _make(records, [])

    result = await reconciler._reconcile_open_positions()
    result2 = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 0
    assert result2["ghost_positions_cleaned"] == 0
    storage.update_trade_record.assert_not_called()


@pytest.mark.asyncio
async def test_ctval_conversion_applied():
    """交易所 pos 为张数：ctVal=10 时 2 张 = 20 币，本地 19 < 20 → 欠账告警不动库。"""
    records = [_rec("r1", "XRP-USDT-SWAP", "short", 19, 60)]
    reconciler, storage, okx = _make(records, [_pos("XRP-USDT-SWAP", "short", 2)], ct_val=10.0)

    result = await reconciler._reconcile_open_positions()
    result2 = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 0
    assert result2["ghost_positions_cleaned"] == 0
    storage.update_trade_record.assert_not_called()
    okx.contracts_to_coins.assert_called_with("XRP-USDT-SWAP", 2.0)


@pytest.mark.asyncio
async def test_local_under_exchange_only_warns_no_write():
    """本地聚合量 < 交易所净量（欠账方向）→ 仅告警，绝不动库。"""
    records = [_rec("r1", "SUI-USDT-SWAP", "short", 10, 60)]
    reconciler, storage, _ = _make(records, [_pos("SUI-USDT-SWAP", "short", 30)])

    result = await reconciler._reconcile_open_positions()

    assert result["ghost_positions_cleaned"] == 0
    storage.update_trade_record.assert_not_called()
    assert ("SUI-USDT-SWAP", "short") not in reconciler._qty_drift_cycles


@pytest.mark.asyncio
async def test_drift_counter_resets_when_quantity_converges():
    """漂移首轮计数后数量收敛（在途订单成交入账）→ 计数清零，不误关。"""
    records = [_rec("r1", "SUI-USDT-SWAP", "short", 10, 60),
               _rec("r2", "SUI-USDT-SWAP", "short", 9, 30)]
    reconciler, storage, okx = _make(records, [_pos("SUI-USDT-SWAP", "short", 10)])
    await reconciler._reconcile_open_positions()  # 首轮漂移计数=1
    assert reconciler._qty_drift_cycles.get(("SUI-USDT-SWAP", "short")) == 1

    okx.get_positions_checked = Mock(return_value=[_pos("SUI-USDT-SWAP", "short", 19)])
    result = await reconciler._reconcile_open_positions()  # 数量收敛

    assert result["ghost_positions_cleaned"] == 0
    assert ("SUI-USDT-SWAP", "short") not in reconciler._qty_drift_cycles
