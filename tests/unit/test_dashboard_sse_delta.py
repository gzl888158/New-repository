"""SSE 增量快照差分逻辑单测。"""
import pytest

from dashboard.dashboard_routes import _diff_dashboard_snapshot


def test_first_frame_returns_full_snapshot():
    cur = {"account": {"equity": 100}, "timestamp": "t1"}
    assert _diff_dashboard_snapshot(None, cur) == cur
    assert _diff_dashboard_snapshot({}, cur) == cur


def test_unchanged_fields_are_excluded():
    prev = {"account": {"equity": 100}, "orderbook_summary": {"bids": []}}
    cur = {"account": {"equity": 100}, "orderbook_summary": {"bids": []}, "timestamp": "t2"}
    assert _diff_dashboard_snapshot(prev, cur) == {"timestamp": "t2"}


def test_changed_and_new_fields_are_included():
    prev = {"account": {"equity": 100}, "timestamp": "t1"}
    cur = {"account": {"equity": 120}, "risk_dashboard": {"level": "high"}, "timestamp": "t2"}
    assert _diff_dashboard_snapshot(prev, cur) == {
        "account": {"equity": 120},
        "risk_dashboard": {"level": "high"},
        "timestamp": "t2",
    }


def test_no_change_yields_empty_payload():
    prev = {"account": {"equity": 100}}
    assert _diff_dashboard_snapshot(prev, dict(prev)) == {}
