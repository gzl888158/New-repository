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
    """获取本项目所有 Python 进程 PID（含 venv launcher 与 base python 子进程）。

    识别双通道（2026-10 事故加固：旧 watchdog/dashboard 曾因镜像路径启动漏杀，
    导致新实例抢 app.lock 循环）：
      1. 命令行含项目目录名 okx_quant_trading（原有路径通道）；
      2. 命令行含本系统特异入口脚本名（watchdog.py/run_live.py/dashboard_api.py），
         即使从镜像/副本目录以相对路径启动也能命中。
    再按父子关系把 launcher 的 base python 子进程纳入。
    """
    script = (
        "$all = @(Get-WmiObject Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" "
        "-ErrorAction SilentlyContinue); "
        "$entryPat = '[\\\\/ ]?(watchdog|run_live|dashboard_api)\\.py([\\s'']|$)'; "
        "$roots = @($all | Where-Object { "
        "(($_.CommandLine -like '*okx_quant_trading*' "
        "-or $_.CommandLine -match $entryPat) "
        "-and $_.CommandLine -notlike '*Get-WmiObject*' "
        "-and $_.CommandLine -notlike '*stop.py*' "
        "-and $_.CommandLine -notlike '*health_check*') }); "
        "$rootIds = @($roots | ForEach-Object { [int]$_.ProcessId }); "
        "$proj = @($all | Where-Object { "
        "($rootIds -contains [int]$_.ProcessId) "
        "-or ($rootIds -contains [int]$_.ParentProcessId) }); "
        "$proj | ForEach-Object { Write-Host $_.ProcessId }"
    )
    _, stdout, _ = run_ps(script)
    if not stdout:
        return []
    return [int(p) for p in stdout.split()]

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

    # ── [1/4] 优雅关闭 ──
    print("[1/4] 优雅关闭（通知进程自行退出）...")
    pids = get_project_pids()
    if not pids:
        print("      无运行中进程，跳过")
    else:
        print(f"      通知 {len(pids)} 个进程退出...")
        # 先用 Stop-Process（无 -Force），相当于发送关闭信号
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
