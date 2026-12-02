# register_tasks.ps1 - Register WB2A compensation scheduled tasks (package A stopgap).
#
# Registers three Windows Scheduled Tasks that trigger wb2a_compensate.py at the
# Go scheduler's production windows (config.json schedule: checkin 9/21, keepalive 22;
# jitter_minutes=0 so exact-hour firing matches Go semantics):
#   WB2A-Checkin-0900   daily 09:00  ->  wb2a_compensate.py checkin
#   WB2A-Checkin-2100   daily 21:00  ->  wb2a_compensate.py checkin
#   WB2A-Keepalive-2200 daily 22:00  ->  wb2a_compensate.py keepalive
#
# Principal: SYSTEM (no logon required, same style as UnifiedAPIV2-Watchdog).
# Settings: StartWhenAvailable (late catch-up after sleep, see README diff list),
# 10 min execution cap, IgnoreNew (no stacked runs).
# Rollback: run unregister_tasks.ps1 (same directory).
#
# NOTE: keep comments in this file ASCII-safe where parsed by cmd-style tooling;
# registration itself is done via the ScheduledTasks PowerShell module.

$ErrorActionPreference = "Stop"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $here "wb2a_compensate.py"

# Prefer the project venv interpreter (same one prod-launch.cmd uses); fall back to PATH.
$py = Join-Path $here "..\..\trae\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    $py = (Get-Command python.exe -ErrorAction Stop).Source
}
$py = (Resolve-Path $py).Path
Write-Host "[register] python: $py"
Write-Host "[register] script : $script"

if (-not (Test-Path $script)) {
    throw "wb2a_compensate.py not found at $script"
}

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest

$jobs = @(
    @{ Name = "WB2A-Checkin-0900";   At = "09:00"; Action = "checkin" },
    @{ Name = "WB2A-Checkin-2100";   At = "21:00"; Action = "checkin" },
    @{ Name = "WB2A-Keepalive-2200"; At = "22:00"; Action = "keepalive" }
)

foreach ($j in $jobs) {
    $action = New-ScheduledTaskAction -Execute $py `
        -Argument ('"{0}" {1}' -f $script, $j.Action) `
        -WorkingDirectory $here
    $trigger = New-ScheduledTaskTrigger -Daily -At $j.At
    Register-ScheduledTask -TaskName $j.Name -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Force | Out-Null
    Write-Host ("[register] OK {0} daily {1} -> {2}" -f $j.Name, $j.At, $j.Action)
}

Write-Host "[register] done. Verify with: Get-ScheduledTask -TaskName 'WB2A-*'"
