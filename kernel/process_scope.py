"""栈进程作用域：判定哪些 Python 进程属于本交易系统，哪些只是同一目录里的其它工作。

`start.py` 的清理和 `scripts/ops/external_watchdog.py` 都靠命令行文本识别进程。在此之前
判据是「命令行含 okx_quant_trading」，于是 venv 里跑起来的一切都算栈进程：pytest、
`_probe_*/_diag_*` 探针、运维脚本，以及 external_watchdog 自己。实盘后果（2026-11-17）：

- 守护每 2 分钟拉起一次 `start.py`，`start.py` 的 [1/5] 清理反手杀掉拉起它的守护实例，
  守护来不及写 `start_history` → 「每小时 <= 3 次」与「两次间隔 >= 300s」两道闸同时失效，
  00:00–09:31 就打了 287 条 `stack down -> started start.py`，`data/ops/watchdog_state.json`
  冻结在 11-16 17:39:03（最后一次成功落盘的时刻），`recovery FAILED` 自 11-16 16:55 起绝迹。
- 09:31 全量回归跑到 3% 被杀：`%TEMP%/qoder_pytest_out.txt` 最后写入 09:31:02，
  守护 09:31:03 拉起 start.py。#97 里被归因成 pytest-timeout 的中途死亡会话，多半也是这个。

所以判据换成「栈入口脚本名 ∪ 这些进程的子孙」：`main.py` / `watchdog.py` /
`dashboard_api.py` / `run_live.py` 才算根，非栈工作进程一律不碰。父子通道保留，
因为内部 watchdog 与 dashboard 是以相对脚本名由 base python 启动的（2026-10 事故加固），
只按路径匹配会漏杀真栈。
"""

import os
import subprocess

from loguru import logger

# 栈自身入口：start.py 只启这三个（watchdog.py 再启 main.py），run_live.py 是手工联调入口
STACK_ENTRY_SCRIPTS = frozenset({"main.py", "watchdog.py", "dashboard_api.py", "run_live.py"})
_PROJECT_MARKER = "okx_quant_trading"
_ROW_SEP = "\t"


def _script_name(token: str) -> str:
    return _forward(token).rsplit("/", 1)[-1]


def _forward(token: str) -> str:
    """统一成正斜杠小写路径。

    不能用 os.path.normcase：它在 Windows 上把正斜杠换成反斜杠，跨平台写法的路径
    （`D:/other/main.py`）就再也判不出「带目录」，containment 门禁形同不存在。
    """
    return token.strip().strip('"').strip("'").replace("\\", "/").lower()


def is_stack_command(command_line: str, project_dir: str = "") -> bool:
    """命令行是否属于交易栈自身进程。

    相对脚本名（`python watchdog.py`）也算——镜像目录启动是 2026-10 的实际事故形态；
    带绝对路径的入口必须落在本项目下，否则 `D:\\other\\main.py` 会被误判成我们的进程。
    """
    text = command_line or ""
    want_dir = _forward(os.path.abspath(project_dir)) if project_dir else ""
    for token in text.replace('"', " ").split():
        name = _script_name(token)
        if name not in STACK_ENTRY_SCRIPTS:
            continue
        path = _forward(token)
        if "/" in path.rstrip("/"):
            in_project = (_PROJECT_MARKER in path
                          or bool(want_dir) and path.startswith(want_dir + "/"))
            if not in_project:
                continue
        return True
    return False


def parse_process_rows(stdout: str) -> list:
    """把 `<pid>\\t<ppid>\\t<cmdline>` 逐行解析成三元组；无法解析的行直接丢掉。"""
    rows = []
    for line in (stdout or "").splitlines():
        parts = line.split(_ROW_SEP, 2)
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        rows.append((pid, ppid, parts[2] if len(parts) > 2 else ""))
    return rows


def select_stack_pids(rows: list, exclude_pid=None, project_dir: str = "") -> list:
    """纯函数：从进程行里挑出栈进程（入口 + 其全部后代，传递闭包）。"""
    children = {}
    for _pid, ppid, _cmd in rows:
        children.setdefault(ppid, []).append(_pid)
    roots = [pid for pid, _ppid, cmd in rows if is_stack_command(cmd, project_dir)]
    picked, queue, seen = set(), list(roots), set(roots)
    while queue:
        pid = queue.pop()
        picked.add(pid)
        for child in children.get(pid, ()):
            if child not in seen:
                seen.add(child)
                queue.append(child)
    if exclude_pid is not None:
        picked.discard(exclude_pid)
    return sorted(picked)


_LIST_PYTHONS_PS = (
    "$all = @(Get-WmiObject Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" "
    "-ErrorAction SilentlyContinue); "
    "$all | ForEach-Object { "
    "$cmd = ($_.CommandLine -replace \"`t\", ' '); "
    "Write-Host (\"{0}`t{1}`t{2}\" -f [int]$_.ProcessId, [int]$_.ParentProcessId, $cmd) }"
)


_OUTPUT_ENCODINGS = ("utf-8", "gbk", "mbcs")


def _decode_output(raw: bytes) -> str:
    """把 PowerShell 的输出字节解成文本，永不抛异常（#203）。

    PowerShell 用的是控制台码页（zh-CN 常为 GBK），而本进程可能跑在 UTF-8 模式下，两边不
    一致；PID 与 `_PROJECT_MARKER` 都是 ASCII，任何一路解码都能保住判据所需的字节，因此
    这里按候选码页依次试，最后兜在 latin-1（单字节、必然成功）上——只可能把中文解成乱码，
    不可能把整行解丢。
    """
    for enc in _OUTPUT_ENCODINGS:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1", errors="replace")


def python_process_rows() -> list:
    """当前机器上的 python/pythonw 进程行（非 Windows 或 PowerShell 不可用时返回空表）。

    #203：这里必须以 bytes 取回再自己解码。`text=True` 时解码发生在 subprocess 的读线程里，
    本项目路径含中文（GBK 字节），UTF-8 模式下解码失败只在该线程打一条 traceback，
    `proc.stdout` 变成 `None` ⇒ 函数静默返回 `[]` ⇒ 调用方（start.py 的清理、stop.py 的
    「无残留」结论、轮转脚本）把「枚举失败」当成「栈里没有进程」。枚举失败现在会打 ERROR。
    """
    if os.name != "nt":
        return []
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _LIST_PYTHONS_PS],
            capture_output=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.error(f"#203 进程枚举失败（PowerShell 不可用），栈判定按「无进程」处理但结论不可信: "
                     f"{type(e).__name__}: {e}")
        return []
    raw = proc.stdout or b""
    if proc.returncode != 0 or not raw:
        logger.error(f"#203 进程枚举异常: returncode={proc.returncode} stdout_bytes={len(raw)} "
                     f"stderr={_decode_output(proc.stderr or b'')[:200]!r} —— 空清单不代表没有栈进程")
        return []
    return parse_process_rows(_decode_output(raw))


def stack_pids_to_kill(my_pid=None, project_dir: str = "") -> list:
    """该被「清理旧进程」杀掉的 PID 列表：只含本系统交易栈自身进程。"""
    return select_stack_pids(python_process_rows(), exclude_pid=my_pid, project_dir=project_dir)
