"""保证金对账集成测试（P0-1/P0-3 修复）。

集成边界（全真实组件，无 mock）：
  save_trade_record / update_trade_record（真实 SQLiteStorage + 临时文件 DB）
    → get_trade_records_by_status("open")（真实 SQLAlchemy 查询路径）
    → _compute_strategy_margin_usage（真实 mixin 对账逻辑）

覆盖矩阵：
  IT-1  真实生产 bug 复现：3 成交 + 1 未成交（filled_price 默认 0.0），对账通过
  IT-2  订单生命周期：下单未成交不计入 → update 回填 filled_price 后计入
  IT-3  closed 记录不参与对账（status 过滤走真实 SQL）
  IT-4  placeholder + 同 key managed 记录经真实 DB 路径的跳过行为
  IT-5  成交回填不重算 margin（修复前提守护：margin 保持下单时全量快照）
  IT-6  框架外 sync 记录（无 filled_price）计入 external 桶，对账得以通过
  IT-7  sync 记录虚高（外部部分平仓未刷新）仍须 fail-closed
"""

import pytest

from data.sqlite_storage import SQLiteStorage
from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin
from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin


class _Harness(AdaptiveOrphanPositionMixin, AdaptiveCapitalUtilizationMixin):
    """最小 harness：真实 sqlite_storage + 真实 mixin 对账方法。"""

    def __init__(self, storage):
        self.sqlite_storage = storage


@pytest.fixture
def storage(tmp_path):
    s = SQLiteStorage({"sqlite": {"db_path": str(tmp_path / "it_trading.db")}})
    yield s
    s._engine.dispose()


def _trade(tid, strategy, margin, filled_price, symbol="XRP-USDT-SWAP", side="short",
           status="open", quantity=10.0):
    return {
        "id": tid, "symbol": symbol, "strategy_name": strategy, "side": side,
        "order_type": "limit", "quantity": quantity, "price": 1.30,
        "filled_price": filled_price, "leverage": 3, "margin": margin,
        "status": status,
    }


# ═══════════════════════════════════════════════════════════════
# IT-1 真实生产 bug 复现（P0-1/P0-3）
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_unfilled_order_excluded_end_to_end(storage):
    """复现生产数据：4 条 open 记录中 1 条未成交（filled_price=0.0，
    save_trade_record 默认值），其 margin 不得计入对账。"""
    assert storage.save_trade_record(_trade("t1", "arb", 4.1481, 0.1676,
                                            symbol="ARB-USDT-SWAP", side="long"))
    assert storage.save_trade_record(_trade("t2", "xrp", 8.03334, 1.2957))
    assert storage.save_trade_record(_trade("t3", "xrp", 2.076, 0.0))   # 未成交
    assert storage.save_trade_record(_trade("t4", "xrp", 1.81734, 1.2961))

    usage, used, delta, ok, ext = _Harness(storage)._compute_strategy_margin_usage(14.15)

    assert usage == {"arb": pytest.approx(4.1481), "xrp": pytest.approx(8.03334 + 1.81734)}
    assert used == pytest.approx(13.99878)
    assert delta == pytest.approx(-0.15122, abs=1e-4)
    assert ok is True
    # 未成交的**策略**挂单不是框架外持仓：不得混进 external 桶放大可用资金
    assert ext == pytest.approx(0.0)


# ═══════════════════════════════════════════════════════════════
# IT-2 订单生命周期：未成交 → 成交回填
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_order_lifecycle_unfilled_then_filled(storage):
    """下单时 filled_price=0.0（不计入）；成交回执经 update_trade_record
    回填 filled_price 后计入对账 —— 覆盖「下单 → 成交回填」完整链路。"""
    storage.save_trade_record(_trade("t1", "xrp", 5.0, 0.0))
    h = _Harness(storage)

    usage, used, _, ok, ext = h._compute_strategy_margin_usage(0.0)
    assert usage == {} and used == 0.0 and ok is True      # 未成交：不计入
    assert ext == pytest.approx(0.0)

    assert storage.update_trade_record("t1", {"filled_price": 1.30})   # 模拟成交回填

    usage, used, delta, ok, ext = h._compute_strategy_margin_usage(5.0)
    assert usage == {"xrp": pytest.approx(5.0)} and used == pytest.approx(5.0)
    assert delta == pytest.approx(0.0) and ok is True      # 回填后：计入


