<#
  临时探针（不提交）：同 run_regression_lowprio.ps1，但把 pytest-timeout 的上限放宽到
  900s，用来判定 2026-11-16 17:51 那次「3% 处静默截断」到底是超时看门狗杀进程，
  还是外部把 powershell/python 整组干掉。
#>
param([string]$Out = "$env:TEMP\qoder_pytest_out_diag.txt")

$py = Join-Path (Get-Location) ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { Write-Output "interpreter-not-found: $py"; exit 2 }

$env:PYTHONUNBUFFERED = '1'
$pi = Start-Process -FilePath $py `
    -ArgumentList '-m', 'pytest', 'tests/', '-q', '--ignore=tests/integration/test_capital_integration.py', `
                  '--timeout=900', '-p', 'no:cacheprovider' `
    -NoNewWindow -PassThru `
    -RedirectStandardOutput $Out -RedirectStandardError "$Out.err"
try { $pi.PriorityClass = 'BelowNormal' } catch { Write-Output "priority-set-failed: $($_.Exception.Message)" }
$pi.WaitForExit()
Write-Output ("exit=[" + $pi.ExitCode + "] priority=" + $pi.PriorityClass + " elapsed=" + [int]$pi.ExitTime.Subtract($pi.StartTime).TotalSeconds + "s")
Get-Content $Out -Tail 20
exit $pi.ExitCode
