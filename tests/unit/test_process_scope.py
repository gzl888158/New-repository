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

import importlib.util
import os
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


def _load_repo_launcher():
    """按**绝对路径**加载仓库根那个 `start.py`（#442）。

    `from start import BASE_DIR` 命中谁取决于收集顺序：本文件把 `scripts/ops` 放进 sys.path，
    而别的测试文件（如 `tests/unit/test_r49_ledger_row_gate_217.py`）把 `scripts` 也放了进去，
    `scripts/start.py` 于是把根 launcher 遮掉——下面每条 `project_dir=BASE_DIR` 就都在验
    **错的工程根**（假绿，#132 同族）。根 launcher 还在 import 期 `os.chdir(BASE_DIR)`，
    会把整个 pytest 进程的 cwd 搬走：2026-11-27 那次「取证门禁把 99 条真实引用报成
    missing」的假红就是它（#442）。这里显式还原 cwd，让导入不再外溢。
    """
    spec = importlib.util.spec_from_file_location("okx_root_launcher", REPO / "start.py")
    module = importlib.util.module_from_spec(spec)
    cwd_before = os.getcwd()
    try:
        spec.loader.exec_module(module)
    finally:
        os.chdir(cwd_before)
    return module


BASE_DIR = _load_repo_launcher().BASE_DIR  # noqa: E402

VENV = "E:\\新建文件夹\\okx_quant_trading\\.venv\\Scripts\\python.exe"
BASE_PY = "C:\\Python312\\python.exe"


def _rows(*specs):
    return [(pid, ppid, cmd) for pid, ppid, cmd in specs]


# ── #442：本文件的根必须是仓库根，且导入不得外溢 ────────────────────────────

def test_launcher_module_is_the_repo_root_start_py():
    """`scripts/start.py` 一旦被 sys.path 抢先命中，这里就红，而不是让断言悄悄换根。"""
    assert Path(BASE_DIR).resolve() == REPO, (
        f"BASE_DIR 指向 {BASE_DIR}，不是仓库根 {REPO} ⇒ `start` 被同名模块遮蔽，"
        f"本文件所有 project_dir 断言都在验错的根")


def test_importing_the_launcher_leaves_the_process_cwd_alone():
    """launcher 的 import 期 chdir 必须被还原：它是 #442 那条假红的真因。

    不写成「断言当前 cwd」——那只在本文件排在别人后面时才偶然成立；这里**重新加载一次**，
    让 chdir 外溢无论收集顺序如何都当场红。
    """
    before = os.getcwd()
    _load_repo_launcher()
    assert os.getcwd() == before, (
        f"import 根 start.py 把 cwd 从 {before} 搬到了 {os.getcwd()}："
        f"同进程里任何按 CWD 解析相对路径的门禁从此答非所问")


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


# ── #203 枚举输出的解码：空清单不等于没有栈进程 ────────────────────────────────
#
# 旧写法 `subprocess.run(..., text=True)` 把解码交给读线程：本项目路径含中文（GBK 字节），
# 而 pytest/栈进程可能跑在 UTF-8 模式下，两边码页不一致 ⇒ 读线程只打一条 traceback，
# `proc.stdout` 变成 `None` ⇒ `python_process_rows()` 静默返回 `[]`。消费方全把 `[]`
# 读成「栈里没有残留进程」：`start.py` 的 [1/5] 清理直接放行、`stop.py` 报「已停干净」、
# 轮转脚本据此判定「没有栈在写台账」。这条判据正是重启链的第一道守卫。
#
# HEAD 21f00ae 实测本文件 5 条红（与 #205 合跑 13 failed / 29 passed）：
# `test_utf8_mode_with_gbk_console_still_yields_stack_pids`、
# `test_bytes_no_candidate_codec_accepts_never_voids_the_enumeration`、
# `test_enumeration_error_is_logged_and_not_reported_as_no_processes`、
# `test_empty_console_output_is_flagged_too`、`test_powershell_unavailable_is_logged`。
# 反向控制 `test_strict_utf8_decode_of_the_same_console_bytes_is_lost`、
# `test_utf8_console_output_is_still_parsed`、`test_non_windows_does_not_spawn_powershell`
# 在 HEAD 上本就绿：前者钉住失败模式真实存在，后两条保证修法没改坏码页一致与 POSIX 路径。

import os  # noqa: E402
import locale  # noqa: E402
from contextlib import contextmanager  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import Mock  # noqa: E402

from kernel import process_scope  # noqa: E402

# PowerShell 用控制台码页（zh-CN 常为 GBK）输出，中文路径在其中是合法字节
_GBK_CONSOLE = (
    f"52908\t4\t{VENV} main.py\r\n"
    f"54496\t52908\t{VENV} watchdog.py\r\n"
    f"18464\t4\t{VENV} -m pytest tests/ -q\r\n"
).encode("gbk")


