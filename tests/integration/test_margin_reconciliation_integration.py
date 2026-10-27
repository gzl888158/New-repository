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
           status="open"):
    return {
        "id": tid, "symbol": symbol, "strategy_name": strategy, "side": side,
        "order_type": "limit", "quantity": 10.0, "price": 1.30,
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

    usage, used, delta, ok = _Harness(storage)._compute_strategy_margin_usage(14.15)

    assert usage == {"arb": pytest.approx(4.1481), "xrp": pytest.approx(8.03334 + 1.81734)}
    assert used == pytest.approx(13.99878)
    assert delta == pytest.approx(-0.15122, abs=1e-4)
    assert ok is True


# ═══════════════════════════════════════════════════════════════
# IT-2 订单生命周期：未成交 → 成交回填
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_order_lifecycle_unfilled_then_filled(storage):
    """下单时 filled_price=0.0（不计入）；成交回执经 update_trade_record
    回填 filled_price 后计入对账 —— 覆盖「下单 → 成交回填」完整链路。"""
    storage.save_trade_record(_trade("t1", "xrp", 5.0, 0.0))
    h = _Harness(storage)

    usage, used, _, ok = h._compute_strategy_margin_usage(0.0)
    assert usage == {} and used == 0.0 and ok is True      # 未成交：不计入

    assert storage.update_trade_record("t1", {"filled_price": 1.30})   # 模拟成交回填

    usage, used, delta, ok = h._compute_strategy_margin_usage(5.0)
    assert usage == {"xrp": pytest.approx(5.0)} and used == pytest.approx(5.0)
    assert delta == pytest.approx(0.0) and ok is True      # 回填后：计入


# ═══════════════════════════════════════════════════════════════
# IT-3 status 过滤（真实 SQL 路径）
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_closed_records_not_counted(storage):
    storage.save_trade_record(_trade("t1", "xrp", 5.0, 1.30, status="closed"))
    storage.save_trade_record(_trade("t2", "xrp", 3.0, 1.30))

    usage, used, _, _ = _Harness(storage)._compute_strategy_margin_usage(3.0)
    assert usage == {"xrp": pytest.approx(3.0)}   # 仅 open 记录计入
    assert used == pytest.approx(3.0)


# ═══════════════════════════════════════════════════════════════
# IT-4 placeholder 跳过（真实 DB 路径）
# ═══════════════════════════════════════════════════════════════

@pytest.mark.integration
def test_placeholder_skipped_with_managed_same_key_end_to_end(storage):
    storage.save_trade_record(_trade("t1", "sync", 9.9, 1.30))   # placeholder
    storage.save_trade_record(_trade("t2", "xrp", 3.0, 1.30))    # managed，同 key

    usage, used, _, ok = _Harness(storage)._compute_strategy_margin_usage(3.0)
    assert usage == {"xrp": pytest.approx(3.0)}
    assert used == pytest.approx(3.0) and ok is True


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
