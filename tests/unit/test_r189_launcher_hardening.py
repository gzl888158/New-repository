"""r189 F：启动器加固（非 TTY／显式参数／调用方留痕／停止时 launcher 壳清理）。

背景（r184/r186 装载验收现场）：
- `start.py` 仍以 `input()` 交互（运行中菜单、7 处 `按 Enter 退出...`），非 TTY 时落 EOF→`choice="0"`；
- 栈存活时无显式 `--restart/--stop/--status` 语义、无调用方/父进程留痕；
- `stop.py` 不清 `start.py` venv stub＋base 壳对，r184 清 14 个、r186 又清 4 个（9884/24028/30628/32904）；
- 15:41:47 外部 `start.py` 在回归期间脏树重启运行中栈（dirty=18，config_dirty=config.yaml）且无提示。

本文件验收：
1. utils/launcher_cli.py 纯逻辑：参数矩阵、非 TTY safe_input、--status/--restart/--stop/--open、调用方留痕写入/保留、
   dirty 摘要（只读 working_tree_state，不阻断）、launcher 壳选择/清理（venv stub＋base 对）；
2. start.py 门禁：非 TTY 栈存活无参数 → 打印状态 exit(0) 不调 input/hard_stop；无裸 `input(`；`main(force_restart=...)`；
3. watchdog.py `_write_status` 保留 launcher 字段；stop.py 调用 cleanup_launcher_shells；
4. 非 TTY 且栈未运行（external_watchdog DEVNULL 自愈路径）仍走正常启动（不因新守卫停摆）。
"""
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]


def _load_root_launcher():
    spec = importlib.util.spec_from_file_location("okx_root_launcher_r189_test", REPO / "start.py")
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


# ════════════════════════════════════════════════════════════════════════
# 1. 参数解析 / safe_input
# ════════════════════════════════════════════════════════════════════════

class TestArgsAndSafeInput:
    @pytest.mark.parametrize("argv,action", [
        ([], "default"),
        (["--status"], "status"),
        (["--restart"], "restart"),
        (["--stop"], "stop"),
        (["--open"], "open"),
    ])
    def test_parse_single_action(self, argv, action):
        from utils.launcher_cli import parse_launcher_args
        parsed = parse_launcher_args(argv)
        assert parsed["action"] == action and not parsed["error"]

    def test_unknown_flag_is_error(self):
        from utils.launcher_cli import parse_launcher_args
        parsed = parse_launcher_args(["--no-such-flag"])
        assert parsed["action"] is None and "unknown" in parsed["error"].lower()

    def test_multiple_actions_rejected(self):
        from utils.launcher_cli import parse_launcher_args
        parsed = parse_launcher_args(["--status", "--restart"])
        assert parsed["action"] is None and parsed["error"]

    def test_safe_input_non_tty_never_calls_input(self, monkeypatch):
        from utils.launcher_cli import safe_input
        def _boom(*a, **k):
            raise AssertionError("non-TTY 不得调用 input()")
        monkeypatch.setattr("builtins.input", _boom)
        assert safe_input("prompt: ", default="0", stream=_Stream(False)) == "0"

    def test_safe_input_tty_reads_value(self, monkeypatch):
        from utils.launcher_cli import safe_input
        monkeypatch.setattr("builtins.input", lambda prompt="": "2")
        assert safe_input("prompt: ", default="0", stream=_Stream(True)) == "2"

    def test_safe_input_tty_eof_and_oserror_return_default(self, monkeypatch):
        from utils.launcher_cli import safe_input
        for exc in (EOFError(), OSError("closed")):
            def _raise(prompt="", _exc=exc):
                raise _exc
            monkeypatch.setattr("builtins.input", _raise)
            assert safe_input("prompt: ", default="0", stream=_Stream(True)) == "0"


# ════════════════════════════════════════════════════════════════════════
# 2. run_cli 动作矩阵
# ════════════════════════════════════════════════════════════════════════