def _fake_run(raw, returncode=0, stderr=b""):
    """复刻 `subprocess.run` 的解码时机：`text=True` 时按首选码页严格解码，失败即整段丢。"""
    def run(cmd, **kwargs):
        def _decode(blob):
            if not kwargs.get("text") or blob is None:
                return blob
            try:
                return blob.decode(kwargs.get("encoding") or locale.getpreferredencoding(False))
            except UnicodeDecodeError:
                return None  # 读线程抛异常 ⇒ stdout 被置 None，主线程什么也看不到
        return SimpleNamespace(returncode=returncode, stdout=_decode(raw), stderr=_decode(stderr))
    return run


def _force_windows(monkeypatch):
    if os.name != "nt":
        monkeypatch.setattr(process_scope.os, "name", "nt")


@contextmanager
def _logs():
    """收 loguru 消息：HEAD 版根本不写日志 ⇒ 红必须是「没有这条 ERROR」，不是「属性不存在」（#191 教训）。"""
    from loguru import logger

    out = []

    def _sink(message):
        rec = message.record
        out.append(f"{rec['level'].name} {rec['message']}")

    sink_id = logger.add(_sink, level="DEBUG")
    try:
        yield out
    finally:
        logger.remove(sink_id)


def test_utf8_mode_with_gbk_console_still_yields_stack_pids(monkeypatch):
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "UTF-8")
    monkeypatch.setattr(process_scope.subprocess, "run", _fake_run(_GBK_CONSOLE))
    _force_windows(monkeypatch)

    assert stack_pids_to_kill(my_pid=10 ** 9, project_dir=BASE_DIR) == [52908, 54496]


def test_strict_utf8_decode_of_the_same_console_bytes_is_lost():
    """反向证据：上面那条假 run 不是编造的失败模式——GBK 中文路径按 UTF-8 严格解码必炸。"""
    with pytest.raises(UnicodeDecodeError):
        _GBK_CONSOLE.decode("utf-8")


def test_utf8_console_output_is_still_parsed(monkeypatch):
    """控制组：码页本来就一致时（英文路径）新旧写法都要给出同一份名单。"""
    rows = "77\t4\tC:\\py\\python.exe C:\\proj\\okx_quant_trading\\main.py".encode("utf-8")
    monkeypatch.setattr(process_scope.subprocess, "run", _fake_run(rows))
    _force_windows(monkeypatch)

    assert stack_pids_to_kill(my_pid=10 ** 9, project_dir=BASE_DIR) == [77]


def test_bytes_no_candidate_codec_accepts_never_voids_the_enumeration(monkeypatch):
    """兜底 latin-1：PID 与项目标记都是 ASCII，最坏只把中文解成乱码，不许把整行解丢。"""
    raw = b"99\t4\tC:\\py\\python.exe E:\\\xf0(\x8c(okx_quant_trading\\main.py"
    monkeypatch.setattr(process_scope.subprocess, "run", _fake_run(raw))
    _force_windows(monkeypatch)

    assert stack_pids_to_kill(my_pid=10 ** 9, project_dir=BASE_DIR) == [99]


def test_enumeration_error_is_logged_and_not_reported_as_no_processes(monkeypatch):
    monkeypatch.setattr(process_scope.subprocess, "run", _fake_run(b"", returncode=1, stderr=b"no wmi"))
    _force_windows(monkeypatch)

    with _logs() as msgs:
        assert python_process_rows() == []

    text = " | ".join(msgs)
    assert "ERROR" in text and "#203" in text and "returncode=1" in text


def test_empty_console_output_is_flagged_too(monkeypatch):
    """returncode=0 + 空 stdout 同样不可信：枚举失败必须出声。"""
    monkeypatch.setattr(process_scope.subprocess, "run", _fake_run(b""))
    _force_windows(monkeypatch)

    with _logs() as msgs:
        assert python_process_rows() == []

    assert any("ERROR" in m and "stdout_bytes=0" in m for m in msgs), msgs


def test_powershell_unavailable_is_logged(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("[WinError 2] powershell not found")
    monkeypatch.setattr(process_scope.subprocess, "run", boom)
    _force_windows(monkeypatch)

    with _logs() as msgs:
        assert python_process_rows() == []

    assert any("ERROR" in m and "OSError" in m for m in msgs), msgs


def test_non_windows_does_not_spawn_powershell(monkeypatch):
    run = Mock()
    monkeypatch.setattr(process_scope.os, "name", "posix")
    monkeypatch.setattr(process_scope.subprocess, "run", run)

    assert python_process_rows() == []
    run.assert_not_called()
