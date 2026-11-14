<#
  以低优先级跑全量回归，避免抢占交易进程 CPU 导致心跳过期。

  背景（实盘 2026-11-14 12:27:17）：全量 pytest 约 250~340s 的满负荷 CPU 争用把
  交易事件循环饿住，心跳 12:26:43 过期，看门狗判定进程失能并**非计划重启**了实盘
  系统。回归必须跑，但不能拿实盘换，所以把回归进程降到 BelowNormal：交易进程
  始终能拿到它要的 CPU。12:42 实测：BelowNormal 跑完 5527 个用例耗时 340.77s
  （正常优先级 249s），期间 ops_watchdog 心跳 age 0.5~0.8s，零重启。

  用法（仓库根目录）：
      powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ops\run_regression_lowprio.ps1
  输出同时写 %TEMP%\qoder_pytest_out.txt（后台执行时靠它看进度）。
#>
param([string]$Out = "$env:TEMP\qoder_pytest_out.txt")

$py = Join-Path (Get-Location) ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Output "interpreter-not-found: $py"
    exit 2
}

$pi = Start-Process -FilePath $py `
    -ArgumentList '-m', 'pytest', 'tests/', '-q', '--ignore=tests/integration/test_capital_integration.py' `
    -NoNewWindow -PassThru `
    -RedirectStandardOutput $Out -RedirectStandardError "$Out.err"
try {
    $pi.PriorityClass = 'BelowNormal'
} catch {
    Write-Output "priority-set-failed: $($_.Exception.Message)"
}
$pi.WaitForExit()
Write-Output "exit=$($pi.ExitCode) priority=$($pi.PriorityClass)"
Get-Content $Out -Tail 25
exit $pi.ExitCode
