$ErrorActionPreference = 'SilentlyContinue'
$tasks = Get-ScheduledTask | Where-Object { $_.State -ne 'Disabled' }
foreach ($t in $tasks) {
    foreach ($a in $t.Actions) {
        $line = "$($t.TaskName) | $($t.State) | $($a.Execute) $($a.Arguments)"
        if ($line -match 'okx_quant_trading|watchdog|dashboard_api|main\.py|external_watchdog') {
            Write-Output $line
        }
    }
}
Write-Output '--- startup shortcuts ---'
$dir = [Environment]::GetFolderPath('Startup')
Get-ChildItem $dir | ForEach-Object { Write-Output $_.Name }
