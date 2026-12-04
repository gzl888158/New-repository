"""Qbot 监督器：实盘只读规则、纸面 fail-closed 门禁、状态写入隔离。"""
from __future__ import annotations

import json
import os
import time
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from qbot.broker import PaperSnapshot
from qbot.config import LivePolicy, PaperPolicy, SupervisorCfg
from qbot.supervisor import QbotSupervisor

NOW = datetime(2026, 12, 4, 14, 0, 0, tzinfo=timezone(timedelta(hours=8)))


def _cfg(tmp_path: Path) -> SupervisorCfg:
    return SupervisorCfg(
        check_interval_s=5.0, fail_closed=True,
        paper=PaperPolicy(daily_loss_pct=0.015, leverage_cap=3.0,
                          symbol_notional_cap_pct=0.35, max_orders_per_min=30,
                          max_orders_per_day=2000, min_free_margin_pct=0.20,
                          data_stale_after_s=15.0, max_future_s=5.0),
        live=LivePolicy(enabled=True, data_dir=str(tmp_path / "data"),
                        heartbeat_stale_after_s=90.0,
                        risk_status_stale_after_s=120.0, daily_loss_pct=0.015,
                        max_orders_per_min=30, max_orders_per_day=2000,
                        tz_offset_hours=8),
    )


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _healthy(tmp_path: Path, *, hb_age_s=5.0, risk_age_s=5.0, equity=1000.0,
             ks_enabled=False, orders=()) -> None:
    data = tmp_path / "data"
    last = (NOW - timedelta(seconds=hb_age_s)).isoformat(timespec="seconds")
    _write_json(data / "heartbeat.json",
                {"pid": 1, "status": "running", "last_update": last})
    _write_json(data / "risk_status.json", {"current_equity": equity, "is_paused": False})
    risk = data / "risk_status.json"
    ts = NOW.timestamp() - risk_age_s
    os.utime(risk, (ts, ts))
    _write_json(data / "kill_switch_state.json",
                {"enabled": ks_enabled, "reason": "test"})
    db = data / "orders.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE IF NOT EXISTS orders (create_time REAL)")
    for ts in orders:
        con.execute("INSERT INTO orders VALUES (?)", (ts,))
    con.commit()
    con.close()


def _sup(tmp_path: Path) -> QbotSupervisor:
    return QbotSupervisor(_cfg(tmp_path), runtime_dir=tmp_path / "runtime",
                          live_data_dir=tmp_path / "data", now_fn=lambda: NOW)


def _snap(equity=1000.0, gross=0.0, leverage=0.0, symbol_notional=None,
          liquidated=False) -> PaperSnapshot:
    return PaperSnapshot(ts=NOW.timestamp(), equity=equity, cash=equity,
                         gross_notional=gross, leverage=leverage,
                         positions={}, symbol_notional=symbol_notional or {},
                         liquidated=liquidated)


def test_allow_orders_fail_closed_before_first_gate(tmp_path):
    assert _sup(tmp_path).allow_orders() is False


def test_healthy_live_report_is_green(tmp_path):
    _healthy(tmp_path)
    report = _sup(tmp_path).check_live()
    assert report.status == "GREEN", report.breaches
    assert report.observed["equity"] == pytest.approx(1000.0)
    assert report.observed["orders_last_min"] == 0


def test_stale_heartbeat_is_critical(tmp_path):
    _healthy(tmp_path, hb_age_s=200.0)
    report = _sup(tmp_path).check_live()
    assert report.status == "RED"
    assert any(b.rule == "heartbeat_stale" for b in report.breaches)


def test_stale_risk_status_is_critical(tmp_path):
    _healthy(tmp_path, risk_age_s=500.0)
    report = _sup(tmp_path).check_live()
    assert any(b.rule == "risk_status_stale" for b in report.breaches)


def test_missing_heartbeat_fail_closed(tmp_path):
    report = _sup(tmp_path).check_live()
    assert report.status == "RED"
    assert any(b.rule == "heartbeat_unreadable" for b in report.breaches)


