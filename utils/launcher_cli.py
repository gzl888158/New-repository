# -*- coding: utf-8 -*-
"""r189 F：启动器加固（非 TTY 守卫／显式参数／调用方留痕／launcher 壳清理／脏树告警）。

- 纯逻辑 + 标准库 + utils.working_tree + kernel.process_scope；不导入 start.py（由 start.py 反向调用）。
- `--status` 只读；`--restart` 是唯一允许终止并重启运行中栈的参数入口；`--stop` 委托 stop.py；`--open` 打开看板。
- 非 TTY（如 external_watchdog 以 stdin=DEVNULL 拉起）永不等输入：栈存活时打印状态 exit(0)（保持自愈「空转不重启」）；
  栈未运行且无参数时仍走正常启动（保留自愈路径）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import webbrowser
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional

from utils.working_tree import working_tree_state

LAUNCHER_FIELDS = ("launcher_pid", "parent_pid", "argv", "started_at", "python", "dirty_tree")
_ACTIONS = {"--status": "status", "--restart": "restart", "--stop": "stop", "--open": "open"}
USAGE = "用法: python start.py [--status|--restart|--stop|--open]（无参数：TTY 交互 / 非 TTY 栈存活只汇报、栈未运行则正常启动）"


def parse_launcher_args(argv: Iterable[str]) -> Dict[str, Any]:
    """解析显式参数：返回 {action, error}；action ∈ default/status/restart/stop/open。"""
    args = list(argv or [])
    if not args:
        return {"action": "default", "error": None}
    actions = []
    for a in args:
        mapped = _ACTIONS.get(a)
        if mapped is None:
            return {"action": None, "error": f"unknown argument: {a}"}
        actions.append(mapped)
    uniq = sorted(set(actions))
    if len(uniq) > 1:
        return {"action": None, "error": "conflicting actions: " + ", ".join(args)}
    return {"action": uniq[0], "error": None}


def safe_input(prompt: str = "", default: str = "", stream=None) -> str:
    """TTY 守卫：非 TTY 直接返回 default（绝不阻塞/绝不落 EOF 分支误动作）；TTY 下 EOF/OSError 回落 default。"""
    stream = stream if stream is not None else sys.stdin
    try:
        tty = bool(stream.isatty())
    except Exception:
        tty = False
    if not tty:
        return default
    try:
        return input(prompt)
    except (EOFError, OSError):
        return default


# ── 脏树摘要（只读 working_tree_state；默认只告警不阻断）──────────────────

def dirty_tree_summary(base_dir: str) -> Dict[str, Any]:
    try:
        st = working_tree_state(base_dir) or {}
    except Exception as exc:  # noqa: BLE001 — 取证面不得阻断启动
        return {"clean": None, "dirty_count": 0, "dirty_files": [],
                "config_dirty": [], "digest": None, "git_error": f"{type(exc).__name__}: {exc}"}
    files = list(st.get("modified") or []) + list(st.get("untracked") or [])
    return {
        "clean": st.get("clean"),
        "dirty_count": len(files),
        "dirty_files": files[:20],
        "config_dirty": list(st.get("config_dirty") or []),
        "digest": st.get("digest"),
        "git_error": st.get("git_error"),
    }


def log_dirty_tree(log_fn: Callable[[str], Any], base_dir: str) -> Dict[str, Any]:
    summary = dirty_tree_summary(base_dir)
    if summary.get("git_error"):
        log_fn(f"  [WARN] 工作树状态不可读（git 只读检查失败: {summary['git_error']}）——仅提示不阻断启动")
    elif summary.get("clean") is False:
        extra = f"，config 脏: {summary['config_dirty']}" if summary.get("config_dirty") else ""
        log_fn(f"  [WARN] 工作树不干净（dirty={summary['dirty_count']}: {summary['dirty_files'][:5]}）{extra}——仅提示不阻断启动")
    else:
        log_fn("  工作树: clean（git 只读检查）")
    return summary


# ── 调用方留痕（data/startup_status.json 追加字段并在后续相位/write 中保留）──

def collect_launcher_trace(argv=None, pid=None, ppid=None, python=None, now=None,
                           dirty_tree: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    trace = {
        "launcher_pid": int(pid if pid is not None else os.getpid()),
        "parent_pid": int(ppid if ppid is not None else os.getppid()),
        "argv": [str(x) for x in (argv if argv is not None else sys.argv)],
        "started_at": now or datetime.now().isoformat(),
        "python": python or sys.executable,
    }
    if dirty_tree is not None:
        trace["dirty_tree"] = dirty_tree
    return trace


def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def merge_launcher_fields(path: str, status: Dict[str, Any]) -> Dict[str, Any]:
    """把既有 startup_status.json 中的 launcher 留痕字段并入新状态（watchdog 写前调用）。"""
    merged = dict(status or {})
    old = _read_json(path)
    for key in LAUNCHER_FIELDS:
        if key in old and key not in merged:
            merged[key] = old[key]
    return merged


def write_startup_status(path: str, payload: Dict[str, Any], launcher_trace: Optional[Dict[str, Any]] = None,
                         indent: Optional[int] = None) -> Dict[str, Any]:
    """写 startup_status.json：保留既有 launcher 留痕；本次 trace 优先；写失败静默不影响启动。"""
    status = merge_launcher_fields(path, dict(payload or {}))
    if launcher_trace:
        for key in LAUNCHER_FIELDS:
            if key in launcher_trace:
                status[key] = launcher_trace[key]
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            if indent is None:
                json.dump(status, f, ensure_ascii=False)
            else:
                json.dump(status, f, ensure_ascii=False, indent=indent)
    except Exception:
        pass
    return status


# ── 只读状态汇报与 CLI 路由 ───────────────────────────────────────────────

def _probe_live(ns: Dict[str, Any]):
    pids: List[int] = []
    try:
        get_pids = ns.get("get_project_processes")
        if callable(get_pids):
            pids = list(get_pids() or [])
    except Exception:
        pids = []
    engine = None
    try:
        is_main = ns.get("is_main_py_alive")
        engine = is_main() if callable(is_main) else None
    except Exception:
        engine = None
    dash = False
    try:
        cp = ns.get("check_port")
        dash = bool(cp(8080)) if callable(cp) else False
    except Exception:
        dash = False
    live_fn = ns.get("live_stack_pids")
    try:
        live = list(live_fn(pids, engine, dash) or []) if callable(live_fn) else list(pids)
    except Exception:
        live = list(pids)
    return pids, engine, dash, live


def _print_status(ns: Dict[str, Any]) -> int:
    pids, engine, dash, live = _probe_live(ns)
    print("  OKX 量化交易系统状态（--status，只读，不动任何进程）")
    if live or engine or dash:
        print("  运行状态: 运行中")
        print(f"  交易引擎 PID: {engine if engine else '未检测到'}")
        print(f"  Dashboard 8080: {'可访问' if dash else '未监听'}")
        print(f"  栈/项目进程: {pids}")
    else:
        print("  运行状态: 未运行（未检测到交易引擎 / Dashboard）")
    return 0


def run_cli(argv: Iterable[str], ns: Dict[str, Any]) -> int:
    """start.py 入口路由：ns 为 start.py 模块 globals()（提供探测函数与 main）。"""
    parsed = parse_launcher_args(argv)
    action = parsed.get("action")
    if parsed.get("error") or action is None:
        print(f"参数错误: {parsed.get('error')}")
        print(USAGE)
        return 2
    if action == "status":
        return _print_status(ns)
    if action == "open":
        try:
            webbrowser.open("http://localhost:8080")
        except Exception:
            pass
        return 0
    if action == "stop":
        try:
            proc = subprocess.run([sys.executable, "stop.py"], cwd=ns.get("BASE_DIR") or os.getcwd())
            return int(getattr(proc, "returncode", 0) or 0)
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] 调用 stop.py 失败: {type(exc).__name__}: {exc}")
            return 1
    main_fn = ns.get("main")
    if not callable(main_fn):
        print("内部错误: main 不可用")
        return 1
    if action == "restart":
        main_fn(force_restart=True)
    else:
        main_fn()
    return 0


# ── launcher 壳清理（stop.py 调用：venv stub＋base 对，别让陈旧壳堆积）──────

def _is_start_script_cmd(cmd: str) -> bool:
    for tok in (cmd or "").replace('"', " ").split():
        low = tok.replace("\\", "/").lower()
        if low.endswith("scripts/start.py"):
            return False
        if low.rsplit("/", 1)[-1] == "start.py":
            return True
    return False


def select_launcher_shell_pids(rows: Iterable[Any], project_dir: str = "",
                               exclude_pid: Optional[int] = None,
                               launcher_pid: Optional[int] = None) -> List[int]:
    """从 (pid, ppid, cmdline) 行里选出本项目的 start.py launcher 壳（stub 根＋其子壳）。

    归属判据：cmdline 含本项目路径（或 okx_quant_trading）的 start.py 进程，及其后代；
    另纳入 startup_status.json 留痕的 launcher_pid（父 stub 已消失的孤立 base 壳也能认回）。
    `scripts/start.py` 与非本项目 start.py 一律不碰。
    """
    norm_rows = []
    for r in rows or ():
        try:
            norm_rows.append((int(r[0]), int(r[1]), str(r[2] or "")))
        except (TypeError, ValueError, IndexError):
            continue
    children: Dict[int, List[int]] = {}
    cmd_by_pid: Dict[int, str] = {}
    for pid, ppid, cmd in norm_rows:
        children.setdefault(ppid, []).append(pid)
        cmd_by_pid[pid] = cmd
    # 只沿 start.py 进程链闭包（venv stub start.py → base python start.py）；
    # 不得把 start.py 的子进程 watchdog/main/dashboard 卷进来（2026-12-17 现场：stop.py 预清理若做全后代闭包
    # 会在 [0/4] 在途单普查之前连带硬杀运行中的引擎/watchdog/看板）。
    want = (project_dir or "").replace("\\", "/").lower().rstrip("/")
    roots: List[int] = []
    for pid, _ppid, cmd in norm_rows:
        if not _is_start_script_cmd(cmd):
            continue
        norm_cmd = cmd.replace("\\", "/").lower()
        if (want and want in norm_cmd) or "okx_quant_trading" in norm_cmd:
            roots.append(pid)
    if launcher_pid is not None:
        for pid, _ppid, cmd in norm_rows:
            if pid == int(launcher_pid) and _is_start_script_cmd(cmd):
                roots.append(pid)
    picked = set()
    queue = list(roots)
    while queue:
        pid = queue.pop()
        if pid in picked:
            continue
        picked.add(pid)
        for child in children.get(pid, ()):
            if _is_start_script_cmd(cmd_by_pid.get(child, "")):
                queue.append(child)
    if exclude_pid is not None:
        picked.discard(int(exclude_pid))
    return sorted(picked)


def _terminate_pids(pids: List[int]) -> None:
    if not pids:
        return
    try:
        script = ";".join(f"Stop-Process -Id {int(p)} -Force -ErrorAction SilentlyContinue" for p in pids)
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                       capture_output=True, timeout=15)
    except Exception:
        pass


def cleanup_launcher_shells(project_dir: str, launcher_pid: Optional[int] = None,
                            my_pid: Optional[int] = None, rows: Optional[Iterable[Any]] = None,
                            status_path: Optional[str] = None,
                            kill_fn: Optional[Callable[[List[int]], Any]] = None,
                            log_fn: Callable[[str], Any] = print) -> List[int]:
    """stop.py 清理 launcher 壳：返回被选中的 PID 列表（已终止；失败不抛）。"""
    if rows is None:
        try:
            from kernel.process_scope import python_process_rows
            rows = python_process_rows()
        except Exception as exc:  # noqa: BLE001
            log_fn(f"  [WARN] launcher 壳枚举失败（不影响停栈）: {type(exc).__name__}: {exc}")
            rows = []
    if launcher_pid is None and status_path:
        launcher_pid = _read_json(status_path).get("launcher_pid")
    exclude = my_pid if my_pid is not None else os.getpid()
    selected = select_launcher_shell_pids(rows, project_dir=project_dir,
                                          exclude_pid=exclude, launcher_pid=launcher_pid)
    if not selected:
        return []
    if kill_fn is not None:
        kill_fn(selected)
    else:
        _terminate_pids(selected)
    try:
        log_fn(f"  launcher 壳已清理: {selected}")
    except Exception:
        pass
    return selected
