"""Qbot 纸面引擎守护器：跨熔断/崩溃的持续高频运行。

职责（与 fail-closed 一致，不放宽任何门禁）：
- 子进程运行 scripts/qbot_run.py --duration 0，每次重启换新 tag；
- 子进程存活但心跳陈旧 > stale_after_s（启动宽限期除外）→ 强杀并按 stale_hang 处理；
- 每次终止后从 journal 重建 report.json/report.md（被强杀也有报告）；
- 熔断（halt.json）走熔断冷却，崩溃走崩溃冷却；冷却按 1s 切片，可随时中断；
- 连续 consecutive_halt_limit 次熔断，或滑动窗口内终止次数 >= max_restarts_in_window
  → RED 停机，需人工介入（不自动绕过）；
- 只写 state_dir（默认 runtime/qbot/）：daemon_status.json / daemon_events.jsonl /
  logs/<tag>.{out,err}.log。

已知边界：守护器自身被强杀时子进程会残留（Windows 无作业对象绑定），
操作员用 taskkill 清理即可；子进程状态与账本都在 runtime/qbot/。

用法：
  .venv/Scripts/python.exe scripts/qbot_daemon.py            # 常驻；Ctrl+C 退出
  .venv/Scripts/python.exe scripts/qbot_daemon.py --stale-after 90 --max-restarts 6
退出码：interrupted=0，stopped_red=2。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Deque, List, Optional, Protocol, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qbot.metrics import build_report, render_markdown  # noqa: E402
from qbot.state import append_jsonl, atomic_write_json, iso_now, utc_stamp  # noqa: E402

TERMINAL_KINDS = ("halt", "crash", "stale_hang")


class Child(Protocol):
    pid: int

    def poll(self) -> Optional[int]: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: Optional[float] = None) -> int: ...


class _PopenChild:
    """Popen 包装：kill/terminate 一律按进程树杀。

    本机 .venv/Scripts/python.exe 是启动器（shim），真正的引擎在它的子进程；
    对 shim 单独 TerminateProcess 会留下孤儿引擎继续下单/写账本。因此用
    taskkill /T /F 杀整棵树（2026-12-04 实证：一个 qbot_run 会话 = shim + base）。
    """

    def __init__(self, popen: subprocess.Popen) -> None:
        self._p = popen
        self.pid = popen.pid

    def poll(self) -> Optional[int]:
        return self._p.poll()

    def wait(self, timeout: Optional[float] = None) -> int:
        return self._p.wait(timeout=timeout)

    def terminate(self) -> None:
        self._tree_kill()

    def kill(self) -> None:
        self._tree_kill()

    def _tree_kill(self) -> None:
        if self._p.poll() is not None:
            return
        try:
            subprocess.run(["taskkill", "/PID", str(self.pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            self._p.kill()


@dataclass(frozen=True)
class DaemonCfg:
    state_dir: Path
    config_path: str
    python_exe: str
    runner_script: str
    check_interval_s: float = 2.0
    status_every_s: float = 10.0
    crash_cooldown_s: float = 30.0
    halt_cooldown_s: float = 120.0
    stale_after_s: float = 90.0
    startup_grace_s: float = 30.0
    max_restarts_in_window: int = 6
    window_s: float = 3600.0
    consecutive_halt_limit: int = 3


class Daemon:
    def __init__(self, cfg: DaemonCfg,
                 spawn_fn: Optional[Callable[[DaemonCfg, str], Child]] = None,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 now_fn: Callable[[], float] = time.time,
                 interrupt_fn: Optional[Callable[[], bool]] = None) -> None:
        self.cfg = cfg
        self._spawn_impl = spawn_fn or self._spawn_subprocess
        self._sleep = sleep_fn
        self._now = now_fn
        self._user_interrupt = interrupt_fn or (lambda: False)
        self._child: Optional[Child] = None
        self._log_files: List[object] = []
        self._window: Deque[Tuple[float, str]] = deque()
        self._halt_streak = 0
        self._spawns = 0
        self._tags: List[str] = []
        self.events_path = cfg.state_dir / "daemon_events.jsonl"
        self.status_path = cfg.state_dir / "daemon_status.json"

    # ---- 公共入口 ---------------------------------------------------
    def run(self) -> dict:
        outcome = "interrupted"
        try:
            while True:
                self._spawns += 1
                tag = f"hf_{utc_stamp()}_r{self._spawns:02d}_{os.getpid() % 1000:03d}"
                self._tags.append(tag)
                self._event({"event": "spawn", "tag": tag})
                child: Optional[Child] = None
                try:
                    child = self._spawn_impl(self.cfg, tag)
                except OSError as exc:
                    # 解释器缺失/被杀软锁住等：按崩溃计入窗口与冷却，不拖垮守护器
                    self._event({"event": "spawn_failed", "tag": tag,
                                 "error": f"{type(exc).__name__}: {exc}"})
                    kind = "crash"
                else:
                    self._child = child
                    self._event({"event": "spawned", "tag": tag, "pid": child.pid})
                    self._write_status("running", tag=tag, child=child)
                    kind = self._monitor(child, tag)
                self._finalize_report(self.cfg.state_dir / "runs" / tag, tag)
                if kind == "interrupted":
                    outcome = "interrupted"
                    break
                self._event({"event": kind, "tag": tag,
                             "returncode": child.poll() if child is not None else None})
                stop_red, why = self._should_stop_red(kind)
                if stop_red:
                    self._event({"event": "stopped_red", "why": why})
                    outcome = "stopped_red"
                    break
                cooldown = (self.cfg.halt_cooldown_s if kind == "halt"
                            else self.cfg.crash_cooldown_s)
                self._event({"event": "cooldown", "tag": tag, "seconds": cooldown})
                self._write_status("cooldown", tag=tag, child=None)
                if self._sleep_sliced(cooldown):
                    outcome = "interrupted"
                    break
        except KeyboardInterrupt:
            if self._child is not None:
                self._stop_child(self._child)
            if self._tags:
                self._finalize_report(self.cfg.state_dir / "runs" / self._tags[-1],
                                      self._tags[-1])
            outcome = "interrupted"
        self._close_logs()
        self._event({"event": outcome})
        self._write_status(outcome, tag=None, child=None)
        return {"outcome": outcome, "spawns": self._spawns,
                "tags": list(self._tags), "state_root": str(self.cfg.state_dir)}

    # ---- 子进程监护 -------------------------------------------------
    def _monitor(self, child: Child, tag: str) -> str:
        run_dir = self.cfg.state_dir / "runs" / tag
        spawned_at = self._now()
        last_status = spawned_at
        while True:
            if self._user_interrupt():
                self._stop_child(child)
                return "interrupted"
            code = child.poll()
            if code is not None:
                if (run_dir / "halt.json").exists():
                    return "halt"
                return "crash"
            age = self._heartbeat_age(run_dir, spawned_at)
            if age is not None and age > self.cfg.stale_after_s:
                self._event({"event": "stale_heartbeat", "tag": tag,
                             "age_s": round(age, 1)})
                self._stop_child(child, force=True)
                return "stale_hang"
            now = self._now()
            if now - last_status >= self.cfg.status_every_s:
                self._write_status("running", tag=tag, child=child,
                                   heartbeat_age_s=age)
                last_status = now
            self._sleep(self.cfg.check_interval_s)

    def _heartbeat_age(self, run_dir: Path, spawned_at: float) -> Optional[float]:
        """心跳存在 → 文件年龄；不存在 → 距启动时间（受启动宽限约束）。"""
        hb = run_dir / "heartbeat.json"
        try:
            mtime = hb.stat().st_mtime
        except OSError:
            age = self._now() - spawned_at
            return None if age <= self.cfg.startup_grace_s else age
        return self._now() - mtime

    def _stop_child(self, child: Child, force: bool = False) -> None:
        try:
            if force:
                child.kill()
            else:
                child.terminate()
        except OSError:
            pass
        try:
            child.wait(timeout=5.0)
        except Exception:  # 子进程可能已退出；不让清理失败拖垮守护器
            try:
                child.kill()
                child.wait(timeout=5.0)
            except Exception:
                pass
        self._child = None
        self._close_logs()

    # ---- 停机策略 ---------------------------------------------------
    def _should_stop_red(self, kind: str) -> Tuple[bool, str]:
        if kind not in TERMINAL_KINDS:
            return False, ""
        now = self._now()
        self._window.append((now, kind))
        while self._window and now - self._window[0][0] > self.cfg.window_s:
            self._window.popleft()
        self._halt_streak = self._halt_streak + 1 if kind == "halt" else 0
        if self._halt_streak >= self.cfg.consecutive_halt_limit:
            return True, f"consecutive_halts={self._halt_streak}"
        if len(self._window) >= self.cfg.max_restarts_in_window:
            return True, f"restarts_in_{self.cfg.window_s:.0f}s={len(self._window)}"
        return False, ""

    def _sleep_sliced(self, seconds: float) -> bool:
        """按 1s 切片休眠；返回 True 表示被中断。"""
        remaining = float(seconds)
        while remaining > 0:
            if self._user_interrupt():
                return True
            chunk = min(1.0, remaining)
            self._sleep(chunk)
            remaining -= chunk
        return self._user_interrupt()

    # ---- 报告重建 ---------------------------------------------------
    def _finalize_report(self, run_dir: Path, tag: str) -> None:
        if (run_dir / "report.json").exists():
            return
        journal = run_dir / "journal.jsonl"
        if not journal.exists():
            return
        try:
            report = build_report(journal)
            payload = asdict(report)
            payload.update({"tag": tag, "rebuilt_by": "qbot_daemon"})
            atomic_write_json(run_dir / "report.json", payload)
            (run_dir / "report.md").write_text(
                render_markdown(report, tag), encoding="utf-8")
            self._event({"event": "report_rebuilt", "tag": tag,
                         "round_trips": report.round_trips})
        except Exception as exc:  # 报告失败不拖垮守护器，进事件流
            self._event({"event": "report_failed", "tag": tag,
                         "error": f"{type(exc).__name__}: {exc}"})

    # ---- 真实子进程 -------------------------------------------------
    def _spawn_subprocess(self, cfg: DaemonCfg, tag: str) -> Child:
        logs = cfg.state_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        out = open(logs / f"{tag}.out.log", "ab")
        err = open(logs / f"{tag}.err.log", "ab")
        self._log_files = [out, err]
        args = [cfg.python_exe, "-X", "utf8", cfg.runner_script,
                "--config", cfg.config_path, "--duration", "0",
                "--tag", tag, "--state-dir", str(cfg.state_dir)]
        popen = subprocess.Popen(args, cwd=str(ROOT), stdout=out, stderr=err,
                                 stdin=subprocess.DEVNULL)
        return _PopenChild(popen)

    def _close_logs(self) -> None:
        for fh in self._log_files:
            try:
                fh.close()
            except OSError:
                pass
        self._log_files = []

    # ---- 状态落盘 ---------------------------------------------------
    def _event(self, payload: dict) -> None:
        record = {"ts": round(self._now(), 3), "iso": iso_now()}
        record.update(payload)
        append_jsonl(self.events_path, record)

    def _write_status(self, state: str, tag: Optional[str], child: Optional[Child],
                      heartbeat_age_s: Optional[float] = None) -> None:
        now = self._now()
        atomic_write_json(self.status_path, {
            "updated_at": iso_now(),
            "ts": round(now, 3),
            "daemon_pid": os.getpid(),
            "state": state,
            "child_pid": child.pid if child is not None else None,
            "child_tag": tag,
            "heartbeat_age_s": (round(heartbeat_age_s, 1)
                                if heartbeat_age_s is not None else None),
            "restarts_in_window": len(self._window),
            "window_s": self.cfg.window_s,
            "consecutive_halts": self._halt_streak,
            "spawns": self._spawns,
        })


def _default_python() -> str:
    venv = ROOT / ".venv" / "Scripts" / "python.exe"
    if venv.exists():
        return str(venv)
    return sys.executable


def main() -> int:
    parser = argparse.ArgumentParser(description="Qbot paper HFT daemon")
    parser.add_argument("--config", default=str(ROOT / "qbot" / "qbot.yaml"))
    parser.add_argument("--state-dir", default=str(ROOT / "runtime" / "qbot"))
    parser.add_argument("--python", default=_default_python())
    parser.add_argument("--runner", default=str(ROOT / "scripts" / "qbot_run.py"))
    parser.add_argument("--check-interval", type=float, default=2.0)
    parser.add_argument("--status-every", type=float, default=10.0)
    parser.add_argument("--stale-after", type=float, default=90.0)
    parser.add_argument("--crash-cooldown", type=float, default=30.0)
    parser.add_argument("--halt-cooldown", type=float, default=120.0)
    parser.add_argument("--max-restarts", type=int, default=6)
    parser.add_argument("--window", type=float, default=3600.0)
    parser.add_argument("--halt-limit", type=int, default=3)
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    cfg = DaemonCfg(
        state_dir=Path(args.state_dir),
        config_path=args.config,
        python_exe=args.python,
        runner_script=args.runner,
        check_interval_s=args.check_interval,
        status_every_s=args.status_every,
        stale_after_s=args.stale_after,
        crash_cooldown_s=args.crash_cooldown,
        halt_cooldown_s=args.halt_cooldown,
        max_restarts_in_window=args.max_restarts,
        window_s=args.window,
        consecutive_halt_limit=args.halt_limit,
    )
    summary = Daemon(cfg).run()
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return 0 if summary["outcome"] == "interrupted" else 2


if __name__ == "__main__":
    raise SystemExit(main())
