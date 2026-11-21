"""#233（第 51 轮）— 手动豁免仓的保证金必须仍能被框架外桶认领，但只能来自交易所快照。

实盘失败模式（2026-11-21 只读取证，池 `data/logs/system_2026-11-21.log`，截止 21:59:38）：
`Capital utilization reconciliation failed` **272 条/日**，主导三元组
`used=29.14 ledger=0.00 external=0.00 delta=-29.14`（84 次）与 `used≈49.8–49.9`（各 3–5 次），
首条 02:36:04、末条 17:47:06。同期 `P7-4: 1 个持仓已登记为手动开单，不补 sync 行…`
20 次（HUMA 15 / UP 5）。

根因**不是桶算错**，而是**喂桶的数据被另一条规则刻意掐断**：

- `risk/p7_4_adoption.py:72-80` 对豁免表内手动仓走 `skipped_manual`（#116 D5：不造 `sync` 行，
  否则该仓会进策略额度、进孤儿条件单清理循环，最终演变成 #115 的越权平仓）；
- 而 `risk/margin_attribution.py` 的 `framework_external_margin` **只从 `sync` 占位行取保证金**。

⇒ 这笔真金白银既不在策略桶、也不在外部桶 ⇒ `delta = -used_margin` ⇒ 资金利用率子系统
每日数百次 fail-closed（#113 的桶在实盘路径上从未真正 engaged）。

本模块把外部桶的数据源补成「交易所快照里被判定为手动开单的那些仓的 margin」，
并守住三条反向边界：拿不到快照仍须 fail-closed（不得靠猜测放行）、同键已在管/已有
占位行不得双计、现货名义是权益不是保证金。
"""
import asyncio
import time

from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin
from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin
from risk.margin_attribution import split_margin_attribution

# 2026-11-21 实盘读数：HUMA-USDT-SWAP 手动多单，账户 used=29.14、账本 0、外部桶 0
USED_LIVE = 29.1414
HUMA_MANUAL_MARGIN = 29.1414


def _rec(strategy, margin, *, quantity, filled_price=None, symbol="HUMA-USDT-SWAP", side="long"):
    return {
        "symbol": symbol, "side": side, "strategy_name": strategy,
        "margin": margin, "quantity": quantity, "filled_price": filled_price,
    }


def _snapshot(margin=HUMA_MANUAL_MARGIN, symbol="HUMA-USDT-SWAP", side="long"):
    return {f"{symbol}:{side}": margin}


# ═══════════════════════════ 纯函数层 ═══════════════════════════

def test_manual_snapshot_margin_is_attributed():
    """P7-4 刻意不造行时，外部桶仍须从交易所快照认领这笔保证金（今日 272 次 fail-closed 的正解）。"""
    split = split_margin_attribution([], USED_LIVE, manual_positions=_snapshot())

    assert split.framework_external_margin == HUMA_MANUAL_MARGIN
    assert split.strategy_used_margin == 0.0
    assert split.delta == 0.0
    assert split.ok is True


def test_missing_snapshot_still_fails_closed():
    """「拿不到快照」不得被当成「没有外部占用」：缺数据必须继续 fail-closed（#182 同族纪律）。

    若这里放行，等于用猜测把对账差抹平——进攻性资金优化会在说不清钱的去向时照常运行。
    """
    for manual in (None, {}):
        split = split_margin_attribution([], USED_LIVE, manual_positions=manual)

        assert split.framework_external_margin == 0.0
        assert split.delta == -USED_LIVE
        assert split.ok is False


def test_snapshot_key_already_managed_is_not_double_counted():
    """同键已有在管成交行：交易所快照不得再往外部桶加一遍（双计会凭空释放额度）。"""
    records = [_rec("grid", HUMA_MANUAL_MARGIN, quantity=1.0, filled_price=0.0084)]
    split = split_margin_attribution(records, USED_LIVE, manual_positions=_snapshot())

    assert split.strategy_used_margin == HUMA_MANUAL_MARGIN
    assert split.framework_external_margin == 0.0
    assert split.delta == 0.0
    assert split.ok is True