def _fake_ns(**over):
    calls = {"main": [], "hard_stop": 0}
    ns = {
        "BASE_DIR": str(REPO),
        "get_project_processes": lambda: [1111, 2222],
        "is_main_py_alive": lambda: 2222,
        "check_port": lambda port=8080: True,
        "live_stack_pids": lambda pids, engine, dash: list(pids),
        "hard_stop": lambda: calls.__setitem__("hard_stop", calls["hard_stop"] + 1),
        "main": lambda *a, **k: calls["main"].append((a, k)) or 0,
        "log": lambda msg="": print(msg),
    }
    ns.update(over)
    return ns, calls


class TestRunCli:
    def test_status_reports_without_touching_stack(self, capsys):
        from utils.launcher_cli import run_cli
        ns, calls = _fake_ns()
        rc = run_cli(["--status"], ns)
        out = capsys.readouterr().out
        assert rc == 0
        assert calls["main"] == [] and calls["hard_stop"] == 0
        assert "2222" in out and "运行中" in out

    def test_status_down_reports_not_running(self, capsys):
        from utils.launcher_cli import run_cli
        ns, calls = _fake_ns(get_project_processes=lambda: [], is_main_py_alive=lambda: None,
                             check_port=lambda port=8080: False,
                             live_stack_pids=lambda pids, engine, dash: [])
        rc = run_cli(["--status"], ns)
        out = capsys.readouterr().out
        assert rc == 0 and calls["main"] == []
        assert "未运行" in out

    def test_restart_calls_main_force_restart(self):
        from utils.launcher_cli import run_cli
        ns, calls = _fake_ns()
        rc = run_cli(["--restart"], ns)
        assert rc == 0
        assert calls["hard_stop"] == 0
        assert len(calls["main"]) == 1 and calls["main"][0][1].get("force_restart") is True

    def test_default_calls_main_plain(self):
        from utils.launcher_cli import run_cli
        ns, calls = _fake_ns()
        rc = run_cli([], ns)
        assert rc == 0
        assert len(calls["main"]) == 1 and calls["main"][0][1] == {}

    def test_open_calls_browser(self, monkeypatch):
        from utils import launcher_cli
        opened = []
        monkeypatch.setattr(launcher_cli.webbrowser, "open", lambda url: opened.append(url) or True)
        ns, calls = _fake_ns()
        rc = launcher_cli.run_cli(["--open"], ns)
        assert rc == 0 and opened == ["http://localhost:8080"] and calls["main"] == []

    def test_stop_delegates_to_stop_py(self, monkeypatch):
        from utils import launcher_cli
        seen = {}
        def _run(cmd, cwd=None, **kw):
            seen["cmd"] = cmd; seen["cwd"] = cwd
            return SimpleNamespace(returncode=0)
        monkeypatch.setattr(launcher_cli.subprocess, "run", _run)
        ns, calls = _fake_ns()
        rc = launcher_cli.run_cli(["--stop"], ns)
        assert rc == 0
        assert seen["cmd"][-1].replace("\\", "/").endswith("stop.py")
        assert seen["cwd"] == str(REPO)
        assert calls["main"] == [] and calls["hard_stop"] == 0

    def test_unknown_arg_exit_2(self, capsys):
        from utils.launcher_cli import run_cli
        ns, calls = _fake_ns()
        rc = run_cli(["--bogus"], ns)
        assert rc == 2 and calls["main"] == []
        assert "--status" in capsys.readouterr().out


# ════════════════════════════════════════════════════════════════════════
# 3. 调用方留痕 / startup_status 保留 / dirty 摘要
# ════════════════════════════════════════════════════════════════════════

