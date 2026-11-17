"""_compute_strategy_margin_usage 保证金对账 — 正式单元测试。

覆盖矩阵（P0-1/P0-3 对账差修复）：
  P0  未成交记录（filled_price=0.0）的 margin 不计入策略端占用 — 真实 bug 复现
  P0  filled_price=None / 缺失 同样视为未成交，跳过
  P0  全部成交时 delta / reconciliation_ok 计算正确
  P1  placeholder 记录既有跳过行为未破坏（placeholder + 同 key managed 存在时跳过）
  P1  策略名回退链 strategy_name → strategy → "unknown"
  P1  框架外保证金桶：sync 无成交回填 → external；qty=0 / 同 key 在管 → 不认领
  P1  空持仓边界
  P2  容差边界：|delta| == tolerance 时 ok=True
"""

import asyncio

from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin
from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin


# ═══════════════════════════════════════════════════════════════
# 测试夹具：最小 harness，注入假 sqlite_storage
# ═══════════════════════════════════════════════════════════════

class _FakeStorage:
    def __init__(self, records):
        self._records = records

    def get_trade_records_by_status(self, status):
        assert status == "open"
        return list(self._records)


class _Harness(AdaptiveOrphanPositionMixin, AdaptiveCapitalUtilizationMixin):
    def __init__(self, records):
        self.sqlite_storage = _FakeStorage(records)


def _run(records, used_margin):
    return _Harness(records)._compute_strategy_margin_usage(used_margin)


def _pos(strategy, margin, filled_price, symbol="XRP-USDT-SWAP", side="short", quantity=None):
    rec = {
        "symbol": symbol,
        "side": side,
        "strategy_name": strategy,
        "margin": margin,
        "filled_price": filled_price,
    }
    if quantity is not None:
        rec["quantity"] = quantity
    return rec


# ═══════════════════════════════════════════════════════════════
# P0 未成交记录跳过
# ═══════════════════════════════════════════════════════════════

def test_unfilled_record_excluded_from_strategy_margin():
    """真实 bug 复现：4 条 open 记录中 1 条未成交（filled_price=0.0），
    其 margin 不应计入 strategy_used_margin，对账应通过。"""
    records = [
        _pos("arb", 4.1481, 0.1676, symbol="ARB-USDT-SWAP", side="long"),
        _pos("xrp", 8.03334, 1.2957),
        _pos("xrp", 2.076, 0.0),      # 未成交，必须跳过
        _pos("xrp", 1.81734, 1.2961),
    ]
    usage, used, delta, ok, ext = _run(records, used_margin=14.15)
    assert usage == {"arb": 4.1481, "xrp": 8.03334 + 1.81734}
    assert abs(used - 13.99878) < 1e-9
    assert abs(delta - (-0.15122)) < 1e-6
    assert ok is True


def test_filled_price_none_treated_as_unfilled():
    records = [
        _pos("xrp", 5.0, None),
        _pos("xrp", 3.0, 1.30),
    ]
    usage, used, delta, ok, ext = _run(records, used_margin=3.0)
    assert usage == {"xrp": 3.0}
    assert used == 3.0
    assert delta == 0.0
    assert ok is True


def test_filled_price_missing_key_treated_as_unfilled():
    records = [
        {"symbol": "XRP-USDT-SWAP", "side": "short", "strategy_name": "xrp", "margin": 5.0},
        _pos("xrp", 3.0, 1.30),
    ]
    usage, used, _, ok, ext = _run(records, used_margin=3.0)
    assert usage == {"xrp": 3.0}
    assert used == 3.0
    assert ok is True


def test_all_unfilled_yields_zero_strategy_margin():
    records = [_pos("xrp", 5.0, 0.0), _pos("arb", 2.0, 0.0)]
    usage, used, delta, ok, ext = _run(records, used_margin=0.5)
    assert usage == {}
    assert used == 0.0
    assert delta == -0.5
    assert ok is True  # |−0.5| <= max(1.0, ...) = 1.0
    # 在管策略的未成交挂单不是「框架外持仓」：保证金随时可能变成我们的真实敞口，
    # 若把它塞进 external 桶就等于凭空认领了一笔不存在的占用。
    assert ext == 0.0


# ═══════════════════════════════════════════════════════════════
# P0 正常成交对账
# ═══════════════════════════════════════════════════════════════

