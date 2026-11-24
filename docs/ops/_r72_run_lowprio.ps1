param([string]$Target, [string]$OutFile)
$ErrorActionPreference = 'Stop'
$root = 'E:\新建文件夹\okx_quant_trading'
$py = Join-Path $root '.venv\Scripts\python.exe'
$p = Start-Process -FilePath $py -ArgumentList '-X','utf8','-m','pytest',$Target,'-q','--no-header','-p','no:cacheprovider' `
     -WorkingDirectory $root -PassThru -RedirectStandardOutput $OutFile -RedirectStandardError "$OutFile.err"
try { $p.PriorityClass = 'BelowNormal' } catch { Write-Host "priority set failed: $_" }
Wait-Process -Id $p.Id
Write-Host "exit=$($p.ExitCode)"
