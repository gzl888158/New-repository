"""#111 框架外持仓保证金归属 — 资金利用率对账口径单元测试。

实盘可复现的失败模式（2026-11-17 14:0x 只读取证）：
  `/account/balance` detail 给出 used=17.7115，唯一来源是用户手动 XRP-USDT-SWAP 多单
  （margin 17.68608）。这条保证金在本地账本里对应 `strategy_name='sync'` 的 open 记录
  （P7-4 同步补建，本地永远不会有 `filled_price`），而 `_compute_strategy_margin_usage`
  先按 `filled_price` 过滤 → 策略账本 strategy_used_margin=0 →
  delta=-17.71 超出容差 5.0 → `margin_reconciliation_ok=False`。
  消费链（`_agi_orchestrator._capital_reconciliation_failed` → 部署闸门 → `_diagnosis` 告警）
  于是把进攻性资金优化永久打死（近 11 天 3107 次 `reconciliation failed`）。

口径：占位记录（sync/unknown/空策略）只要交易所侧仍有数量，其保证金计入
`framework_external_margin`，**只从对账差里剔除，不从 total_used 里剔除**——
手动仓占的是真金白银，归属清楚不等于资金被释放，不能拿它放大策略敞口。
"""
import asyncio

from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin
from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin

# 2026-11-17 实盘读数：手动 XRP 多单被用户部分平仓后，交易所 margin=17.68608、
# 账户级 used=17.7115（差额是别的占用项，落在 5.0 容差内）
USED_MARGIN_LIVE = 17.7115
XRP_MANUAL_MARGIN = 17.68608


class _FakeStorage:
    def __init__(self, records):
        self._records = records

    def get_trade_records_by_status(self, status):
        assert status == "open"
        return [dict(r) for r in self._records]


class _Harness(AdaptiveOrphanPositionMixin, AdaptiveCapitalUtilizationMixin):
    def __init__(self, records, used_margin=USED_MARGIN_LIVE):
        self.sqlite_storage = _FakeStorage(records)
        self._used_margin = used_margin
        self._capital_utilization = {}
        self._target_utilization = 0.3
        self._idle_cash_position_boost = 1.0
        self._latest_utilization_report = None
        self._persist_calls = 0
        self._reset_calls = 0
        self._engine_calls = []

    def _fetch_account_margin_snapshot(self):
        return 120.0, self._used_margin, 102.2885

    def _persist_utilization_state(self):
        self._persist_calls += 1

    def _reset_idle_cash_optimizations(self):
        self._reset_calls += 1

    def _run_utilization_engine_analysis(self, *args, **kwargs):
        self._engine_calls.append(args)
        return {"status": "normal"}

    async def _apply_utilization_status(self, report, utilization_rate, total_equity):
        return None

    def _split(self, used_margin=USED_MARGIN_LIVE):
        return self._compute_strategy_margin_usage(used_margin)


def _rec(strategy, margin, *, quantity, filled_price=None, symbol="XRP-USDT-SWAP", side="long"):
    return {
        "symbol": symbol, "side": side, "strategy_name": strategy,
        "margin": margin, "quantity": quantity, "filled_price": filled_price,
    }


def test_framework_external_sync_margin_is_attributed():
    """HEAD 下 ok=False（delta=-17.71 超容差）；归入外部桶后对账通过。"""
    usage, used, delta, ok, ext = _Harness(
        [_rec("sync", XRP_MANUAL_MARGIN, quantity=0.92)]
    )._split()

    assert ok is True
    assert ext == XRP_MANUAL_MARGIN
    assert abs(delta - (XRP_MANUAL_MARGIN - USED_MARGIN_LIVE)) < 1e-9


def test_framework_external_margin_never_enters_strategy_usage():
    """外部占用不得冒充策略表现：by_strategy 为空，才不会被策略维度的分配/上限读到。"""
    usage, used, delta, ok, ext = _Harness(
        [_rec("sync", XRP_MANUAL_MARGIN, quantity=0.92)]
    )._split()

    assert usage == {}
    assert used == 0.0
    assert sum(usage.values()) == 0.0
    assert ext == XRP_MANUAL_MARGIN