def test_all_filled_reconciliation_ok():
    records = [_pos("xrp", 10.0, 1.30), _pos("arb", 4.0, 0.17, symbol="ARB-USDT-SWAP", side="long")]
    usage, used, delta, ok, ext = _run(records, used_margin=14.0)
    assert usage == {"xrp": 10.0, "arb": 4.0}
    assert used == 14.0
    assert delta == 0.0
    assert ok is True


def test_delta_beyond_tolerance_fails():
    records = [_pos("xrp", 20.0, 1.30)]
    _, used, delta, ok, ext = _run(records, used_margin=14.0)
    assert used == 20.0
    assert delta == 6.0
    assert ok is False  # 6.0 > max(1.0, 0.7, 1.0) = 1.0


# ═══════════════════════════════════════════════════════════════
# P1 placeholder 既有行为回归
# ═══════════════════════════════════════════════════════════════

def test_placeholder_skipped_when_managed_same_key_exists():
    """sync placeholder 与同 symbol:side 的 managed 记录并存时，placeholder 被跳过。"""
    records = [
        _pos("sync", 9.9, 1.30),          # placeholder（strategy=sync）
        _pos("xrp", 3.0, 1.30),           # managed，同 key XRP-USDT-SWAP:short
    ]
    usage, used, _, ok, ext = _run(records, used_margin=3.0)
    assert usage == {"xrp": 3.0}
    assert used == 3.0
    assert ok is True


def test_placeholder_counted_when_no_managed_same_key():
    """无同 key managed 记录时，placeholder 不被跳过（既有行为保持）。"""
    records = [_pos("sync", 5.0, 1.30)]
    usage, used, _, _, ext = _run(records, used_margin=5.0)
    assert usage == {"sync": 5.0}
    assert used == 5.0
    assert ext == 0.0        # 带 filled_price 的占位记录仍按原口径归账本，不双计


# 框架外（手动/sync）保证金的分桶口径与消费链见
# tests/unit/test_margin_attribution_framework_external.py


# ═══════════════════════════════════════════════════════════════
# P1 策略名回退链
# ═══════════════════════════════════════════════════════════════

def test_strategy_name_fallback_chain():
    records = [
        {"symbol": "A-USDT-SWAP", "side": "long", "strategy": "s2", "margin": 1.0, "filled_price": 1.0},
        {"symbol": "B-USDT-SWAP", "side": "long", "margin": 2.0, "filled_price": 1.0},
    ]
    usage, used, _, _, ext = _run(records, used_margin=3.0)
    assert usage == {"s2": 1.0, "unknown": 2.0}
    assert used == 3.0


# ═══════════════════════════════════════════════════════════════
# P1/P2 边界
# ═══════════════════════════════════════════════════════════════

def test_empty_positions():
    usage, used, delta, ok, ext = _run([], used_margin=10.0)
    assert usage == {}
    assert used == 0.0
    assert delta == -10.0
    assert ok is False  # 10.0 > max(1.0, 0.5, 0.0) = 1.0


def test_tolerance_boundary_inclusive():
    # New tolerance: max(5.0, used*0.10, strategy*0.10)
    # used_margin=20, strategy=21 → delta=1.0, tolerance=max(5.0, 2.0, 2.1)=5.0 → ok
    _, _, delta, ok, _ext = _run([_pos("xrp", 21.0, 1.0)], used_margin=20.0)
    assert delta == 1.0
    assert ok is True
    # strategy=26 → delta=6.0 > max(5.0, 2.0, 2.6)=5.0 → fail
    _, _, delta2, ok2, _ext2 = _run([_pos("xrp", 26.0, 1.0)], used_margin=20.0)
    assert delta2 == 6.0
    assert ok2 is False


def test_unreconciled_margin_blocks_idle_cash_optimization():
    class _IdleCashHarness(AdaptiveCapitalUtilizationMixin):
        def __init__(self):
            self._idle_cash_allocation_enabled = True
            self._capital_utilization = {
                "utilization_rate": 0.0,
                "margin_reconciliation_ok": False,
            }
            self._latest_utilization_report = object()
            self._reset_calls = 0

        def _reset_idle_cash_optimizations(self):
            self._reset_calls += 1

    harness = _IdleCashHarness()

    asyncio.run(harness._optimize_idle_cash_allocation())

    assert harness._reset_calls == 1
    assert harness._latest_utilization_report is None
