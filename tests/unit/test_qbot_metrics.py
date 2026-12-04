"""纸面报告：FIFO 回合、成本比、bootstrap CI 判据。"""
from __future__ import annotations

from pathlib import Path

import pytest

from qbot.metrics import build_report, render_markdown
from qbot.state import append_jsonl


def _fill(ts, side, qty, px, fee=0.0, strategy="s", symbol="BTC-USDT-SWAP"):
    return {"type": "fill", "fill": {
        "ts": ts, "symbol": symbol, "side": side, "qty": qty, "px": px,
        "fee": fee, "kind": "taker", "strategy": strategy, "tag": "x",
        "latency_ms": 0.0, "cash_after": 0.0, "equity_after": 0.0}}


def _tick(equity):
    return {"type": "tick", "equity": equity}


def _journal(tmp_path: Path, records) -> Path:
    path = tmp_path / "journal.jsonl"
    for rec in records:
        append_jsonl(path, rec)
    return path


def test_single_profitable_trip_promotes_when_sample_allows(tmp_path):
    path = _journal(tmp_path, [
        _fill(1.0, "buy", 0.01, 100.0, fee=0.0005),
        _fill(2.0, "sell", 0.01, 102.0, fee=0.0005),
        _tick(1000.0), _tick(1002.0),
    ])
    report = build_report(path, min_round_trips=1)
    assert report.round_trips == 1
    assert report.gross_total == pytest.approx(0.02)
    assert report.net_total == pytest.approx(0.019)
    assert report.net_to_cost == pytest.approx(19.0)
    assert report.verdict == "PROMOTE_ELIGIBLE"


def test_insufficient_sample(tmp_path):
    path = _journal(tmp_path, [
        _fill(1.0, "buy", 0.01, 100.0), _fill(2.0, "sell", 0.01, 101.0)])
    report = build_report(path, min_round_trips=5)
    assert report.verdict == "INSUFFICIENT"


def test_zero_mean_ci_crosses_zero_rejects(tmp_path):
    records = []
    ts = 1.0
    for i in range(10):
        records.append(_fill(ts, "buy", 0.01, 100.0))
        records.append(_fill(ts + 0.5, "sell", 0.01, 101.0))
        ts += 1.0
    for i in range(10):
        records.append(_fill(ts, "buy", 0.01, 100.0))
        records.append(_fill(ts + 0.5, "sell", 0.01, 99.0))
        ts += 1.0
    path = _journal(tmp_path, records)
    report = build_report(path, min_round_trips=5)
    assert report.round_trips == 20
    assert report.ci_low <= 0 <= report.ci_high
    assert report.verdict == "REJECT"


def test_drawdown_and_strategy_breakdown(tmp_path):
    path = _journal(tmp_path, [
        _fill(1.0, "buy", 0.01, 100.0, strategy="a"),
        _fill(2.0, "sell", 0.01, 101.0, strategy="a"),
        _fill(3.0, "sell", 0.01, 100.0, strategy="b"),
        _fill(4.0, "buy", 0.01, 99.0, strategy="b"),
        _tick(1000.0), _tick(950.0), _tick(1010.0),
    ])
    report = build_report(path, min_round_trips=2)
    assert set(report.per_strategy) == {"a", "b"}
    assert report.max_drawdown == pytest.approx(0.05)
    md = render_markdown(report, "unit")
    assert "Qbot" in md and "| a |" in md


def test_forced_close_counts_against_opening_strategy(tmp_path):
    path = _journal(tmp_path, [
        _fill(1.0, "buy", 0.01, 100.0, fee=0.0005, strategy="meanrev"),
        _fill(2.0, "sell", 0.01, 99.0, fee=0.0005, strategy="qbot_l0"),
    ])
    report = build_report(path, min_round_trips=1)
    assert report.round_trips == 1
    assert report.per_strategy["meanrev"]["net"] < 0
    assert "qbot_l0" not in report.per_strategy