class TestLauncherTrace:
    def test_collect_trace_has_required_fields(self):
        from utils.launcher_cli import collect_launcher_trace
        tr = collect_launcher_trace(argv=["start.py", "--restart"], pid=4321, ppid=1234,
                                    python="C:/py/python.exe", now="2026-12-17T18:00:00",
                                    dirty_tree={"clean": True, "dirty_count": 0})
        assert tr["launcher_pid"] == 4321 and tr["parent_pid"] == 1234
        assert tr["argv"] == ["start.py", "--restart"]
        assert tr["started_at"].startswith("2026-12-17T18:00:00")
        assert tr["python"] == "C:/py/python.exe"
        assert tr["dirty_tree"]["clean"] is True

    def test_write_startup_status_persists_trace_across_phase_writes(self, tmp_path):
        from utils.launcher_cli import write_startup_status, collect_launcher_trace
        p = tmp_path / "startup_status.json"
        tr = collect_launcher_trace(argv=["start.py"], pid=11, ppid=22, python="py",
                                    now="2026-12-17T18:00:00")
        write_startup_status(str(p), {"phase": "watchdog_start"}, tr)
        write_startup_status(str(p), {"phase": "running", "main_ready": True}, indent=2)
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["phase"] == "running" and data["main_ready"] is True
        assert data["launcher_pid"] == 11 and data["parent_pid"] == 22
        assert data["argv"] == ["start.py"] and data["python"] == "py"
        assert data["started_at"].startswith("2026-12-17T18:00:00")

    def test_write_startup_status_handles_corrupt_existing(self, tmp_path):
        from utils.launcher_cli import write_startup_status
        p = tmp_path / "startup_status.json"
        p.write_text("{bad json", encoding="utf-8")
        write_startup_status(str(p), {"phase": "watchdog_start"})
        assert json.loads(p.read_text(encoding="utf-8"))["phase"] == "watchdog_start"

    def test_merge_launcher_fields_for_watchdog(self, tmp_path):
        from utils.launcher_cli import write_startup_status, collect_launcher_trace, merge_launcher_fields
        p = tmp_path / "startup_status.json"
        write_startup_status(str(p), {"phase": "watchdog_start"},
                             collect_launcher_trace(argv=["start.py"], pid=77, ppid=88, python="py"))
        merged = merge_launcher_fields(str(p), {"phase": "running", "pid": 999})
        assert merged["phase"] == "running" and merged["pid"] == 999
        assert merged["launcher_pid"] == 77 and merged["argv"] == ["start.py"]
        # 缺失文件不报错、不加字段
        merged2 = merge_launcher_fields(str(tmp_path / "missing.json"), {"phase": "running"})
        assert "launcher_pid" not in merged2

    def test_log_dirty_tree_warns_and_never_blocks(self, monkeypatch):
        from utils import launcher_cli
        msgs = []
        monkeypatch.setattr(launcher_cli, "working_tree_state", lambda root=None: {
            "clean": False, "modified": ["config.yaml"], "untracked": ["x.py"],
            "dirty_py": ["x.py sha256:abc"], "config_dirty": ["config.yaml"], "digest": "sha256:d", "git_error": None,
        })
        summary = launcher_cli.log_dirty_tree(msgs.append, base_dir=str(REPO))
        assert summary["clean"] is False and summary["dirty_count"] == 2
        assert summary["config_dirty"] == ["config.yaml"]
        assert any("脏" in m or "dirty" in m.lower() for m in msgs)

    def test_log_dirty_tree_git_error_is_reported_not_clean(self, monkeypatch):
        from utils import launcher_cli
        msgs = []
        monkeypatch.setattr(launcher_cli, "working_tree_state", lambda root=None: {
            "clean": None, "modified": [], "untracked": [], "dirty_py": [], "config_dirty": [],
            "digest": None, "git_error": "FileNotFoundError",
        })
        summary = launcher_cli.log_dirty_tree(msgs.append, base_dir=str(REPO))
        assert summary["clean"] is None and summary["git_error"]
        assert any("git" in m.lower() for m in msgs)

    def test_log_dirty_tree_clean_ok(self, monkeypatch):
        from utils import launcher_cli
        msgs = []
        monkeypatch.setattr(launcher_cli, "working_tree_state", lambda root=None: {
            "clean": True, "modified": [], "untracked": [], "dirty_py": [], "config_dirty": [],
            "digest": "clean", "git_error": None,
        })
        summary = launcher_cli.log_dirty_tree(msgs.append, base_dir=str(REPO))
        assert summary["clean"] is True and summary["dirty_count"] == 0


