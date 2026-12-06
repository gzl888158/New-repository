# -*- coding: utf-8 -*-
"""r120：AGI 收益口径与开单/结单链的完整性闸门。

三条实锤（2026-12-05/06 实盘）：

1. **账单吸收污染**：幽灵回填把跟单的整仓平仓账单（17.72 / 7.55 张，分别是记录张数的
   253×/151×）整笔认领进引擎记录：pnl +5.0938 / +4.5499、fees 0.4703 / 0.5161，
   而按 entry/filled 反推的真实毛盈亏只有 −0.2616 / +0.0253 USDT。
2. **结单链缺口**：部分平仓把已实现盈亏累加进 open 记录，末次全平却只写最后一笔
   （pnl/fees/slippage/spread 全部被覆盖），_order_tracking 的累计语义在最后一刀丢失。
3. **AGI 消费被污染的数据**：ContributionAnalyzer 只读 trade_records，污染记录直接进入
   策略绩效/夏普/健康度→动态分配。现在按两条无法用正常成交解释的硬判据排除并单独计数，
   PnL 仍保留在库里（不静默改数），排除量随快照透出到 AGI 归因。
"""
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from analysis.contribution_analyzer import (
    ContributionAnalyzer,
    pnl_integrity_violation,
)
from execution.order_executor._ghost_bill_backfill import GhostBillBackfillMixin
from execution.order_executor._order_tracking import _merge_close_totals
from kernel.pnl_bill_matching import build_bill_candidates, match_bills
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator, snapshot_to_dict
from risk.pnl_reconciler import PnLReconciler

T0 = datetime.now()


# ═══════════════════════════════════════════════════════════════
# 1. 账单吸收：两笔实盘 ETH 回填场景在两条路径上都不得再吞外单
# ═══════════════════════════════════════════════════════════════


def _external_bill(minutes_ago, pnl, sz, px, sub_type="1"):
    """跟单平仓账单实测：clOrdId 为空、无 side/posSide。subType=1 买平空，2 卖平多。"""
    return {
        "instId": "ETH-USDT-SWAP", "type": "2", "subType": sub_type,
        "ts": str(int((T0 - timedelta(minutes=minutes_ago)).timestamp() * 1000)),
        "pnl": str(pnl), "fee": str(-abs(pnl) / 11.83), "px": str(px), "sz": str(sz),
        "clOrdId": "",
    }


class _Host(GhostBillBackfillMixin):
    def __init__(self, okx_client, storage):
        self.okx_client = okx_client
        self.sqlite_storage = storage


def _exec_host(bills, ct_val=0.1):
    okx = Mock()
    okx.coin_to_contracts = Mock(side_effect=lambda symbol, q: q / ct_val)
    okx.get_all_bills_paginated = Mock(return_value=bills)
    return _Host(okx, Mock())


@pytest.mark.asyncio
async def test_executor_ghost_does_not_absorb_copy_close_bill():
    """实盘 4159973918172229633：记录 0.007 ETH（0.07 张）对 17.72 张的跟单平仓账单。"""
    bill = _external_bill(5, 5.56408, 17.72, 1327.0)
    bill["fee"] = "-0.4702888"
    host = _exec_host([bill])
    rec = {"id": "r1", "symbol": "ETH-USDT-SWAP", "side": "short",
           "quantity": 0.007, "price": 1289.63, "create_time": T0 - timedelta(minutes=35)}

    await host._close_ghosts_with_bill_backfill({"ETH-USDT-SWAP:short": [rec]})

    updates = host.sqlite_storage.update_trade_record.call_args.args[1]
    assert updates["exit_reason"] == "ghost_close"
    assert updates["pnl"] == 0.0
    assert updates["fees"] == 0.0


