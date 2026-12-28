"""r295 P2-4 启动编排防呆：默认启动遇活栈只读提示退出，不再提供可误触的停止/重启菜单。"""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _load_root_launcher():
    spec = importlib.util.spec_from_file_location("okx_root_launcher_r295_test", REPO / "start.py")
    module = importlib.util.module_from_spec(spec)
    cwd_before = os.getcwd()
    try:
        spec.loader.exec_module(module)
    finally:
        os.chdir(cwd_before)
    return module


class _Stream:
    def __init__(self, tty):
        self._tty = tty

    def isatty(self):
        return self._tty


def test_running_stack_lines_safe_guidance_without_destructive_menu():
    from utils._r295_start_guard import running_stack_lines
    text = "\n".join(running_stack_lines([1111, 2222], True))
    assert "系统已在运行中" in text and "2222" in text
    assert "--restart" in text and "--stop" in text and "--status" in text
    assert "[2] 重启系统" not in text and "[3] 停止系统" not in text
    assert "请选择 [1/2/3/0]" not in text


def test_tty_live_stack_ignores_destructive_choice_and_never_stops(monkeypatch, capsys):
    mod = _load_root_launcher()
    monkeypatch.setattr(mod, "get_project_processes", lambda: [1111, 2222])
    monkeypatch.setattr(mod, "is_main_py_alive", lambda: 2222)
    monkeypatch.setattr(mod, "check_port", lambda port=8080: True)
    monkeypatch.setattr(mod, "hard_stop", lambda: (_ for _ in ()).throw(
        AssertionError("默认启动不得停止/重启运行中栈")))
    monkeypatch.setattr("builtins.input", lambda *a, **k: "2")
    monkeypatch.setattr(sys, "stdin", _Stream(True))
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "系统已在运行中" in out and "2222" in out
    assert "--restart" in out and "--stop" in out


def test_non_tty_live_stack_still_exits_zero_without_input(monkeypatch):
    mod = _load_root_launcher()
    monkeypatch.setattr(mod, "get_project_processes", lambda: [1111, 2222])
    monkeypatch.setattr(mod, "is_main_py_alive", lambda: 2222)
    monkeypatch.setattr(mod, "check_port", lambda port=8080: True)
    monkeypatch.setattr(mod, "hard_stop", lambda: (_ for _ in ()).throw(AssertionError("不得停止")))
    monkeypatch.setattr("builtins.input", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不得 input")))
    monkeypatch.setattr(sys, "stdin", _Stream(False))
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 0


def test_old_destructive_menu_removed_from_start_py():
    src = (REPO / "start.py").read_text(encoding="utf-8")
    assert "请选择 [1/2/3/0]" not in src
    assert 'choice == "2"' not in src and 'choice == "3"' not in src
    assert "print_running_stack(" in src
