"""栈外看门狗（Windows 计划任务每 2 分钟执行一次）。

与交易栈没有任何父子关系，整栈被杀后仍能工作。判定与处置：
1. 心跳新鲜（age <= STALE_SECONDS）且 PID 存活且 8080 监听 → 视为存活，清零异常计数；
2. 否则累计异常；连续 CONSECUTIVE_LIMIT 次才允许拉起，避免瞬时抖动误拉起；
3. 拉起受限频约束（每小时 <= MAX_STARTS_PER_HOUR 次，两次间隔 >= MIN_INTERVAL_SECONDS），
   防重启风暴；拉起后等待 READY_SECONDS 复核心跳与端口；
4. 每次判定、拉起、失败原因都写入 logs/ops_watchdog.log 与 data/ops/watchdog_state.json，
   并通过 scripts/ops/alert_push.py 推送（未配置通道时落 data/alerts_outbox.jsonl）。

用法：
  python scripts/ops/external_watchdog.py            # 计划任务入口
  python scripts/ops/external_watchdog.py --status   # 只打印当前判定，不动作
  python scripts/ops/external_watchdog.py --self-test # 决策表自检（不触碰生产状态）
"""
import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HEARTBEAT = ROOT / "data" / "heartbeat.json"
STATE_DIR = ROOT / "data" / "ops"
STATE_FILE = STATE_DIR / "watchdog_state.json"
LOG_FILE = ROOT / "logs" / "ops_watchdog.log"

STALE_SECONDS = 120
CONSECUTIVE_LIMIT = 2
MAX_STARTS_PER_HOUR = 3
MIN_INTERVAL_SECONDS = 300
READY_SECONDS = 150
START_SCRIPT = "start.py"

sys.path.insert(0, str(ROOT))
try:
    from scripts.ops.alert_push import push_alert
except Exception:  # 单独运行时的兜底导入
    from alert_push import push_alert


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg: str) -> None:
    line = f"{_now()} | {msg}"
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    print(line)


def _load_state() -> dict:
    try:
        with STATE_FILE.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"anomaly_streak": 0, "start_history": [], "last_result": {}}


