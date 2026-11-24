$ErrorActionPreference = 'Stop'
$root = 'E:\新建文件夹\okx_quant_trading'
$py = Join-Path $root '.venv\Scripts\python.exe'
$p = Start-Process -FilePath $py -ArgumentList '-X','utf8','-m','pytest','tests/unit/test_weekly_loss_circuit_breaker.py','-q','--no-header','-p','no:cacheprovider' `
     -WorkingDirectory $root -PassThru `
     -RedirectStandardOutput (Join-Path $root 'docs/ops/_r72_pytest_contamination_run.txt') `
     -RedirectStandardError  (Join-Path $root 'docs/ops/_r72_pytest_contamination_run.err')
try { $p.PriorityClass = 'BelowNormal' } catch { Write-Host "priority set failed: $_" }
Wait-Process -Id $p.Id
Write-Host "pytest exit=$($p.ExitCode)"
