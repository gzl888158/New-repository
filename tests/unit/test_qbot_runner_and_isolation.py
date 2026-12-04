"""Qbot 运行器（桩行情）：门禁、延迟执行、账本、停机；以及配置与隔离约束。"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from qbot.config import (DEFAULT_CONFIG, FeedCfg, LatencyCfg, LivePolicy, PaperCfg,
                         PaperPolicy, QbotConfig, StrategyCfg, SupervisorCfg,
                         load_config)
from qbot.feed import Instrument, Snapshot, Ticker
from qbot.runner import PaperRunner


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += max(dt, 0.0)


class StubFeed:
    def __init__(self, clock: Clock, instrument: Instrument, stale_ts_ms: int | None = None):
        self.clock = clock
        self.instrument = instrument
        self.stale_ts_ms = stale_ts_ms
        self.n = 0

    def load_instruments(self, symbols):
        return {s: self.instrument for s in symbols}

    def recent_rtts(self):
        return []

    def poll(self, symbols):
        self.n += 1
        mid = 100.0 + self.n
        snap = Snapshot(local_ts=self.clock())
        for s in symbols:
            ts = self.stale_ts_ms if self.stale_ts_ms is not None else int(self.clock() * 1000)
            snap.tickers[s] = Ticker(s, bid=mid - 0.05, ask=mid + 0.05, last=mid,
                                     bid_sz=1000.0, ask_sz=1000.0, ts_ms=ts)
        return snap


def _cfg(tmp_path: Path) -> QbotConfig:
    return QbotConfig(
        feed=FeedCfg(base_url="https://example.invalid", proxy=None,
                     timeout_s=5.0, symbols=("BTC-USDT-SWAP",)),
        paper=PaperCfg(poll_interval_s=1.0, initial_equity_usdt=1000.0,
                       taker_fee=0.0005, maker_fee=0.0002, min_notional_usdt=5.0,
                       maintenance_margin_rate=0.005,
                       state_dir=str(tmp_path / "runtime")),
        latency=LatencyCfg(mode="static", scale=1.0, fixed_overhead_ms=0.0,
                           floor_ms=1000.0, max_ms=4000.0, fallback_ms=(1000.0,)),
        strategies={
            "momentum": StrategyCfg("momentum", {
                "enabled": True, "qty_usdt": 25.0, "lookback_ticks": 1,
                "threshold_bps": 1.0, "take_profit_bps": 10.0,
                "stop_bps": 100.0, "max_hold_ticks": 10}),
            "meanrev": StrategyCfg("meanrev", {"enabled": False}),
            "maker": StrategyCfg("maker", {"enabled": False}),
        },
        supervisor=SupervisorCfg(
            check_interval_s=5.0, fail_closed=True,
            paper=PaperPolicy(daily_loss_pct=0.015, leverage_cap=3.0,
                              symbol_notional_cap_pct=0.35, max_orders_per_min=30,
                              max_orders_per_day=2000, min_free_margin_pct=0.20,
                              data_stale_after_s=15.0, max_future_s=5.0),
            live=LivePolicy(enabled=False, data_dir=str(tmp_path / "data"),
                            heartbeat_stale_after_s=90.0,
                            risk_status_stale_after_s=120.0, daily_loss_pct=0.015,
                            max_orders_per_min=30, max_orders_per_day=2000,
                            tz_offset_hours=8)),
        source=tmp_path / "cfg.yaml")


def _instrument() -> Instrument:
    return Instrument(symbol="BTC-USDT-SWAP", ct_val=0.01, lot_sz=0.01,
                      min_sz=0.01, tick_sz=0.1, lever=100.0)


def test_runner_round_trip_and_reports(tmp_path):
    clock = Clock()
    feed = StubFeed(clock, _instrument())
    cfg = _cfg(tmp_path)
    runner = PaperRunner(cfg, feed=feed, tag="stub", now_fn=clock,
                         sleep_fn=clock.sleep)
    report = runner.run(max_ticks=8)
    assert (runner.run_dir / "journal.jsonl").exists()
    assert (runner.run_dir / "report.md").exists()
    assert (runner.run_dir / "report.json").exists()
    assert report["fills"] >= 2
    assert report["round_trips"] >= 1
    assert abs(report["final_equity"] - 1000.0) < 100.0


def test_runner_halts_on_stale_feed(tmp_path):
    clock = Clock()
    feed = StubFeed(clock, _instrument(), stale_ts_ms=1)
    cfg = _cfg(tmp_path)
    runner = PaperRunner(cfg, feed=feed, tag="stale", now_fn=clock,
                         sleep_fn=clock.sleep)
    report = runner.run(max_ticks=3)
    assert report["halted"] is True
    assert (runner.run_dir / "halt.json").exists()
    assert any(b["rule"] == "data_stale" for b in report["breaches"])


def test_default_config_caps_match_signed_envelope():
    cfg = load_config(DEFAULT_CONFIG)
    assert cfg.supervisor.paper.leverage_cap <= 3.0
    assert cfg.supervisor.paper.daily_loss_pct <= 0.02
    assert cfg.supervisor.live.daily_loss_pct <= 0.02
    assert cfg.feed.symbols
    assert cfg.supervisor.fail_closed is True


def test_qbot_package_has_no_trading_core_imports():
    forbidden = {"core", "risk", "execution", "services", "kernel", "orchestration",
                 "monitoring", "dashboard", "decision", "eval", "analysis",
                 "backtest", "strategies", "live", "utils", "configs", "data",
                 "review", "sandbox", "visualize", "scripts", "tests", "tools"}
    qbot_dir = Path(__file__).resolve().parents[2] / "qbot"
    offenders = []
    for path in qbot_dir.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            roots = []
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                roots = [node.module.split(".")[0]]
            for root in roots:
                if root in forbidden:
                    offenders.append(f"{path.name}: {root}")
    assert not offenders, offenders
