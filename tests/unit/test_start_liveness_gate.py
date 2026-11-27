"""P0 #95：start.py 存活判据不得把「本项目任意 Python 进程」当成活栈。

2026-11-16 实盘：引擎崩了，`get_project_processes()` 仍能匹配到 pytest/ops 探针进程，
`main()` 因此进入"系统已在运行中"分支 → `input()`；external_watchdog 用
`stdin=DEVNULL` 拉起 start.py，input() 抛 EOFError → choice="0" → sys.exit(0)，
6 次自愈全部空转，账户停摆 85 分钟且无人察觉。
"""
import importlib.util
import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load_root_launcher():
    """#442：按绝对路径取**仓库根**那个 start.py。

    `from start import live_stack_pids` 命中的是 sys.path 上第一个 `start`——只要有别的测试
    先把 `scripts/` 插进路径（`scripts/start.py` 确实存在），这里就会撞到没有该函数的兄弟文件，
    而那次 chdir 还会把同进程后续测试的 cwd 搬走。
    """
    spec = importlib.util.spec_from_file_location("okx_root_launcher_for_liveness",
                                                 REPO / "start.py")
    module = importlib.util.module_from_spec(spec)
    cwd_before = os.getcwd()
    try:
        spec.loader.exec_module(module)
    finally:
        os.chdir(cwd_before)
    return module


live_stack_pids = _load_root_launcher().live_stack_pids


def test_phantom_processes_do_not_count_as_alive_stack():
    """只有测试/脚本进程时：必须按"未运行"处理，走正常启动而不是弹交互菜单。"""
    assert live_stack_pids([1111, 2222], engine_pid=None, dashboard_alive=False) == []


def test_engine_process_counts_as_alive():
    assert live_stack_pids([1111], engine_pid=1111, dashboard_alive=False) == [1111]


def test_dashboard_port_alone_counts_as_alive():
    """引擎进程名匹配不到（命令行参数被改写）但 Dashboard 在听：仍视为活栈。"""
    assert live_stack_pids([1111], engine_pid=None, dashboard_alive=True) == [1111]


def test_no_processes_is_still_no_processes():
    assert live_stack_pids([], engine_pid=None, dashboard_alive=False) == []
    assert live_stack_pids([], engine_pid=9999, dashboard_alive=True) == []
