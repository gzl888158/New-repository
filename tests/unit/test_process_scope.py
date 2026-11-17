"""栈进程作用域契约（#100）：清理与自愈只许对交易栈自身进程动手。

2026-11-17 的自噬循环：外部守护每 2 分钟拉起 `start.py`，`start.py` 的 [1/5] 清理按
「命令行含 okx_quant_trading」杀进程，于是把拉起它的守护实例、pytest 全量回归、
`_probe_*` 探针一并杀掉：
- 守护在 `_wait_ready()`（150s > 任务周期 120s）里被杀 → `start_history` 永远写不进
  `data/ops/watchdog_state.json` → 每小时 3 次与 300s 最小间隔两道闸同时失效，
  半天 287 条 `stack down -> started start.py`，状态文件冻结在 11-16 17:39:03；
- 09:31 全量回归跑到 3% 被杀（`qoder_pytest_out.txt` 最后写入 09:31:02，守护 09:31:03 拉起）。
本文件把「什么算栈进程」和「自愈必须先留痕」两件事钉死。
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "ops"))

from kernel.process_scope import (  # noqa: E402
    is_stack_command,
    parse_process_rows,
    python_process_rows,
    select_stack_pids,
    stack_pids_to_kill,
)
from start import BASE_DIR  # noqa: E402

VENV = "E:\\新建文件夹\\okx_quant_trading\\.venv\\Scripts\\python.exe"
BASE_PY = "C:\\Python312\\python.exe"


def _rows(*specs):
    return [(pid, ppid, cmd) for pid, ppid, cmd in specs]


# ── 判据：只有栈入口算栈 ─────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    f'"{VENV}" main.py',
    f'"{VENV}" E:\\新建文件夹\\okx_quant_trading\\main.py',
    f"{BASE_PY} watchdog.py",                 # 内部 watchdog 以相对脚本名由 base python 启动
    f"{BASE_PY} dashboard_api.py",
    f"{BASE_PY} run_live.py",
])
def test_stack_entrypoints_are_recognised(cmd):
    assert is_stack_command(cmd, BASE_DIR) is True


@pytest.mark.parametrize("cmd", [
    f"{VENV} e:\\新建文件夹\\okx_quant_trading\\scripts\\ops\\external_watchdog.py",
    f"{VENV} -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py",
    f"{VENV} e:\\新建文件夹\\okx_quant_trading\\scripts\\ops\\_probe_guard99_counterfactual.py",
    f"{VENV} start.py",
    f"{VENV} stop.py",
    f"{VENV} -c \"import health_check\"",
    f"{VENV} -c \"from kernel.process_scope import main_py_check\"",
    f"{BASE_PY} D:\\other_project\\main.py",   # 别人项目的 main.py 不是我们的进程
    "",
])
def test_non_stack_processes_are_left_alone(cmd):
    assert is_stack_command(cmd, BASE_DIR) is False


def test_selection_follows_the_process_tree_not_the_path():
    """入口进程的子进程一并算栈（base python 的命令行里没有脚本名）；非栈根的子进程不算。"""
    rows = _rows(
        (10, 4, f"{BASE_PY} main.py"),          # 栈根
        (11, 10, f"{BASE_PY} -c \"spawned\""),  # 栈根的child
        (12, 11, f"{BASE_PY} -c \"grandchild\""),
        (20, 4, f"{VENV} external_watchdog.py"),  # 守护：不是栈
        (21, 20, f"{VENV} start.py"),             # 守护的子进程：同样不是栈
        (30, 4, f"{VENV} -m pytest tests/"),      # 回归：不是栈
        (31, 30, f"{VENV} -c \"x\""),             # 回归的子进程
    )
    assert select_stack_pids(rows, project_dir=BASE_DIR) == [10, 11, 12]
    assert select_stack_pids(rows, exclude_pid=10, project_dir=BASE_DIR) == [11, 12]


def test_pid_loop_in_parentage_cannot_hang():
    rows = _rows((1, 2, f"{BASE_PY} main.py"), (2, 1, f"{BASE_PY} -c x"))
    assert select_stack_pids(rows, project_dir=BASE_DIR) == [1, 2]


def test_parse_process_rows_drops_unusable_lines():
    text = f"7\t3\t{VENV} main.py\n8\t4\nbogus line\n\t\t\n9\t0\t"
    assert parse_process_rows(text) == [(7, 3, f"{VENV} main.py"), (8, 4, ""), (9, 0, "")]
    assert parse_process_rows("") == []


def test_live_snapshot_on_this_machine_excludes_the_test_session():
    """对着真实进程表跑一遍：本场 pytest 与外部守护都不该进清理名单。"""
    rows = python_process_rows()
    if not rows:
        pytest.skip("non-Windows / PowerShell unavailable")
    me = {pid for pid, _p, cmd in rows if "pytest" in cmd.lower()}
    victims = set(stack_pids_to_kill(my_pid=10 ** 9, project_dir=BASE_DIR))
    assert me & victims == set(), f"清理名单里出现了测试进程: {me & victims}"
    for pid, _ppid, cmd in rows:
        if "external_watchdog" in cmd:
            assert pid not in victims, "自愈守护不许被启动清理杀掉"


def test_legacy_broad_matcher_would_have_killed_the_watcher_and_the_tests():
    """改前必红证据：复刻旧判据「命令行含 okx_quant_trading」，守护与回归都在射程内。"""
    rows = _rows(
        (10, 4, f"{VENV} main.py"),              # 栈根（start.py 用 venv 解释器拉起，命令行含项目路径）
        (20, 4, f"{VENV} e:\\新建文件夹\\okx_quant_trading\\scripts\\ops\\external_watchdog.py"),
        (30, 4, f"{VENV} -m pytest tests/ -q"),
    )
    legacy_targets = [pid for pid, _p, cmd in rows
                      if "okx_quant_trading" in cmd and pid != 10 ** 9]
    assert sorted(legacy_targets) == [10, 20, 30], "旧判据把守护和测试一起列为残留进程"
    assert select_stack_pids(rows, project_dir=BASE_DIR) == [10], "新判据只动栈自身"


# ── 自愈留痕顺序：先写历史，再等就绪 ─────────────────────────────────────────

def test_start_history_is_persisted_before_waiting_for_readiness(monkeypatch, tmp_path):
    """READY_SECONDS(150) > 任务周期(120s)，实例可能等不完：历史必须在拉起后立刻落盘。"""
    import json

    import external_watchdog as wd

    events = []
    seen = {}
    state_file = tmp_path / "watchdog_state.json"
    monkeypatch.setattr(wd, "STATE_FILE", state_file)
    monkeypatch.setattr(wd, "STATE_DIR", tmp_path)
    monkeypatch.setattr(wd, "_log", lambda *a, **k: None)
    monkeypatch.setattr(wd, "push_alert", lambda *a, **k: None)
    monkeypatch.setattr(wd, "probe", lambda: {"healthy": False, "pid": 0, "pid_alive": False,
                                              "port_8080": False, "heartbeat_age": None})
    # 上一轮已记为 suspect，本轮才是 decide 出的 "start"（首异常只计数，不拉起）
    monkeypatch.setattr(wd, "_load_state", lambda: {"anomaly_streak": 1, "start_history": []})

    class _Proc:
        pid = 4321

    real_save = wd._save_state

    def _save(state):
        events.append("saved")
        real_save(state)

    def _fake_start():
        events.append("start")
        return _Proc()

    def _fake_wait(seconds=None):
        # 等待期间实例会被 start.py 的清理杀掉：此刻历史必须已经在盘上，否则限频闸永远读不到
        events.append("wait")
        seen["saved_before_wait"] = "saved" in events and state_file.exists()
        return False

    monkeypatch.setattr(wd, "_start_stack", _fake_start)
    monkeypatch.setattr(wd, "_wait_ready", _fake_wait)
    monkeypatch.setattr(wd, "_save_state", _save)

    assert wd.run() == 1
    assert events == ["start", "saved", "wait", "saved"], events
    assert seen["saved_before_wait"] is True
    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(persisted["start_history"]) == 1, "拉起次数必须留在盘上供下一轮限频"


def test_rate_limit_decisions_still_hold(monkeypatch):
    """限频判据本身：3 次/小时与 300s 最小间隔，靠的就是上面那份落盘历史。"""
    import external_watchdog as wd

    assert wd.self_test() == 0
