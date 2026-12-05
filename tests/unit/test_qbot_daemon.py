"""Qbot 守护器：跨崩溃/熔断的持续运行策略（假时钟、假子进程、真实状态文件）。

覆盖：
- 崩溃后按冷却重启，换新 tag，事件与状态落盘；
- 熔断（halt.json）走熔断冷却；连续 3 次熔断 → RED 停机（需人工介入）；
- 滑动窗口内重启次数达到上限 → RED 停机；
- 子进程存活但心跳陈旧 → 强杀并按 stale_hang 处理；
- 被强杀的 run 也能产出 report.json / report.md（从 journal 重建）；
- 冷却期中断立即退出，不再重启。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts.qbot_daemon import Daemon, DaemonCfg

ROOT = Path(__file__).resolve().parents[2]


class FakeChild:
    _pid = 50000

    def __init__(self, polls):
        assert polls
        self.polls = list(polls)
        self.pid = FakeChild._pid
        FakeChild._pid += 1
        self.terminated = False
        self.killed = False
        self.returncode = None

    def poll(self):
        code = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if code is not None:
            self.returncode = int(code)
        return code

    def terminate(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15

    def kill(self):
        self.killed = True
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode if self.returncode is not None else -15


class Harness:
    """假时钟 + 假 spawn；真实 atomic JSON 落盘。"""

    def __init__(self, tmp_path: Path):
        self.state_root = tmp_path / "runtime"
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.t = 1_000_000.0
        self.children: list[FakeChild] = []
        self.spawned: list[str] = []
        self.sleeps: list[float] = []
        self.halt_tags: set[str] = set()
        self.old_heartbeat_tags: set[str] = set()
        self.journal_tags: set[str] = set()
        self.interrupt_when = None  # callable() -> bool

    # --- 注入点 ---
    def now(self):
        return self.t

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.t += max(0.0, dt)

    def interrupt(self):
        return bool(self.interrupt_when and self.interrupt_when())

    def spawn(self, cfg, tag):
        self.spawned.append(tag)
        run_dir = cfg.state_dir / "runs" / tag
        run_dir.mkdir(parents=True, exist_ok=True)
        if tag in self.halt_tags:
            (run_dir / "halt.json").write_text(
                json.dumps({"breaches": [{"rule": "feed_missing"}]}), encoding="utf-8")
        if tag in self.old_heartbeat_tags:
            hb = run_dir / "heartbeat.json"
            hb.write_text("{}", encoding="utf-8")
            old = self.t - 500.0
            os.utime(hb, (old, old))
        if tag in self.journal_tags:
            journal = run_dir / "journal.jsonl"
            with open(journal, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "fill", "fill": {
                    "ts": self.t, "symbol": "BTC-USDT-SWAP", "side": "buy",
                    "qty": 0.01, "px": 100.0, "fee": 0.0005, "kind": "taker",
                    "strategy": "momentum", "tag": "entry"}}) + "\n")
                fh.write(json.dumps({"type": "fill", "fill": {
                    "ts": self.t + 1, "symbol": "BTC-USDT-SWAP", "side": "sell",
                    "qty": 0.01, "px": 101.0, "fee": 0.0005, "kind": "taker",
                    "strategy": "momentum", "tag": "exit"}}) + "\n")
        return self.children.pop(0)

    def events(self) -> list[dict]:
        path = self.state_root / "daemon_events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def status(self) -> dict:
        return json.loads((self.state_root / "daemon_status.json")
                          .read_text(encoding="utf-8"))


def make_daemon(h: Harness, **overrides) -> Daemon:
    cfg = DaemonCfg(
        state_dir=h.state_root,
        config_path=str(ROOT / "qbot" / "qbot.yaml"),
        python_exe="python",
        runner_script=str(ROOT / "scripts" / "qbot_run.py"),
        check_interval_s=2.0,
        status_every_s=10.0,
        crash_cooldown_s=30.0,
        halt_cooldown_s=120.0,
        stale_after_s=90.0,
        startup_grace_s=30.0,
        max_restarts_in_window=6,
        window_s=3600.0,
        consecutive_halt_limit=3,
    )
    if overrides:
        from dataclasses import replace
        cfg = replace(cfg, **overrides)
    return Daemon(cfg, spawn_fn=h.spawn, sleep_fn=h.sleep,
                  now_fn=h.now, interrupt_fn=h.interrupt)


def test_crash_restarts_with_new_tag_then_interrupt(tmp_path):
    h = Harness(tmp_path)
    h.children = [FakeChild([None, 1]), FakeChild([None])]

    def inter():
        return len(h.spawned) >= 2

    h.interrupt_when = inter
    summary = make_daemon(h).run()
    assert summary["outcome"] == "interrupted"
    assert len(h.spawned) == 2
    assert h.spawned[0] != h.spawned[1]
    kinds = [e["event"] for e in h.events()]
    assert "spawn" in kinds
    assert "crash" in kinds
    assert "interrupted" in kinds
    assert h.status()["state"] == "interrupted"
    # 崩溃冷却按秒切片累计 30s
    assert sum(h.sleeps) >= 30.0


def test_three_consecutive_halts_stop_red(tmp_path):
    h = Harness(tmp_path)
    h.children = [FakeChild([None, 0]) for _ in range(3)]
    original_spawn = h.spawn

    def spawn_halt(cfg, tag):
        h.halt_tags.add(tag)
        return original_spawn(cfg, tag)

    h.spawn = spawn_halt
    summary = make_daemon(h).run()
    assert summary["outcome"] == "stopped_red"
    assert len(h.spawned) == 3
    kinds = [e["event"] for e in h.events()]
    assert kinds.count("halt") == 3
    assert "stopped_red" in kinds
    assert h.status()["state"] == "stopped_red"
    # 两次熔断冷却 120s（第三次直接 RED，不再冷却）
    assert sum(h.sleeps) >= 240.0


def test_window_cap_stops_crash_loop(tmp_path):
    h = Harness(tmp_path)
    h.children = [FakeChild([None, 1]) for _ in range(2)]
    summary = make_daemon(h, max_restarts_in_window=2).run()
    assert summary["outcome"] == "stopped_red"
    assert len(h.spawned) == 2
    assert h.status()["state"] == "stopped_red"


def test_stale_heartbeat_killed_and_restarted(tmp_path):
    h = Harness(tmp_path)
    child1 = FakeChild([None])
    child2 = FakeChild([None])
    h.children = [child1, child2]
    original_spawn = h.spawn

    def spawn_stale(cfg, tag):
        h.old_heartbeat_tags.add(tag)
        return original_spawn(cfg, tag)

    h.spawn = spawn_stale

    def inter():
        return len(h.spawned) >= 2

    h.interrupt_when = inter
    summary = make_daemon(h).run()
    assert summary["outcome"] == "interrupted"
    assert child1.killed or child1.terminated
    kinds = [e["event"] for e in h.events()]
    assert "stale_hang" in kinds
    assert len(h.spawned) == 2


def test_hard_killed_run_gets_report_rebuilt_from_journal(tmp_path):
    h = Harness(tmp_path)
    h.children = [FakeChild([None])]
    original_spawn = h.spawn

    def spawn_journal(cfg, tag):
        h.old_heartbeat_tags.add(tag)
        h.journal_tags.add(tag)
        return original_spawn(cfg, tag)

    h.spawn = spawn_journal

    def inter():
        return len(h.spawned) >= 1

    h.interrupt_when = inter
    make_daemon(h).run()
    run_dir = h.state_root / "runs" / h.spawned[0]
    assert (run_dir / "report.json").exists()
    assert (run_dir / "report.md").exists()
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert report["round_trips"] == 1


def test_interrupt_during_cooldown_exits_without_respawn(tmp_path):
    h = Harness(tmp_path)
    h.children = [FakeChild([None, 1])]
    deadline = h.t + 5.0

    def inter():
        return h.t >= deadline

    h.interrupt_when = inter
    summary = make_daemon(h).run()
    assert summary["outcome"] == "interrupted"
    assert len(h.spawned) == 1


def test_spawn_failure_retries_without_crash(tmp_path):
    h = Harness(tmp_path)
    h.children = [FakeChild([None])]
    failures = {"left": 1}
    real_spawn = h.spawn

    def flaky_spawn(cfg, tag):
        if failures["left"] > 0:
            failures["left"] -= 1
            h.spawned.append(tag)
            raise OSError("exe not found")
        return real_spawn(cfg, tag)

    h.spawn = flaky_spawn

    def inter():
        return len(h.spawned) >= 2

    h.interrupt_when = inter
    summary = make_daemon(h).run()
    assert summary["outcome"] == "interrupted"
    kinds = [e["event"] for e in h.events()]
    assert "spawn_failed" in kinds
    # 崩溃冷却（30s 切片）发生过一次
    assert sum(h.sleeps) >= 30.0
    assert h.status()["state"] == "interrupted"
