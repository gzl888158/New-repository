"""
OKX 量化交易系统 - 停止脚本
将所有停止逻辑统一在 Python 中实现，批处理仅做最简转发。
"""
import os
import sys
import time
import socket
import subprocess
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

# 台账#395：停栈前的在途单普查——判据与落盘都在 utils/stop_inflight_census.py，
# 存量文件冻结，这里只留一条入口调用。
from utils.stop_inflight_census import note_inflight_before_stop
from utils.launcher_cli import cleanup_launcher_shells

# ── 工具函数 ──

def run_ps(script, timeout=15):
    """运行 PowerShell 脚本"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=timeout, cwd=BASE_DIR
        )
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "TIMEOUT"
    except Exception as e:
        return -1, "", str(e)

def get_project_pids():
    """返回应当被停止的交易栈进程 PID（判据见 kernel/process_scope.py）。

    旧判据是「命令行含 okx_quant_trading」，于是 venv 里跑起来的一切都算栈进程：
    pytest 全量回归、`_probe_*/_diag_*` 探针、运维脚本，以及 external_watchdog 自己
    （它每 2 分钟被调度任务拉起，命令行含项目路径）。实盘在跑时手工执行 stop.py
    会把这些一并杀掉——2026-11-17 09:31 那场回归被中途杀死就是同一类误杀。
    现在只认栈入口（main.py / watchdog.py / dashboard_api.py / run_live.py）及其子孙。
    """
    from kernel.process_scope import stack_pids_to_kill
    return stack_pids_to_kill(os.getpid(), BASE_DIR)

def check_port(port=8080):
    """检查端口是否被监听"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False
    finally:
        sock.close()

def kill_python_port_owner(port=8080):
    """强杀占用指定端口的 python/pythonw 监听者（残留 dashboard 兜底）。

    仅终止进程名为 python 或 pythonw 的占用者；其他进程（其他程序）只返回告警信息，
    绝不误杀。返回 (action, detail)：action ∈ killed/foreign/none。
    """
    script = (
        f"$c = Get-NetTCPConnection -LocalPort {port} -State Listen "
        "-ErrorAction SilentlyContinue | Select-Object -First 1; "
        "if ($c) { "
        "$proc = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue; "
        "if ($proc -and $proc.ProcessName -in @('python','pythonw')) { "
        "Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue; "
        "Write-Host ('KILLED:' + $c.OwningProcess) "
        "} elseif ($proc) { "
        "Write-Host ('FOREIGN:' + $proc.ProcessName + ':' + $c.OwningProcess) "
        "} else { Write-Host 'NONE' } "
        "} else { Write-Host 'NONE' }"
    )
    _, stdout, _ = run_ps(script)
    out = (stdout or "").strip().splitlines()[-1] if stdout else ""
    if out.startswith("KILLED:"):
        return "killed", out.split(":", 1)[1]
    if out.startswith("FOREIGN:"):
        return "foreign", out.split(":", 1)[1]
    return "none", ""

# ── 主流程 ──