# ════════════════════════════════════════════════════════════════════════
# 4. stop.py 的 launcher 壳清理
# ════════════════════════════════════════════════════════════════════════

VENV = r"E:\新建文件夹\okx_quant_trading\.venv\Scripts\python.exe"
BASE_PY = r"C:\Program Files\Python312\python.exe"


class TestLauncherShellCleanup:
    def test_select_pairs_venv_stub_and_base_child(self):
        from utils.launcher_cli import select_launcher_shell_pids
        rows = [
            (34388, 3088, f'"{VENV}" start.py'),
            (12148, 34388, f"{BASE_PY} start.py"),
            (14224, 27084, f"{BASE_PY} E:\\新建文件夹\\okx_quant_trading\\main.py"),
            (500, 499, f'D:\\other\\.venv\\Scripts\\python.exe start.py'),
            (501, 500, f"{BASE_PY} start.py"),
            (600, 1, f"{BASE_PY} scripts/start.py"),
        ]
        pids = select_launcher_shell_pids(rows, project_dir=str(REPO))
        assert pids == [12148, 34388]

    def test_select_does_not_swallow_watchdog_main_dashboard_descendants(self):
        """回归 2026-12-17 18:32 现场：start.py 的子进程 watchdog/main/dashboard 不得被当成 launcher 壳。"""
        from utils.launcher_cli import select_launcher_shell_pids
        rows = [
            (34388, 3088, f'"{VENV}" start.py'),
            (12148, 34388, f"{BASE_PY} start.py"),
            (26276, 34388, f'"{VENV}" watchdog.py'),
            (14932, 26276, f"{BASE_PY} watchdog.py"),
            (27084, 14932, f'"{VENV}" main.py'),
            (14224, 27084, f"{BASE_PY} E:\\新建文件夹\\okx_quant_trading\\main.py"),
            (34420, 34388, f'"{VENV}" dashboard_api.py'),
            (2936, 34420, f"{BASE_PY} dashboard_api.py"),
        ]
        assert select_launcher_shell_pids(rows, project_dir=str(REPO)) == [12148, 34388]

    def test_select_excludes_self_and_non_start_scripts(self):
        from utils.launcher_cli import select_launcher_shell_pids
        rows = [
            (34388, 3088, f'"{VENV}" start.py'),
            (34388, 3088, f'"{VENV}" stop.py'),
            (12148, 34388, f"{BASE_PY} start.py"),
        ]
        assert select_launcher_shell_pids(rows, project_dir=str(REPO), exclude_pid=12148) == [34388]

    def test_select_uses_recorded_launcher_pid_when_parent_gone(self):
        from utils.launcher_cli import select_launcher_shell_pids
        rows = [
            (777, 1, f"{BASE_PY} start.py"),          # 父 venv stub 已消失，靠 startup_status 留痕认出
            (888, 1, f"{BASE_PY} start.py"),          # 非本项目遗留（无证据）不碰
        ]
        pids = select_launcher_shell_pids(rows, project_dir=str(REPO), launcher_pid=777)
        assert pids == [777]

    def test_cleanup_kills_selected_and_returns_list(self, tmp_path):
        from utils.launcher_cli import cleanup_launcher_shells
        status = tmp_path / "startup_status.json"
        status.write_text(json.dumps({"launcher_pid": 34388}), encoding="utf-8")
        rows = [
            (34388, 3088, f'"{VENV}" start.py'),
            (12148, 34388, f"{BASE_PY} start.py"),
        ]
        killed = []
        out = cleanup_launcher_shells(str(REPO), rows=rows, status_path=str(status),
                                      kill_fn=killed.extend, log_fn=lambda m="": None)
        assert out == [12148, 34388] and killed == [12148, 34388]

    def test_cleanup_no_rows_returns_empty(self, tmp_path):
        from utils.launcher_cli import cleanup_launcher_shells
        out = cleanup_launcher_shells(str(REPO), rows=[], status_path=str(tmp_path / "none.json"),
                                      kill_fn=lambda pids: (_ for _ in ()).throw(AssertionError("no kill")),
                                      log_fn=lambda m="": None)
        assert out == []


