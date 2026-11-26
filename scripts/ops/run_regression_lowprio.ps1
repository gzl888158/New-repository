<#
  以低优先级跑全量回归，避免抢占交易进程 CPU 导致心跳过期。

  背景（实盘 2026-11-14 12:27:17）：全量 pytest 约 250~340s 的满负荷 CPU 争用把
  交易事件循环饿住，心跳 12:26:43 过期，看门狗判定进程失能并**非计划重启**了实盘
  系统。回归必须跑，但不能拿实盘换，所以把回归进程降到 BelowNormal。
  12:42 实测：BelowNormal 跑完 5527 个用例耗时 340.77s（正常优先级 249s），
  期间 ops_watchdog 心跳 age 0.5~0.8s，零重启。

  【2026-11-18 第十九轮更正：原注释「交易进程始终能拿到它要的 CPU」已被证伪】
  psutil 实测整条实盘链（main 32984 ← 44140 ← watchdog 7560 ← 41504）优先级
  全为 BELOW_NORMAL(16384)，且 watchdog/start/main 无任何设置优先级的代码 ⇒ 属
  继承。因此 BelowNormal 的回归与实盘**平级竞争**，不是「让路」。19:40:07–19:47:45
  那次回归窗口内停摆 0 起，但巡检拉取超时 6 次、每次 trading gate CLOSED
  (patrol_api_failed)，CPU 峰值 100%，另 1 次 position sync TimeoutError。
  ⇒ 不得用「零停摆」宣称「零影响」。登记 #141，是否把实盘链提到 Normal 待用户定。

  用法（仓库根目录）：
      powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ops\run_regression_lowprio.ps1
  默认输出**落在取证目录** `docs\ops\_regression_<时间戳>.txt`（＋ `.err`、`.mutation-marker`），
  后台执行时靠它看进度。第 71 轮 #299：那一份背书原件当时只存在 %TEMP%，台账却说
  「背书原件 docs/ops/_r71_regression.txt」——取证面与引用面因此天然不闭合。
  自本轮起背书默认入库，不再依赖事后手工拷贝；要改位置用 -Out（相对仓库根）。
#>
param([string]$Out = "docs\ops\_regression_$((Get-Date -Format 'yyyyMMdd_HHmmss')).txt")

$OutDir = Split-Path -Parent $Out
if ($OutDir -and -not (Test-Path $OutDir)) {
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
}

$py = Join-Path (Get-Location) ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Output "interpreter-not-found: $py"
    exit 2
}

# #236：背书完整性——回归一旦启动，任何 .py / complexity_baseline.json 的保存都使该份
# 背书测的不是它声称的那份代码（第 52 轮实证 2 failed 同源脏手）。先记录起点，收尾时核对。
# 守卫自身要求 UTF-8 模式（#223）：`-X utf-8` 这类拼错会被解释器静默忽略 ⇒ 直接拒绝开跑。
$guard = Join-Path (Get-Location) 'scripts\ops\py_mutation_guard.py'
$marker = "$Out.mutation-marker"
& $py -X utf8 $guard stamp --marker $marker
if ($LASTEXITCODE -ne 0) {
    Write-Output "MUTATION-STAMP-FAILED rc=$LASTEXITCODE：没有起点就无法证明背书干净，拒绝开跑"
    exit 4
}

