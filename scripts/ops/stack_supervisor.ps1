# OKX quant stack supervisor (idempotent, scheduled-task entry point).
# ASCII-only on purpose: Windows PowerShell 5 reads BOM-less .ps1 as ANSI.
$ErrorActionPreference = "Continue"

$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
if (-not (Test-Path (Join-Path $Root "watchdog.py"))) { throw "repo root not found: $Root" }
Set-Location $Root

$Py = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { throw "python not found: $Py" }

$LogDir = Join-Path $Root "logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
$Log = Join-Path $LogDir "stack_supervisor.log"

function Write-SupLog([string]$msg) {
    Add-Content -Path $Log -Value ("{0} | {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg) -Encoding UTF8
}

function Get-StackProcs {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -and $_.CommandLine -like "*okx_quant_trading*"
    }
}

function Test-Listening([int]$port) {
    try { return [bool](Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction Stop) } catch { return $false }
}

$procs = Get-StackProcs
$wd = @($procs | Where-Object { $_.CommandLine -like "*watchdog.py*" })
if ($wd.Count -eq 0) {
    # #512: start.py launches the watchdog with a relative script path ("watchdog.py")
    # and cwd=repo root, so its CommandLine has no project path and the filter above
    # misses it. Every 5 minutes this script then started another watchdog; the
    # duplicate main.py cannot get the named mutex and dies after ~35s, forever.
    # Fallback: when THIS project's heartbeat is fresh (<=120s), accept any live
    # watchdog.py process as ours. When the heartbeat is stale (stack really down)
    # the fallback stays off, so "missing -> start" semantics are unchanged.
    $hbFile = Join-Path $Root "data\heartbeat.json"
    $hbAgeSec = 99999
    if (Test-Path $hbFile) { $hbAgeSec = ((Get-Date) - (Get-Item $hbFile).LastWriteTime).TotalSeconds }
    if ($hbAgeSec -le 120) {
        $allPy = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue
        $wd = @($allPy | Where-Object { $_.CommandLine -and $_.CommandLine -match "watchdog\.py" })
        if ($wd.Count -gt 0) {
            Write-SupLog ("watchdog matched via relative-path fallback pid={0}" -f ($wd[0].ProcessId))
        }
    }
}
if ($wd.Count -eq 0) {
    Start-Process -FilePath $Py -ArgumentList "watchdog.py" -WorkingDirectory $Root -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LogDir "sv_watchdog_out.log") `
        -RedirectStandardError (Join-Path $LogDir "sv_watchdog_err.log")
    Write-SupLog "watchdog missing -> started"
    Start-Sleep -Seconds 10
    $procs = Get-StackProcs
} else {
    Write-SupLog ("watchdog alive pid={0}" -f ($wd[0].ProcessId))
}

$portUp = Test-Listening 8080
if (-not $portUp) {
    $dash = @($procs | Where-Object { $_.CommandLine -like "*dashboard_api.py*" })
    if ($dash.Count -eq 0) {
        Start-Process -FilePath $Py -ArgumentList "dashboard_api.py" -WorkingDirectory $Root -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $LogDir "sv_dashboard_out.log") `
            -RedirectStandardError (Join-Path $LogDir "sv_dashboard_err.log")
        Write-SupLog "dashboard port 8080 down -> started"
    } else {
        Write-SupLog "dashboard process exists but port 8080 not listening (skip)"
    }
    Start-Sleep -Seconds 5
    $portUp = Test-Listening 8080
}

$hb = Join-Path $Root "data\heartbeat.json"
$age = "n/a"
if (Test-Path $hb) { $age = [math]::Round(((Get-Date) - (Get-Item $hb).LastWriteTime).TotalSeconds) }
$engine = @($procs | Where-Object { $_.CommandLine -like "*main.py*" }).Count
Write-SupLog ("check done: engine_proc={0} heartbeat_age={1}s port8080={2}" -f $engine, $age, $portUp)
