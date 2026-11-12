"""P2-1 / M2 一致性测试：旧策略路径 vs 决策核路径（E1）。

本测试只验证「双路可跑通、可比对、可归因、结果确定」，不强制 L1=100%
（未接入 Adapter 前，执行侧门禁仍只存在于旧路径，分歧是预期结果）。
"""

from __future__ import annotations

import pytest

from tests.parity.parity_harness import (
    WARMUP_BARS,
    generate_bars,
    render_markdown,
    run_parity,
)


@pytest.fixture(scope="module")
def result():
    return run_parity(generate_bars(count=600, seed=20261112))


def test_parity_runs_and_records_every_bar(result):
    assert result.bars == 600
    assert len(result.steps) == 600 - WARMUP_BARS
    assert all(step.ctx_hash for step in result.steps)


def test_both_paths_emit_intents(result):
    assert result.legacy_intents > 0, "旧路径未产生任何信号，比对无效"
    assert result.core_intents > 0, "决策核未产生任何信号，比对无效"


def test_l1_rate_is_reported_and_bounded(result):
    assert 0.0 <= result.l1_rate <= 1.0
    assert result.union > 0
    assert result.matched <= result.union


def test_divergences_are_attributed(result):
    # 若存在分歧，必须能归因到具体门禁或原因码；否则说明归因通道失效
    if result.matched < result.union:
        assert result.reason_distribution, "存在分歧但没有归因结果"


def test_numeric_precision_metrics_present(result):
    assert result.price_mismatch >= 0
    assert result.confidence_mismatch >= 0
    assert result.max_confidence_delta >= 0.0


def test_parity_is_deterministic():
    first = run_parity(generate_bars(count=300, seed=7))
    second = run_parity(generate_bars(count=300, seed=7))
    assert (first.legacy_intents, first.core_intents, first.matched, first.union) == (
        second.legacy_intents,
        second.core_intents,
        second.matched,
        second.union,
    )


def test_report_contains_five_layers(result):
    markdown = render_markdown(result, generated_at="2026-11-12 00:00:00")
    for layer in ("L1", "L2", "L3", "L4", "L5"):
        assert f"| {layer}" in markdown
    assert "ctx_hash" in markdown