# ═══════════════════════════════════════════════════════════════
# IT-3 status 过滤（真实 SQL 路径）
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_closed_records_not_counted(storage):
    storage.save_trade_record(_trade("t1", "xrp", 5.0, 1.30, status="closed"))
    storage.save_trade_record(_trade("t2", "xrp", 3.0, 1.30))

    usage, used, _, _, ext = _Harness(storage)._compute_strategy_margin_usage(3.0)
    assert usage == {"xrp": pytest.approx(3.0)}   # 仅 open 记录计入
    assert used == pytest.approx(3.0)
    assert ext == pytest.approx(0.0)              # closed 记录不进任何桶


# ═══════════════════════════════════════════════════════════════
# IT-4 placeholder 跳过（真实 DB 路径）
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_placeholder_skipped_with_managed_same_key_end_to_end(storage):
    storage.save_trade_record(_trade("t1", "sync", 9.9, 1.30))   # placeholder
    storage.save_trade_record(_trade("t2", "xrp", 3.0, 1.30))    # managed，同 key

    usage, used, _, ok, ext = _Harness(storage)._compute_strategy_margin_usage(3.0)
    assert usage == {"xrp": pytest.approx(3.0)}
    assert used == pytest.approx(3.0) and ok is True
    # 同 key 已有在管记录 → 占位记录整条让位，不重复计入 external
    assert ext == pytest.approx(0.0)


# ═══════════════════════════════════════════════════════════════
# IT-5 修复前提守护：成交回填不重算 margin
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_fill_update_does_not_recompute_margin(storage):
    """修复语义依赖：margin 是下单时的全量保证金快照，成交回填只更新
    filled_price。若未来有人改动 update 路径重算 margin，本测试会失败，
    防止对账口径再次漂移。"""
    storage.save_trade_record(_trade("t1", "xrp", 5.0, 0.0))
    storage.update_trade_record("t1", {"filled_price": 1.30})

    rec = storage.get_trade_records_by_status("open")[0]
    assert rec["filled_price"] == pytest.approx(1.30)
    assert rec["margin"] == pytest.approx(5.0)   # margin 保持创建时快照


# ═══════════════════════════════════════════════════════════════
# IT-6/IT-7 框架外持仓归属（#111，2026-11-17 实盘形态）
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_framework_external_sync_row_balances_reconciliation(storage):
    """手动 XRP 多单由 P7-4 同步成 strategy_name='sync' 的 open 记录。

    这类记录的保证金来自交易所快照，本地永远不会有 filled_price；旧口径把它整条丢弃，
    账户 17.71 USDT 保证金「无人认领」→ delta=-17.71 超容差 → 资金利用率子系统永久
    fail-closed。归入框架外桶后对账通过，且它不进策略账本（不冒充策略表现）。
    """
    storage.save_trade_record(
        _trade("t1", "sync", 17.68608, 0.0, side="long", quantity=0.92))

    usage, used, delta, ok, ext = _Harness(storage)._compute_strategy_margin_usage(17.7115)

    assert usage == {}                                # 框架外不计入策略占用
    assert used == pytest.approx(0.0)
    assert ext == pytest.approx(17.68608)
    assert delta == pytest.approx(-0.02542, abs=1e-4)
    assert ok is True


@pytest.mark.integration
def test_stale_sync_row_still_fails_closed(storage):
    """D3 残余缺口守护：sync 行只在交易所缺记录时创建、从不刷新。

    外部部分平仓（1.54→0.92 张）后账本仍是 29.60，虚高 11.89 > 容差 5.0 → 必须继续
    fail-closed。「归属已解释」不等于「账本可信」，对账闸不能被外部桶糊过去。
    """
    storage.save_trade_record(
        _trade("t1", "sync", 29.60496, 0.0, side="long", quantity=1.54))

    usage, used, delta, ok, ext = _Harness(storage)._compute_strategy_margin_usage(17.7115)

    assert usage == {} and used == pytest.approx(0.0)
    assert ext == pytest.approx(29.60496)
    assert delta == pytest.approx(11.89346, abs=1e-4)
    assert ok is False