def _save_state(state: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except OSError as exc:
        _log(f"state_write_failed: {exc}")


def _read_heartbeat() -> dict:
    try:
        with HEARTBEAT.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    ctypes.windll.kernel32.CloseHandle(handle)
    return True


def _port_open(port: int = 8080, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=2.0):
            return True
    except OSError:
        return False


def probe() -> dict:
    hb = _read_heartbeat()
    age = None
    pid = int(hb.get("pid") or 0)
    try:
        last = datetime.fromisoformat(str(hb.get("last_update")))
        age = (datetime.now() - last).total_seconds()
    except (TypeError, ValueError):
        age = None
    alive_pid = _pid_alive(pid) if pid else False
    port = _port_open()
    healthy = age is not None and age <= STALE_SECONDS and alive_pid and port
    return {"heartbeat_age": None if age is None else round(age, 1), "pid": pid,
            "pid_alive": alive_pid, "port_8080": port, "healthy": healthy}


def decide(state: dict, snap: dict, now_ts: float) -> dict:
    """纯决策函数（供自检）：返回 action=noop|suspect|start|rate_limited 与理由。"""
    if snap["healthy"]:
        return {"action": "noop", "reason": "alive", "streak": 0}
    streak = int(state.get("anomaly_streak", 0)) + 1
    if streak < CONSECUTIVE_LIMIT:
        return {"action": "suspect", "reason": f"anomaly {streak}/{CONSECUTIVE_LIMIT}", "streak": streak}
    history = [t for t in state.get("start_history", []) if now_ts - float(t) < 3600]
    if len(history) >= MAX_STARTS_PER_HOUR:
        return {"action": "rate_limited", "reason": f"hourly cap {MAX_STARTS_PER_HOUR}", "streak": streak}
    if history and now_ts - float(history[-1]) < MIN_INTERVAL_SECONDS:
        return {"action": "rate_limited", "reason": "min interval", "streak": streak}
    return {"action": "start", "reason": "consecutive anomaly", "streak": streak}


def _start_stack() -> subprocess.Popen:
    flags = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    return subprocess.Popen(
        [sys.executable, START_SCRIPT],
        cwd=str(ROOT),
        creationflags=flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def _wait_ready(seconds: int = READY_SECONDS) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(5)
        if probe()["healthy"]:
            return True
    return False


def run(status_only: bool = False) -> int:
    state = _load_state()
    snap = probe()
    plan = decide(state, snap, time.time())
    _log(f"probe={json.dumps(snap, ensure_ascii=False)} decision={json.dumps(plan, ensure_ascii=False)}")

    if status_only:
        return 0

    state["anomaly_streak"] = plan["streak"]
    if plan["action"] in ("noop", "suspect", "rate_limited"):
        if plan["action"] == "rate_limited":
            _log("start suppressed by rate limit; evidence kept")
        state["last_result"] = {"ts": _now(), "action": plan["action"], "reason": plan["reason"], "probe": snap}
        _save_state(state)
        return 0

    try:
        proc = _start_stack()
        state.setdefault("start_history", []).append(time.time())
        state["start_history"] = state["start_history"][-20:]
        # 先落盘再等就绪：READY_SECONDS(150) 比任务周期(120s) 长，而 start.py 的清理会把
        # 本守护当成残留进程杀掉——历史只会在 _wait_ready 之后写，实例被杀就永远写不进去，
        # 「每小时 <= 3 次」和「间隔 >= 300s」两道闸因此失效（2026-11-17 半天 287 次拉起，
        # watchdog_state.json 冻结在最后一次成功写入的时刻）。
        _save_state(state)
        _log(f"stack down -> started start.py pid={proc.pid}")
        ok = _wait_ready()
        after = probe()
        state["last_result"] = {"ts": _now(), "action": "start", "ok": ok, "probe": after}
        state["anomaly_streak"] = 0 if ok else plan["streak"]
        _save_state(state)
        if ok:
            _log(f"recovered: probe={json.dumps(after, ensure_ascii=False)}")
            push_alert("CRITICAL", "交易栈已自动拉起", f"心跳/端口异常（{plan['reason']}）",
                       f"start.py pid={proc.pid}，就绪复核通过 pid={after['pid']}", "external_watchdog")
            return 0
        _log(f"recovery FAILED: probe={json.dumps(after, ensure_ascii=False)}")
        push_alert("CRITICAL", "交易栈自动拉起失败",
                   f"拉起后 {READY_SECONDS}s 内未就绪：{json.dumps(after, ensure_ascii=False)}",
                   f"已保留证据 {LOG_FILE}，等待人工介入", "external_watchdog")
        return 1
    except Exception as exc:
        state["last_result"] = {"ts": _now(), "action": "start", "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        _save_state(state)
        _log(f"start failed: {type(exc).__name__}: {exc}")
        push_alert("CRITICAL", "交易栈拉起异常", f"{type(exc).__name__}: {exc}", "未拉起，等待人工介入", "external_watchdog")
        return 1


def self_test() -> int:
    base = {"heartbeat_age": 5.0, "pid": 1, "pid_alive": True, "port_8080": True, "healthy": True}
    down = dict(base, heartbeat_age=600.0, pid_alive=False, port_8080=False, healthy=False)
    now = time.time()
    cases = [
        ("存活不动作", {"anomaly_streak": 3}, base, "noop"),
        ("首次异常仅计数", {"anomaly_streak": 0}, down, "suspect"),
        ("连续两次异常拉起", {"anomaly_streak": 1, "start_history": []}, down, "start"),
        ("一小时满额限频", {"anomaly_streak": 1, "start_history": [now - 60, now - 120, now - 180]}, down, "rate_limited"),
        ("间隔不足限频", {"anomaly_streak": 1, "start_history": [now - 30]}, down, "rate_limited"),
    ]
    failed = 0
    for name, state, snap, expect in cases:
        got = decide(state, snap, now)["action"]
        flag = "PASS" if got == expect else "FAIL"
        failed += 0 if got == expect else 1
        print(f"{flag} {name}: expect={expect} got={got}")
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--status", action="store_true", help="只打印判定，不动作")
    parser.add_argument("--self-test", action="store_true", help="决策表自检，不触碰生产状态")
    args = parser.parse_args()
    if args.self_test:
        sys.exit(self_test())
    sys.exit(run(status_only=args.status))