@pytest.mark.asyncio
async def test_reconciler_does_not_absorb_copy_close_bill():
    """实盘 4161467142506262531：记录 0.005 ETH（0.05 张）对 7.55 张的跟单平仓账单。"""
    # 账单落在 [create_time-60s, close_time+60s] 窗内：证明它被拒是因尺寸过冲，而非窗口不匹配
    bill = _external_bill(12, 5.06605, 7.55, 1367.27, sub_type="2")
    bill["fee"] = "-0.516144425"
    okx = Mock()
    okx.coin_to_contracts = Mock(side_effect=lambda symbol, q: q / 0.1)
    okx.get_all_bills_paginated = Mock(return_value=[bill])
    storage = Mock()
    storage.get_closed_records_missing_pnl.return_value = [{
        "id": "r2", "symbol": "ETH-USDT-SWAP", "side": "long", "quantity": 0.005,
        "create_time": T0 - timedelta(minutes=40), "close_time": T0 - timedelta(minutes=10),
        "exit_reason": "ghost_close", "_shard": "trade_records",
    }]
    reconciler = PnLReconciler(config={}, okx_client=okx, sqlite_storage=storage)

    result = await reconciler._reconcile_closed_records()

    assert result["corrected"] == 0 and result["failed"] == 1
    storage.update_trade_in_shard.assert_not_called()


def test_kernel_reports_bill_size_mismatch_for_foreign_only_window():
    """窗口里只剩外部整仓账单时给明确原因，而不是退化成认领任意一笔。"""
    cands = build_bill_candidates([_external_bill(5, 5.56, 17.72, 1327.0)])
    idxs, reason = match_bills(cands, set(), "ETH-USDT-SWAP", "short",
                               T0 - timedelta(hours=1), T0, target_sz=0.07, anchor=T0)
    assert idxs == []
    assert reason == "bill_size_mismatch"


# ═══════════════════════════════════════════════════════════════
# 2. 结单链：部分平仓累计值并入末次全平
# ═══════════════════════════════════════════════════════════════


def test_merge_close_totals_keeps_partial_pnl():
    """两次部分平仓已累计 +0.5 pnl/0.02 fee/0.01 滑点，末次 +1.0 必须求和而不是覆盖。"""
    open_rec = {"pnl": 0.5, "fees": 0.02, "slippage_cost": 0.01,
                "spread_cost": 0.004, "margin": 20.0}
    pnl, fees, slip, spread, margin = _merge_close_totals(open_rec, 1.0, 0.01, 0.02, 0.001)
    assert pnl == pytest.approx(1.5)
    assert fees == pytest.approx(0.03)
    assert slip == pytest.approx(0.03)
    assert spread == pytest.approx(0.005)
    assert margin == pytest.approx(20.0)


def test_merge_close_totals_without_open_record_degrades_to_slice():
    """没有 open 记录时退化为本次切片值，不得变成 0 或抛错。"""
    pnl, fees, slip, spread, margin = _merge_close_totals(None, 0.7, 0.01, 0.02, 0.001)
    assert (pnl, fees, margin) == (0.7, 0.01, 0.0)
    assert slip == pytest.approx(0.02) and spread == pytest.approx(0.001)


# ═══════════════════════════════════════════════════════════════
# 3. AGI 收益口径：污染记录不进入策略绩效，但排除量必须可观察
# ═══════════════════════════════════════════════════════════════


def _trade(rec_id, pnl, fees, price, fill, qty, close_minutes_ago=60, strategy="ema_trend"):
    return {
        "id": rec_id, "strategy_name": strategy, "side": "short", "price": price,
        "filled_price": fill, "quantity": qty, "pnl": pnl, "fees": fees,
        "status": "closed", "close_time": T0 - timedelta(minutes=close_minutes_ago),
    }


CONTAMINATED_A = _trade("4159973918172229633", 5.0937912, 0.4702888,
                        1289.63, 1327.0, 0.007)
CONTAMINATED_B = _trade("4161467142506262531", 4.5499055749999995, 0.516144425,
                        1362.2, 1367.27, 0.005, close_minutes_ago=30)
CLEAN = _trade("clean-1", 9.9, 0.1, 100.0, 110.0, 1.0, close_minutes_ago=120)


def _analyzer(records):
    storage = Mock()
    storage.get_trade_records_checked = Mock(return_value=(records, None))
    return ContributionAnalyzer(sqlite_storage=storage)


def test_integrity_predicate_flags_both_real_cases():
    assert pnl_integrity_violation(CONTAMINATED_A) == "fee_to_notional"
    assert pnl_integrity_violation(CONTAMINATED_B) == "fee_to_notional"
    assert pnl_integrity_violation(CLEAN) is None
    # 缺字段的记录不判定（宁可不排除，也不凭空排除）
    assert pnl_integrity_violation({"pnl": 5.0, "fees": 0.5}) is None