def test_snapshot_key_with_sync_placeholder_is_not_double_counted():
    """同键已有 sync 占位行（#113 老路径）：外部桶只计一次，取新到的快照值也不重复。"""
    records = [_rec("sync", HUMA_MANUAL_MARGIN, quantity=1.0)]
    split = split_margin_attribution(records, USED_LIVE, manual_positions=_snapshot())

    assert split.framework_external_margin == HUMA_MANUAL_MARGIN
    assert split.delta == 0.0
    assert split.ok is True


def test_spot_symbol_in_snapshot_is_not_margin():
    """现货名义折算进总权益、不占保证金（#134 口径对快照来源同样生效）。"""
    split = split_margin_attribution(
        [], 0.0, manual_positions={"BTC-USDT:long": 120.0})

    assert split.framework_external_margin == 0.0
    assert split.ok is True


def test_legacy_call_signature_unchanged():
    """既有调用点（不传新参）行为不动：#113 的 sync 行归属、#134 的现货排除都保持原样。"""
    split = split_margin_attribution([_rec("sync", HUMA_MANUAL_MARGIN, quantity=1.0)], USED_LIVE)

    assert split.framework_external_margin == HUMA_MANUAL_MARGIN
    assert split.ok is True


# ═══════════════════════════ 消费链层（mixin 接线） ═══════════════════════════

class _FakeStorage:
    def __init__(self, records):
        self._records = records

    def get_trade_records_by_status(self, status):
        assert status == "open"
        return [dict(r) for r in self._records]


class _Harness(AdaptiveOrphanPositionMixin, AdaptiveCapitalUtilizationMixin):
    """只喂 `_check_capital_utilization` 需要的最小状态，不碰交易所、不碰数据库。"""

    def __init__(self, records, used_margin, manual_snapshot="__unset__"):
        self.sqlite_storage = _FakeStorage(records)
        self._used_margin = used_margin
        self._capital_utilization = {}
        self._target_utilization = 0.3
        self._idle_cash_position_boost = 1.0
        self._latest_utilization_report = None
        self._persist_calls = 0
        self._reset_calls = 0
        self._engine_calls = []
        self._health_check_interval = 60
        self._manual_margin_snapshot_at = time.time()
        if manual_snapshot != "__unset__":
            self._manual_margin_snapshot = manual_snapshot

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


def test_consumer_uses_published_manual_snapshot():
    """接线正证：P7-4 发布了手动快照 ⇒ 对账通过、优化引擎恢复运行、外部桶在状态里可见。"""
    harness = _Harness([], USED_LIVE, manual_snapshot=_snapshot())

    asyncio.run(harness._check_capital_utilization())

    state = harness._capital_utilization
    assert len(harness._engine_calls) == 1
    assert harness._reset_calls == 0
    assert state.get("status") != "reconciliation_failed"
    assert state["framework_external_margin"] == HUMA_MANUAL_MARGIN


def test_consumer_without_snapshot_stays_fail_closed():
    """接线反证：没有快照（重启后尚未跑过一致性检查、或交易所查询失败被作废）⇒ 仍 fail-closed。"""
    harness = _Harness([], USED_LIVE)          # 属性不存在，等价于"还没拿到过"

    asyncio.run(harness._check_capital_utilization())

    assert harness._engine_calls == []
    assert harness._idle_cash_position_boost == 1.0
    assert harness._capital_utilization["status"] == "reconciliation_failed"
    assert harness._capital_utilization["margin_reconciliation_ok"] is False


def test_stale_snapshot_is_refused():
    """快照过期（对账循环停摆/查询连续失败）不得继续解释账户占用：新鲜度是判据的一部分。"""
    harness = _Harness([], USED_LIVE, manual_snapshot=_snapshot())
    harness._manual_margin_snapshot_at = time.time() - 3600.0

    asyncio.run(harness._check_capital_utilization())

    assert harness._engine_calls == []
    assert harness._capital_utilization["status"] == "reconciliation_failed"
    assert harness._capital_utilization["framework_external_margin"] == 0.0