$pi = Start-Process -FilePath $py `
    -ArgumentList '-m', 'pytest', 'tests/', '-q', '--ignore=tests/integration/test_capital_integration.py' `
    -NoNewWindow -PassThru `
    -RedirectStandardOutput $Out -RedirectStandardError "$Out.err"
try {
    $pi.PriorityClass = 'BelowNormal'
} catch {
    Write-Output "priority-set-failed: root $($_.Exception.Message)"
}

# #425（2026-11-27 00:37 实测）：上面那一行只降级了 `.venv\Scripts\python.exe` 这个
# **转接桩**。它会把真正的 pytest 交给 base 解释器（`C:\Program Files\Python312\python.exe`）
# 作子进程跑（本轮父 57852／子 62272，同一条 cmdline），子进程在 Start-Process 返回后
# 数毫秒内创建、继承 Normal ⇒ 历轮「BelowNormal 背书」其实一直在与实盘**同优先级**抢 CPU，
# #141 当年量到的回归窗卡顿由此解释。手工把子进程设成 BelowNormal 后，同一窗内
# 事件循环停滞从当日累计 25 次降到 0 次。
# 修＝启动后轮询整棵后代树逐个降级（先快后慢：前 60 s 每 500 ms，之后每 5 s，
# 因为测试自身也会短促拉起 python 子进程），并把命中的 pid 打进取证面。
function Set-SubtreeBelowNormal {
    param([int]$RootPid, $Done)
    $byParent = @{}
    foreach ($p in Get-CimInstance Win32_Process -ErrorAction SilentlyContinue) {
        $ppid = [int]$p.ParentProcessId
        if (-not $byParent.ContainsKey($ppid)) { $byParent[$ppid] = New-Object System.Collections.ArrayList }
        [void]$byParent[$ppid].Add($p)
    }
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue($RootPid)
    while ($queue.Count -gt 0) {
        $cur = [int]$queue.Dequeue()
        if (-not $byParent.ContainsKey($cur)) { continue }
        foreach ($c in $byParent[$cur]) {
            $cid = [int]$c.ProcessId
            $queue.Enqueue($cid)
            if ($Done.Contains($cid)) { continue }
            try {
                $np = Get-Process -Id $cid -ErrorAction Stop
                $np.PriorityClass = 'BelowNormal'
                [void]$Done.Add($cid)
                Write-Output "priority-set: pid=$cid name=$($c.Name) parent=$cur class=BelowNormal"
            } catch {
                Write-Output "priority-set-failed: pid=$cid $($_.Exception.Message)"
            }
        }
    }
}

$_demoted = New-Object 'System.Collections.Generic.HashSet[int]'
$_t0 = Get-Date
while (-not $pi.HasExited) {
    Set-SubtreeBelowNormal -RootPid $pi.Id -Done $_demoted
    if (((Get-Date) - $_t0).TotalSeconds -lt 60) { Start-Sleep -Milliseconds 500 } else { Start-Sleep -Seconds 5 }
}
Set-SubtreeBelowNormal -RootPid $pi.Id -Done $_demoted
$pi.WaitForExit()
Write-Output "exit=$($pi.ExitCode) priority=$($pi.PriorityClass) hasexited=$($pi.HasExited) descendants-demoted=$($_demoted.Count)"
Get-Content $Out -Tail 25
# #137：$pi.ExitCode 在 RedirectStandardOutput 下恒为空，不能背书回归通过。
# 权威判据只能是 pytest 汇总行（'===== N passed[, M failed]... ====='）。
# #146：实盘 2026-11-19 连续两跑（6111 passed 明明在文件里）Select-String 都读不到 →
# 背书恒退 3，「通过」与「失败」在退出码上不可区分，等于没有门禁。改为双路读取，
# 并把失败原因打出来（不再静默吞掉非终止错误）。
$ErrorActionPreference = 'Continue'
$summary = Select-String -Path $Out -Pattern '[0-9]+ passed' -ErrorVariable serr | Select-Object -Last 1
if (-not $summary) {
    Write-Output "select-string-failed: $(if ($serr) { $serr[0].Exception.Message } else { 'no-match' })"
    $line = Get-Content $Out -Tail 80 -ErrorAction SilentlyContinue |
        Where-Object { $_ -match '[0-9]+ passed' } | Select-Object -Last 1
    if ($line) { $summary = @{ Line = $line } }
}
if (-not $summary) {
    Write-Output "NO-SUMMARY: pytest 未产出汇总行（回归被中断或未完成），不可背书通过"
    exit 3
}
Write-Output "SUMMARY: $($summary.Line.Trim())"
if ($summary.Line -match '[1-9][0-9]* (failed|error)') {
    Write-Output "REGRESSION-FAILED"
    exit 1
}
# #236：汇总行通了还不等于背书可用——启动后改过代码的「通过」是假通过。
& $py -X utf8 $guard check --marker $marker
if ($LASTEXITCODE -ne 0) {
    Write-Output "ENDORSEMENT-VOID（#236）rc=$LASTEXITCODE：回归启动后有 .py/基线保存，本份背书作废，必须复跑"
    exit 4
}
exit 0