def test_sync_placeholder_with_no_exchange_quantity_is_not_attributed():
    """已无数量的历史 sync 记录不得继续认领保证金。

    账户侧仍有 17.71 占用而账本无人认领 → 对账失败是对的：这正是「交易所上有钱说不清」
    的形态，不能被一个 quantity=0 的僵尸行糊过去。
    """
    usage, used, delta, ok, ext = _Harness(
        [_rec("sync", XRP_MANUAL_MARGIN, quantity=0)]
    )._split()

    assert ext == 0.0
    assert usage == {} and used == 0.0
    assert delta == -USED_MARGIN_LIVE
    assert ok is False


def test_pending_strategy_order_margin_still_excluded():
    """在管策略的未成交记录（有 margin、无 filled_price）仍不进任何桶。

    这条断言守的是修复的反方向：不能为了让对账通过，把 134.62 USDT 的待成交挂单
    也算成「已占用」——那会凭空放出可分配额度。账户侧说不清的 13.88 于是仍然失败。
    """
    usage, used, delta, ok, ext = _Harness(
        [_rec("grid", 134.6208, quantity=153, symbol="BTC-USDT-SWAP")]
    )._split(used_margin=13.87744)

    assert ext == 0.0
    assert usage == {} and used == 0.0
    assert delta == -13.87744
    assert ok is False


def test_managed_and_external_buckets_split_correctly():
    """混合场景：策略在管（已成交）+ 手动（sync 占位）各自归位，账户 = 两者之和。"""
    records = [
        _rec("grid", 10.0, quantity=0.01, filled_price=1.30, symbol="BTC-USDT-SWAP"),
        _rec("sync", 5.0, quantity=0.92),
    ]
    usage, used, delta, ok, ext = _Harness(records)._split(used_margin=15.0)

    assert usage == {"grid": 10.0}
    assert used == 10.0
    assert ext == 5.0
    assert delta == 0.0
    assert ok is True


def test_managed_record_supersedes_same_key_placeholder():
    """同 symbol:side 已有在管记录时，占位记录不得重复计数（双计会虚高外部桶）。"""
    records = [
        _rec("grid", XRP_MANUAL_MARGIN, quantity=0.92, filled_price=1.30),
        _rec("sync", XRP_MANUAL_MARGIN, quantity=0.92),
    ]
    usage, used, delta, ok, ext = _Harness(records)._split()

    assert ext == 0.0
    assert usage == {"grid": XRP_MANUAL_MARGIN}
    assert ok is True


def test_stale_oversized_external_row_still_fails_closed():
    """D3 未修前的诚实边界：外部桶只解释「归属」，不解释「数额不符」。

    sync 行停留在部分平仓前（margin 29.60 vs 交易所 17.69）时，delta=+11.89 超容差
    → 仍须 fail-closed。不能因为「反正是手动仓」就放行对账。
    """
    usage, used, delta, ok, ext = _Harness(
        [_rec("sync", 29.60496, quantity=1.54)]
    )._split()

    assert ext == 29.60496
    assert delta > 5.0
    assert ok is False


def test_fail_closed_clears_report_and_boost_when_attribution_cannot_balance():
    """消费链：对账不平时引擎不得运行，报告清空、boost 回 1.0、状态标记失败。"""
    harness = _Harness([_rec("sync", 29.60496, quantity=1.54)])
    harness._idle_cash_position_boost = 1.4
    harness._latest_utilization_report = {"stale": True}

    asyncio.run(harness._check_capital_utilization())

    assert harness._engine_calls == []
    assert harness._idle_cash_position_boost == 1.0
    assert harness._latest_utilization_report is None
    assert harness._capital_utilization["status"] == "reconciliation_failed"
    assert harness._capital_utilization["margin_reconciliation_ok"] is False


def test_external_bucket_unblocks_offensive_optimization():
    """修复的实际收益：手动仓保证金被正确归属后，引擎恢复运行、不再走 fail-closed 分支。

    注意 `total_used` 仍是账户级 17.7115：外部保证金只从对账差里剔除，
    没有被当成可分配资金释放出去。
    """
    harness = _Harness([_rec("sync", XRP_MANUAL_MARGIN, quantity=0.92)])

    asyncio.run(harness._check_capital_utilization())

    assert len(harness._engine_calls) == 1
    assert harness._reset_calls == 0          # 未触发 fail-closed 的优化重置
    state = harness._capital_utilization
    assert state.get("status") != "reconciliation_failed"
    assert state["total_used"] == USED_MARGIN_LIVE
    assert state["framework_external_margin"] == XRP_MANUAL_MARGIN
    assert state["by_strategy"] == {}
