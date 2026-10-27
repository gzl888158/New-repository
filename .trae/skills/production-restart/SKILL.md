---
name: production-restart
description: Restart the live OKX trading stack on Windows with stop.py and start.py, then verify readiness heartbeat health and logs. Use when the user asks to 重启 重启系统 重启引擎 重启服务 or restart after code edits. Always require explicit user confirmation first.
---

# 生产重启（stop.py + start.py 全栈重启）

本仓库在 Windows PowerShell 5 上运行：watchdog + main.py(引擎) + dashboard_api.py + start.py 启动器。仅在用户明确要求/确认重启后执行；改完代码先过全量回归再重启。

## 0. 前置

- Shell cwd 必须是仓库根 `e:\新建文件夹\okx_quant_trading`；所有 python 用 `.\.venv\Scripts\python.exe`（Python 3.12.4），不用系统 python。
- PS5 用 `;` 不用 `&&`。

## 1. 停栈：stop.py（必须喂空输入）

stop.py 末尾有 `input("按 Enter 退出...")`，不喂输入会挂死：

```powershell
"" | .\.venv\Scripts\python.exe stop.py
```

预期：8 个进程（4 个服务 × 2 镜像：venv 转发壳 + 真实解释器）一轮优雅退出，自动清理 app.lock/heartbeat.json/startup_status.json，8080 释放。

## 2. 独立复核清零（不要只信 stop.py 输出）

```powershell
$procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'okx_quant_trading' }
if ($procs) { "STILL RUNNING: $($procs.Count)" } else { "CONFIRMED: zero" }
netstat -ano | findstr ":8080 "
```

注意：venv 壳进程 + `C:\Program Files\Python312\python.exe` 真实解释器**成对出现是正常转发结构，不是双开**；判断依据是 ParentProcessId 父子关系与 CommandLine 同一脚本。8080 允许残留 TIME_WAIT（无 LISTENING 即可）。若仍有 LISTENING，stop.py 含 `kill_python_port_owner` 强杀通道，必要时单独再跑一次 stop.py。

## 3. 启动：后台隐藏窗口

```powershell
Start-Process -FilePath ".venv\Scripts\python.exe" -ArgumentList "start.py" -WorkingDirectory "e:\新建文件夹\okx_quant_trading" -WindowStyle Hidden
```

## 4. 轮询就绪（字段名踩过坑）

读 `data\startup_status.json`，正确字段是 **`phase` / `main_ready` / `dashboard_ready`**（不是 status/main_status/dashboard_status，用过错误字段会一直读到空值）：

```powershell
for ($i=0; $i -lt 24; $i++) {
  Start-Sleep -Seconds 5
  try { $s = Get-Content "data\startup_status.json" -Raw -ErrorAction Stop | ConvertFrom-Json } catch { continue }
  if ($s.phase -eq 'running' -and $s.main_ready -eq $true -and $s.dashboard_ready -eq $true) {
    "READY elapsed=$($s.startup_elapsed_seconds)s"; break
  }
}
```

历史耗时约 10 秒。随后必须实测 health（不要只看状态文件）：

```powershell
Invoke-WebRequest -Uri "http://127.0.0.1:8080/api/health" -UseBasicParsing -TimeoutSec 10
```

期望 HTTP 200，JSON 含 `status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、心跳 age 个位秒。心跳本体在 `data\heartbeat.json`（pid/last_update/status=running）。

## 5. 日志核查（严格按重启时间戳过滤）

日志 `logs\trading_YYYY-MM-DD.log`。过滤重启时刻之后的错误时小时分钟都要卡（正则 `^2026-10-11 20:5[3-9]` 这类，单纯按小时过滤会混入重启前记录）。统计用 python re 比 Select-String 长管道可靠。

判读基线（历史既有噪音，非代码问题）：
- `MLDecisionEngine DISABLED due to missing sklearn ... fail-closed`：已知可选依赖缺失，每次启动一条 CRITICAL，无害。
- 启动后约 10 分钟内 `SYSTEM_HIGH_CPU 100%`：预热期瞬时，后续不复发即正常。
- 启动窗口附近 `NETWORK-DOWN` / HTTPSConnectionPool 超时：代理 127.0.0.1:789 环境抖动；持续不断才需处理。

真正要拦截的是：重启后**持续高频**的同一条 ERROR/CRITICAL（用 Counter 按 `模块:函数` 聚合 + 按小时分布识别），以及任何新出现的 Traceback。

## 6. 汇报口径

给出可核对事实：停机进程数、新心跳 PID、ready 耗时、health 原文、新代码相关错误计数；重启涉及生产交易，完成后明确当前心跳 PID 供后续会话对照。
