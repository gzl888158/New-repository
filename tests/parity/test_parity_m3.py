"""P2-1 / M3 一致性测试：同一个 GridStrategy 的「开关关 / 开关开」全 payload 比对。

断言口径（严格）：
- L1：方向 + 网格价 + 置信度完全一致；
- L2：数量相对误差 ≤ 0.5%；
- L3：止损/止盈（含多级止盈）绝对误差 ≤ 1e-6；
- L5：价格严格相等、置信度差 ≤ 1e-4；
- M2 的 5 条旧路径样本必须逐字段复现。

任何一条不成立都说明门禁上移改变了行为，此时不得打开 `decision_core_enabled`。
"""

from __future__ import annotations

import asyncio

import pytest

from tests.parity.parity_harness import SYMBOL
from tests.parity.parity_harness_m3 import (
    M2_LEGACY_SAMPLES,
    GridPath,
    generate_bars,
    render_markdown,
    run_parity,
)


@pytest.fixture(scope="module")
def result():
    return run_parity(generate_bars(count=600, seed=20261112))


def test_switch_defaults_off_and_can_be_enabled():
    assert GridPath(decision_core_enabled=False).strategy._decision_core_enabled is False
    assert GridPath(decision_core_enabled=True).strategy._decision_core_enabled is True


def test_both_paths_emit_signals(result):
    primary = result.primary
    assert primary.legacy_signals > 0, "旧路径未产生信号，比对无效"
    assert primary.core_signals > 0, "决策核路径未产生信号，比对无效"
    assert primary.union > 0


def test_l1_full_equivalence(result):
    assert result.primary.l1_rate == 1.0


def test_l2_quantity_equivalence(result):
    assert result.primary.qty_compared > 0
    assert result.primary.l2_rate == 1.0
    assert result.primary.max_qty_rel_err <= 0.005


def test_l3_stop_loss_take_profit_equivalence(result):
    assert result.primary.sltp_compared > 0
    assert result.primary.l3_rate == 1.0
    assert result.primary.max_sltp_abs_err <= 1e-6


def test_l5_numeric_precision(result):
    assert result.primary.price_mismatch == 0
    assert result.primary.confidence_mismatch == 0
    assert result.primary.max_confidence_delta <= 1e-4


def test_spacing_gate_blocks_both_paths(result):
    tight = result.scenarios[1]
    assert tight.legacy_signals == 0
    assert tight.core_signals == 0
    assert tight.union == 0


def test_no_ghost_pending_when_order_rejected(result):
    """场景 B（间距不足）下，执行层/核内拒绝都不得写 filled=pending。"""
    tight = result.scenarios[1]
    assert tight.ghost_pending == 0


def test_rejected_layer_stays_open_and_can_retry():
    """执行层拒绝后该层必须保持可触发：不写 pending，下一次穿越仍能发信号。"""
    from backtest.decision_driver import Bar
    from strategies.grid_strategy.decision_types import GridLayerState

    path = GridPath(decision_core_enabled=False)
    layer = GridLayerState(index=0, price=99.5, side="buy")
    path.reset((layer,), 0.02)
    # 单层网格：避免其它层占位导致饱和，专注验证「被拒层能否重试」
    path.strategy._grids[SYMBOL] = [
        {"price": 99.5, "side": "buy", "filled": False, "layer": 0, "quantity": 0}
    ]

    bars = (
        Bar(ts_ms=1_000_060_000, open=100.0, high=100.1, low=99.9, close=100.0, volume=100.0),
        Bar(ts_ms=1_000_120_000, open=100.0, high=100.1, low=99.9, close=100.0, volume=100.0),
        Bar(ts_ms=1_000_180_000, open=100.0, high=100.0, low=99.3, close=99.4, volume=100.0),
        Bar(ts_ms=1_000_240_000, open=99.4, high=100.3, low=99.4, close=100.2, volume=100.0),
        Bar(ts_ms=1_000_300_000, open=100.2, high=100.2, low=99.3, close=99.4, volume=100.0),
    )

    original = path.strategy._trigger_grid_order
    rejected = {"count": 0}

    async def _reject(*args, **kwargs):
        rejected["count"] += 1
        return None

    async def _drive():
        signals = []
        for index, bar in enumerate(bars):
            path.strategy._trigger_grid_order = _reject if index == 2 else original
            signal = await path.step(bar, bar.close * 0.02)
            signals.append(signal)
            if index == 2:
                # 被拒当刻：不写 pending，层级仍开放
                assert path.strategy._grid_pending_at.get(SYMBOL, {}) == {}
                assert path.strategy._grids[SYMBOL][0]["filled"] is False
        return signals

    signals = asyncio.run(_drive())
    assert rejected["count"] == 1, "执行层未被注入拒绝，用例无效"
    assert signals[2] is None, "被拒绝的下单不应产生信号"
    assert signals[4] is not None, "被拒层级未能重试：该层被错误锁定"
    assert signals[4]["data"]["price"] == pytest.approx(99.5, rel=0, abs=1e-9)


def test_paper_broker_produces_real_fills(result):
    primary = result.primary
    assert primary.broker_fills > 0, "执行回写模型未产生任何成交，pending 会永久占格"


def test_m2_samples_are_reproduced(result):
    assert len(result.baseline_samples) == len(M2_LEGACY_SAMPLES)
    for recorded, actual in zip(M2_LEGACY_SAMPLES, result.baseline_samples, strict=False):
        assert actual["ts_ms"] == recorded["ts_ms"]
        assert actual["direction"] == recorded["direction"]
        assert actual["quantity"] == pytest.approx(recorded["quantity"], rel=0, abs=1e-12)
        assert actual["price"] == pytest.approx(recorded["price"], rel=0, abs=1e-9)
        assert actual["stop_loss"] == pytest.approx(recorded["stop_loss"], rel=0, abs=1e-9)
        assert actual["take_profit"] == pytest.approx(recorded["take_profit"], rel=0, abs=1e-9)


def test_parity_is_deterministic():
    first = run_parity(generate_bars(count=240, seed=11))
    second = run_parity(generate_bars(count=240, seed=11))
    assert (first.primary.legacy_signals, first.primary.core_signals,
            first.primary.matched, first.primary.union) == (
        second.primary.legacy_signals,
        second.primary.core_signals,
        second.primary.matched,
        second.primary.union,
    )


def test_report_contains_gate_ownership_and_five_layers(result):
    markdown = render_markdown(result, generated_at="2026-11-12 00:00:00")
    for layer in ("L1", "L2", "L3", "L4", "L5"):
        assert f"| {layer}" in markdown
    assert "门禁归属清单" in markdown
    assert "Adapter 豁免项" in markdown
    assert "StoplossGuard" in markdown
    assert "LowProfitPairs" in markdown
    assert "M2 旧路径样本对齐" in markdown
