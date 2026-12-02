# unregister_tasks.ps1 - Rollback for register_tasks.ps1.
# Removes the three WB2A-* scheduled tasks. Logs/state files under
# scripts/wb2a_compensation/ are left in place as evidence; delete manually if needed.
$ErrorActionPreference = "Stop"

$names = @("WB2A-Checkin-0900", "WB2A-Checkin-2100", "WB2A-Keepalive-2200")
foreach ($n in $names) {
    $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    if ($t) {
        Unregister-ScheduledTask -TaskName $n -Confirm:$false
        Write-Host "[unregister] removed $n"
    } else {
        Write-Host "[unregister] not present: $n"
    }
}
Write-Host "[unregister] done."
