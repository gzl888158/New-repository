"""r295 P2-4 启动编排防呆：默认无参数启动遇到运行中的交易栈时只做只读提示并安全退出。

历史（2026-12-28 16:27）：双击 `启动交易系统.bat` 后进入旧交互菜单，误触停止/重启
导致运行中栈被清理；防呆口径是默认启动绝不停止/重启已有栈，破坏性动作只能走
显式参数 `--restart` / `--stop`（与 `utils/launcher_cli.py` 的唯一入口约定一致）。
"""


def running_stack_lines(pids, dash_accessible: bool):
    return [
        "  系统已在运行中!",
        f"  进程 PID: {list(pids or [])}",
        f"  Dashboard: http://localhost:8080 ({'可访问' if dash_accessible else '等待中...'})",
        "  [防呆] 默认启动不会停止/重启已有交易栈。",
        "  重启系统: python start.py --restart",
        "  停止系统: python start.py --stop 或 stop.bat",
        "  查看状态: python start.py --status",
    ]


def print_running_stack(pids, dash_accessible: bool, log_fn=print):
    for line in running_stack_lines(pids, dash_accessible):
        log_fn(line)