# ════════════════════════════════════════════════════════════════════════
# 5. start.py 端到端（非 TTY）与源码门禁
# ════════════════════════════════════════════════════════════════════════

class TestStartPyHardening:
    def test_non_tty_live_stack_prints_status_and_exits_zero(self, monkeypatch, capsys):
        mod = _load_root_launcher()
        monkeypatch.setattr(mod, "get_project_processes", lambda: [1111, 2222])
        monkeypatch.setattr(mod, "is_main_py_alive", lambda: 2222)
        monkeypatch.setattr(mod, "check_port", lambda port=8080: True)
        monkeypatch.setattr(mod, "hard_stop", lambda: (_ for _ in ()).throw(AssertionError("不得重启/停止")))
        monkeypatch.setattr("builtins.input", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不得 input")))
        monkeypatch.setattr(sys, "stdin", _Stream(False))
        with pytest.raises(SystemExit) as exc:
            mod.main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "系统已在运行中" in out and "2222" in out

    def test_non_tty_stack_down_does_not_exit_at_menu(self, monkeypatch):
        """external_watchdog 以 stdin=DEVNULL 拉起 start.py 自愈：栈未运行必须走正常启动，不得停在交互。"""
        mod = _load_root_launcher()
        monkeypatch.setattr(mod, "get_project_processes", lambda: [])
        monkeypatch.setattr(mod, "is_main_py_alive", lambda: None)
        monkeypatch.setattr(mod, "check_port", lambda port=8080: False)
        monkeypatch.setattr("builtins.input", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不得 input")))
        monkeypatch.setattr(sys, "stdin", _Stream(False))
        reached = []
        monkeypatch.setattr(mod, "log", lambda msg="": reached.append(msg))
        # 在第一处 log 调用时中断：证明已越过菜单分支进入正常启动流程
        def _stop(msg=""):
            reached.append(msg)
            raise RuntimeError("reached_startup_flow")
        monkeypatch.setattr(mod, "log", _stop)
        with pytest.raises(RuntimeError, match="reached_startup_flow"):
            mod.main()
        assert any("环境预检" in m for m in reached)

    def test_no_raw_input_calls_in_start_py(self):
        import ast
        src = (REPO / "start.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        hits = [n.lineno for n in ast.walk(tree)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "input"]
        assert hits == [], f"start.py 仍有裸 input() 调用（行号）: {hits}"

    def test_hooks_present_in_start_watchdog_stop(self):
        start_src = (REPO / "start.py").read_text(encoding="utf-8")
        assert "def main(force_restart" in start_src
        assert "safe_input(" in start_src
        assert "write_startup_status(" in start_src and "collect_launcher_trace(" in start_src
        assert "log_dirty_tree(" in start_src
        wd_src = (REPO / "watchdog.py").read_text(encoding="utf-8")
        assert "merge_launcher_fields(" in wd_src
        stop_src = (REPO / "stop.py").read_text(encoding="utf-8")
        assert "cleanup_launcher_shells(" in stop_src

    def test_restart_semantics_force_restart_only_entry(self):
        src = (REPO / "start.py").read_text(encoding="utf-8")
        assert "if running_pids and force_restart:" in src
        assert "elif running_pids:" in src
        assert "hard_stop()" in src and "def main(force_restart" in src