def test_kill_switch_enabled_is_info_not_red(tmp_path):
    _healthy(tmp_path, ks_enabled=True)
    report = _sup(tmp_path).check_live()
    rules = [b.rule for b in report.breaches]
    assert "kill_switch_enabled" in rules
    assert report.status == "GREEN"


def test_live_daily_loss_candidate(tmp_path):
    _healthy(tmp_path, equity=980.0)
    _write_json(tmp_path / "runtime" / "live_supervisor_state.json",
                {"day": "2026-12-04", "equity_anchor": 1000.0})
    report = _sup(tmp_path).check_live()
    assert any(b.rule == "live_daily_loss_candidate" for b in report.breaches)
    assert report.status == "RED"


def test_live_order_rate_critical(tmp_path):
    now_ts = NOW.timestamp()
    _healthy(tmp_path, orders=[now_ts - 5] * 35)
    report = _sup(tmp_path).check_live()
    assert report.observed["orders_last_min"] == 35
    assert any(b.rule == "live_order_rate_min" for b in report.breaches)


def test_check_live_never_writes_live_dir(tmp_path):
    _healthy(tmp_path)
    before = {p.name for p in (tmp_path / "data").iterdir()}
    _sup(tmp_path).check_live()
    after = {p.name for p in (tmp_path / "data").iterdir()}
    assert before == after


def test_gate_paper_healthy_allows(tmp_path):
    sup = _sup(tmp_path)
    verdict = sup.gate_paper(_snap(), {}, 0.5, 1000.0)
    assert verdict.status == "GREEN" and verdict.allow_orders is True


def test_gate_paper_feed_missing_halts(tmp_path):
    sup = _sup(tmp_path)
    verdict = sup.gate_paper(_snap(), {}, None, 1000.0)
    assert verdict.status == "RED" and verdict.allow_orders is False
    assert any(b.rule == "feed_missing" for b in verdict.breaches)


def test_gate_paper_stale_and_clock_skew(tmp_path):
    sup = _sup(tmp_path)
    assert any(b.rule == "data_stale"
               for b in sup.gate_paper(_snap(), {}, 20.0, 1000.0).breaches)
    assert any(b.rule == "clock_skew"
               for b in sup.gate_paper(_snap(), {}, -10.0, 1000.0).breaches)


def test_gate_paper_daily_loss(tmp_path):
    sup = _sup(tmp_path)
    verdict = sup.gate_paper(_snap(equity=984.0), {}, 0.5, 1000.0)
    assert verdict.status == "RED"
    assert any(b.rule == "daily_loss" for b in verdict.breaches)


def test_gate_paper_leverage_and_margin(tmp_path):
    sup = _sup(tmp_path)
    verdict = sup.gate_paper(_snap(equity=1000.0, gross=4000.0, leverage=4.0), {}, 0.5, 1000.0)
    rules = [b.rule for b in verdict.breaches]
    assert "leverage_cap" in rules and "margin_floor" in rules


def test_gate_paper_symbol_cap(tmp_path):
    sup = _sup(tmp_path)
    verdict = sup.gate_paper(_snap(symbol_notional={"BTC-USDT-SWAP": 400.0}), {}, 0.5, 1000.0)
    assert any(b.rule == "symbol_cap" for b in verdict.breaches)


def test_gate_paper_order_rate(tmp_path):
    sup = _sup(tmp_path)
    now = time.time()  # gate_paper 的频率窗口用 wall clock
    for _ in range(30):
        sup.record_paper_order(now)
    verdict = sup.gate_paper(_snap(), {}, 0.5, 1000.0)
    assert any(b.rule == "order_rate_min" for b in verdict.breaches)
    assert verdict.allow_orders is False


def test_status_event_written_only_to_runtime(tmp_path):
    _healthy(tmp_path)
    sup = _sup(tmp_path)
    report = sup.check_live()
    sup.record_live_status(report)
    assert (tmp_path / "runtime" / "live_status.json").exists()
    assert not (tmp_path / "data" / "live_status.json").exists()
    # 状态迁移事件写在 runtime
    assert (tmp_path / "runtime" / "events.jsonl").exists()