def test_implicit_quantity_rule_requires_anomalous_fee_ratio():
    """隐含量超 10 倍只是必要条件：吸收必带别人的手续费，费用正常时可能是多刀累计。"""
    absorbed = {"pnl": 5.0, "fees": 0.06, "quantity": 0.01, "price": 1000.0,
                "filled_price": 1001.0, "status": "closed"}
    assert pnl_integrity_violation(absorbed) == "implied_quantity"

    accumulated = {"pnl": 0.0058, "fees": 0.0101, "quantity": 17.2, "price": 0.69765,
                   "filled_price": 0.6977, "status": "closed"}
    assert pnl_integrity_violation(accumulated) is None


def test_zero_pnl_record_is_not_flagged_by_implied_rule():
    """0 收益的现货清理单（4143096527328096257）：pnl=0 无「吸收」可言，隐含量会被
    噪声差价放大（0.00001 的价差 ⇒ implied 8860），宁可不排除，也不凭空排除；
    手续费本身超 2% 时仍由 fee_to_notional 抓住。"""
    cleanup = {"pnl": 0.0, "fees": 0.0886, "quantity": 9.0, "price": 0.7300,
               "filled_price": 0.73001, "status": "closed"}
    assert pnl_integrity_violation(cleanup) is None
    egregious = {"pnl": 0.0, "fees": 0.30, "quantity": 9.0, "price": 0.7300,
                 "filled_price": 0.73001, "status": "closed"}
    assert pnl_integrity_violation(egregious) == "fee_to_notional"


def test_partial_close_accumulation_is_not_excluded():
    """tp_tp2 现场（4115650332284661761）：多刀累计 pnl、fee/名义 0.08%，隐含量 18× 但干净。"""
    rec = _trade("tp-accumulated", 0.0058, 0.0101, 0.69765, 0.6977, 17.2,
                 strategy="scalping")
    snapshot = _analyzer([rec]).analyze(window="24h", include_trend=False,
                                        include_lifecycle=False, include_health=False)
    scalping = snapshot.strategies["scalping"]
    assert scalping.total_trades == 1
    assert scalping.integrity_excluded_trades == 0
    assert scalping.total_pnl == pytest.approx(0.0058)


def test_contribution_excludes_contaminated_records_but_surfaces_them():
    snapshot = _analyzer([CONTAMINATED_A, CONTAMINATED_B, CLEAN]).analyze(window="24h")
    ema = snapshot.strategies["ema_trend"]
    assert ema.total_pnl == pytest.approx(9.9)
    assert ema.total_trades == 1
    assert ema.integrity_excluded_trades == 2
    assert ema.integrity_excluded_pnl == pytest.approx(9.6437)
    assert snapshot.total_pnl == pytest.approx(9.9)


def test_trend_windows_use_the_same_integrity_filter():
    """7d/30d 趋势窗口必须同时剔除污染，否则趋势比值会被同一批假盈亏拉动。"""
    analyzer = _analyzer([CONTAMINATED_A, CONTAMINATED_B, CLEAN])
    filtered_7d, excluded = analyzer._filter_bill_contaminated(
        analyzer._get_trades_since(T0 - timedelta(days=7)))
    assert len(filtered_7d) == 1
    assert excluded["ema_trend"][0] == 2


def test_snapshot_and_attribution_expose_exclusion_counts(tmp_path):
    snapshot = _analyzer([CONTAMINATED_A, CONTAMINATED_B, CLEAN]).analyze(window="24h")
    serialized = snapshot_to_dict(snapshot)
    ema = serialized["strategies"]["ema_trend"]
    assert ema["integrity_excluded_trades"] == 2
    assert ema["integrity_excluded_pnl"] == pytest.approx(9.6437)

    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "agi_state.json"),
        "pnl_projection": {"enabled": True, "min_attribution_trades": 20}}})
    attribution = orch._attribute_pnl({"contribution": serialized})
    assert attribution["by_strategy"]["ema_trend"]["excluded_trades"] == 2
    assert attribution["by_strategy"]["ema_trend"]["excluded_pnl"] == pytest.approx(9.6437)
    assert attribution["by_strategy"]["ema_trend"]["pnl"] == pytest.approx(9.9)


