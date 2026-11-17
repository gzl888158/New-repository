"""`stop.py` 的进程判据必须与 `kernel/process_scope.py` 同源。

2026-11-17 实盘取证：改前 `stop.py` 按「命令行含 okx_quant_trading」挑进程，同一张进程表
里它把 venv 解释器跑起来的探针与 `-c` 子进程全部列为待杀（含父进程命中后被传递闭包拖进来的
孩子），而这些都不是交易栈。栈在跑时手工执行 stop.py 就会连回归/探针/看门狗一起杀。
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

VENV = os.path.join(ROOT, ".venv", "Scripts", "python.exe")


@pytest.fixture
def stop_module(monkeypatch):
    cwd = os.getcwd()
    import stop
    monkeypatch.setattr(stop, "BASE_DIR", ROOT)
    yield stop
    os.chdir(cwd)


def test_get_project_pids_only_lists_stack_entries_and_their_descendants(stop_module, monkeypatch):
    rows = [
        (10, 4, f"{VENV} main.py"),                                  # 栈根
        (11, 10, f"{VENV} -c \"spawned\""),                          # 栈根的子进程，也算栈
        (20, 4, f"{VENV} {ROOT}\\scripts\\ops\\external_watchdog.py"),
        (30, 4, f"{VENV} -m pytest tests/ -q"),
        (31, 30, f"{VENV} -c \"import time;time.sleep(45)\""),       # 非栈根的孩子，不碰
    ]
    import kernel.process_scope as ps
    monkeypatch.setattr(ps, "python_process_rows", lambda: rows)
    assert stop_module.get_project_pids() == [10, 11]


def test_get_project_pids_delegates_to_the_shared_scope(stop_module, monkeypatch):
    """判据只有一份：stop.py 不得再自带 PowerShell 路径匹配。"""
    seen = {}

    def fake_stack_pids_to_kill(my_pid=None, project_dir=""):
        seen["my_pid"] = my_pid
        seen["project_dir"] = project_dir
        return [7]

    import kernel.process_scope as ps
    monkeypatch.setattr(ps, "stack_pids_to_kill", fake_stack_pids_to_kill)
    assert stop_module.get_project_pids() == [7]
    assert seen["my_pid"] == os.getpid()
    assert seen["project_dir"] == ROOT