def main():
    print("=" * 60)
    print("  OKX 量化交易系统 - 停止脚本")
    print(f"  时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)
    print()

    # ── [0/4] 在途单普查（台账#395）──
    # 必须排在任何停止动作之前：进程一停，「已记账未回执」的那笔就已经留下了。
    print("[0/4] 停栈前在途单普查...")
    try:
        # 宽限期取真值注入（`utils` 不许 import `execution`，架构门禁 [A] 防成环）
        from execution.order_selfheal import INIT_RESIDUE_GRACE_SECONDS

        note_inflight_before_stop(grace_s=INIT_RESIDUE_GRACE_SECONDS)
    except Exception as exc:
        print(f"      [WARN] 普查异常（不影响停栈流程）: {type(exc).__name__}: {exc}")
    print()

    # ── [1/4] 请求退出（Windows 实为硬终止，#480） ──
    print("[1/4] 请求退出（Windows 为硬终止）...")
    pids = get_project_pids()
    if not pids:
        print("      无运行中进程，跳过")
    else:
        print(f"      通知 {len(pids)} 个进程退出...")
        # #480：Stop-Process 在 Windows 上走 TerminateProcess＝硬杀、不投递任何信号；main.py 优雅链跨 console 不可达（日志 0 条标记），真实保护＝[0/4] 普查＋[3/4] 清理＋启动自愈
        kill_script = ";".join(
            f"Stop-Process -Id {pid} -ErrorAction SilentlyContinue"
            for pid in pids
        )
        run_ps(kill_script, timeout=10)

        # 轮询等待最多 10 秒
        print("      等待进程退出（最多 10 秒）...")
        all_gone = False
        for _ in range(10):
            time.sleep(1)
            remaining = get_project_pids()
            if not remaining:
                all_gone = True
                break
        if all_gone:
            print("      全部已退出")
        else:
            remaining = get_project_pids()
            print(f"      仍有 {len(remaining)} 个进程未退出")

    print()

    # ── [2/4] 强制清理 ──
    remaining = get_project_pids()
    if remaining:
        print("[2/4] 强制清理残留进程...")
        print(f"      强制终止 {len(remaining)} 个进程...")
        kill_script = ";".join(
            f"Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue"
            for pid in remaining
        )
        run_ps(kill_script, timeout=10)
        time.sleep(3)

        # 复查
        final = get_project_pids()
        if final:
            print(f"      [WARN] {len(final)} 个顽固进程无法终止 (PID: {', '.join(map(str, final))})")
        else:
            print("      0 残留进程")
    else:
        print("[2/4] 跳过（无残留进程）")
    print()

    # ── [3/4] 清理残留文件 ──
    print("[3/4] 清理残留文件...")
    files_to_clean = [
        "data/app.lock",
        "data/heartbeat.json",
        "data/startup_status.json",
    ]
    for f in files_to_clean:
        path = os.path.join(BASE_DIR, f)
        if os.path.exists(path):
            try:
                os.remove(path)
                print(f"      已清理: {f}")
            except Exception:
                # 如果普通删除失败，尝试 PowerShell 强制删除
                ps_path = f.replace("\\", "\\\\")
                run_ps(f"Remove-Item '{ps_path}' -Force -ErrorAction SilentlyContinue", timeout=5)

    # 清理 _workspace 目录
    ws_dir = os.path.join(BASE_DIR, "data", "_workspace")
    if os.path.exists(ws_dir):
        import shutil
        try:
            shutil.rmtree(ws_dir, ignore_errors=True)
            print("      已清理: data/_workspace")
        except Exception:
            pass
    print()

    # ── [4/4] 验证端口释放 ──
    print("[4/4] 验证端口释放...")
    if check_port(8080):
        # 端口仍被占用：残留 dashboard 会让新实例抢锁/抢端口循环（2026-10 事故），
        # 对 python 占用者直接强杀；非 python 程序只告警不误杀。
        action, detail = kill_python_port_owner(8080)
        if action == "killed":
            print(f"      端口 8080 被残留 python 进程 (PID={detail}) 占用，已强制终止")
            # 等待 OS 释放端口并复核
            port_freed = False
            for _ in range(5):
                time.sleep(1)
                if not check_port(8080):
                    port_freed = True
                    break
            print("      端口 8080: 已释放" if port_freed
                  else "      [WARN] 端口 8080 强杀后仍未释放，请手工核查")
        elif action == "foreign":
            print(f"      [WARN] 端口 8080 被非 Python 程序占用: {detail}（未终止，请手工处理）")
        else:
            print("      [WARN] 端口 8080 仍被占用但未能定位占用进程")
    else:
        print("      端口 8080: 已释放")
    print()

    # ── 总结 ──
    print("=" * 60)
    print("  系统已停止")
    print("=" * 60)
    print()

    final_pids = get_project_pids()
    port_ok = not check_port(8080)
    if not final_pids and port_ok:
        print("  [OK] 无本项目残留进程，8080 端口已释放")
        print("  [OK] 可以安全启动")
    else:
        if final_pids:
            print(f"  [!!] 仍有 {len(final_pids)} 个残留进程 (PID: {', '.join(map(str, final_pids))})")
        if not port_ok:
            print("  [!!] 8080 端口仍被占用，新实例启动会抢锁/抢端口")
        print("  [!!] 建议处理上述残留后再启动（必要时重启电脑）")
    print()


if __name__ == "__main__":
    try:
        cleanup_launcher_shells(BASE_DIR, status_path=os.path.join(BASE_DIR, "data", "startup_status.json"))
        main()
    except KeyboardInterrupt:
        print("\n用户中断")
    except Exception as e:
        print(f"\n[FATAL] {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
    finally:
        try:
            input("按 Enter 退出...")
        except (EOFError, OSError):
            pass