def test_attribution_exposes_top_level_exclusion_totals(tmp_path):
    """r120b：顶层合计（不只是逐策略明细），contribution 不可用时契约稳定为 0。"""
    snapshot = _analyzer([CONTAMINATED_A, CONTAMINATED_B, CLEAN]).analyze(window="24h")
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "agi_state.json"),
        "pnl_projection": {"enabled": True, "min_attribution_trades": 20}}})
    attribution = orch._attribute_pnl({"contribution": snapshot_to_dict(snapshot)})
    assert attribution["excluded_trades"] == 2
    assert attribution["excluded_pnl"] == pytest.approx(9.6437)

    unavailable = orch._attribute_pnl({})
    assert unavailable["available"] is False
    assert unavailable["excluded_trades"] == 0
    assert unavailable["excluded_pnl"] == 0.0


def test_health_summary_surfaces_integrity_totals():
    """r120b：健康摘要与 analyze() 同尺，排除量逐策略与顶层都可观察。"""
    summary = _analyzer([CONTAMINATED_A, CONTAMINATED_B, CLEAN]).get_health_summary()
    ema = next(s for s in summary["strategies"] if s["strategy"] == "ema_trend")
    assert ema["total_pnl"] == pytest.approx(9.9)
    assert ema["integrity_excluded_trades"] == 2
    assert ema["integrity_excluded_pnl"] == pytest.approx(9.6437)
    assert summary["integrity_excluded_trades"] == 2
    assert summary["integrity_excluded_pnl"] == pytest.approx(9.6437)


def test_timeline_applies_integrity_filter_and_keeps_excluded_only_hours():
    """r120b：时间线是分析器内最后一处裸 PnL 聚合——污染记录不得贡献
    strategies/total_pnl，只能按小时进入 excluded_*；排除-only 的小时也要
    保留条目（否则图上污染位置直接消失，等于静默改数）。"""
    contaminated = _trade("excl-only", 3.0, 0.3, 100.0, 130.0, 0.01, close_minutes_ago=55)
    clean = _trade("clean-2", 9.9, 0.1, 100.0, 110.0, 1.0, close_minutes_ago=120)
    timeline = _analyzer([contaminated, clean]).get_contribution_timeline(hours=24)

    # 两条记录相隔 65 分钟，必落在两个不同的小时桶
    assert len(timeline) == 2
    excluded_rows = [r for r in timeline if r["excluded_trades"] == 1]
    assert len(excluded_rows) == 1
    assert excluded_rows[0]["strategies"] == {}
    assert excluded_rows[0]["total_pnl"] == 0.0
    assert excluded_rows[0]["excluded_pnl"] == pytest.approx(3.0)
    clean_rows = [r for r in timeline if r["excluded_trades"] == 0]
    assert len(clean_rows) == 1
    assert clean_rows[0]["total_pnl"] == pytest.approx(9.9)
    assert clean_rows[0]["strategies"]["ema_trend"] == pytest.approx(9.9)
    assert clean_rows[0]["excluded_pnl"] == 0.0


# ═══════════════════════════════════════════════════════════════
# 4. 对账：从未成交的终态记录不得被账单回填
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_reconciler_skips_cancelled_records_entirely():
    okx = Mock()
    storage = Mock()
    storage.get_closed_records_missing_pnl.return_value = [{
        "id": "cancelled-1", "symbol": "ETH-USDT-SWAP", "side": "long", "quantity": 0.1,
        "create_time": T0 - timedelta(minutes=40), "close_time": T0 - timedelta(minutes=10),
        "exit_reason": "cancelled", "_shard": "trade_records",
    }]
    reconciler = PnLReconciler(config={}, okx_client=okx, sqlite_storage=storage)

    result = await reconciler._reconcile_closed_records()

    assert result == {"checked": 0, "corrected": 0, "failed": 0}
    okx.get_all_bills_paginated.assert_not_called()
    storage.update_trade_in_shard.assert_not_called()
