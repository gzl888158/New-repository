# Elevated installer: replace user-level task with a boot-start SYSTEM task.
# ASCII-only (Windows PowerShell 5 reads BOM-less .ps1 as ANSI).
$ErrorActionPreference = "Continue"

$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$Log = Join-Path $Root "logs\elevate_task.log"
function L([string]$m) {
    Add-Content -Path $Log -Value ("{0} | {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m) -Encoding UTF8
}

L ("elevated start: whoami=" + (whoami))

$old = Get-ScheduledTask -TaskName "OKXQuantStackSupervisor" -ErrorAction SilentlyContinue
if ($old) {
    Unregister-ScheduledTask -TaskName "OKXQuantStackSupervisor" -Confirm:$false
    L "old user-level task removed"
}

$script = Join-Path $Root "scripts\ops\stack_supervisor.ps1"
if (-not (Test-Path $script)) { L "FAIL script missing"; exit 1 }

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument ("-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"" + $script + "`"")

$boot = New-ScheduledTaskTrigger -AtStartup
$rep = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName "OKXQuantStackSupervisor" -Action $action -Trigger @($boot, $rep) `
    -Principal $principal -Settings $settings `
    -Description "OKX quant stack self-healing: boot start, SYSTEM, every 5 min" -Force | Out-Null

$t = Get-ScheduledTask -TaskName "OKXQuantStackSupervisor"
L ("registered: state={0} user={1} logon={2} runlevel={3}" -f $t.State, $t.Principal.UserId, $t.Principal.LogonType, $t.Principal.RunLevel)

# Controlled restart so the stack is owned by SYSTEM from now on.
$Py = Join-Path $Root ".venv\Scripts\python.exe"
Set-Location $Root
L "stopping current stack"
"" | & $Py stop.py *>> $Log
Start-Sleep -Seconds 6

L "starting task"
Start-ScheduledTask -TaskName "OKXQuantStackSupervisor"
Start-Sleep -Seconds 55

$procs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like "*okx_quant_trading*" })
L ("procs={0}" -f $procs.Count)
foreach ($p in $procs) {
    $owner = (Get-CimInstance Win32_Process -Filter ("ProcessId=" + $p.ProcessId) | Invoke-CimMethod -MethodName GetOwner)
    L ("  pid={0} owner={1}\{2}" -f $p.ProcessId, $owner.Domain, $owner.User)
}
$health = & curl.exe -s --noproxy "*" --max-time 10 "http://127.0.0.1:8080/api/health"
L ("health=" + $health)
L "elevated script done"
