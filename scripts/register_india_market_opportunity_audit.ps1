$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $PSScriptRoot 'run_india_market_opportunity_audit.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -File "{0}"' -f $launcher) `
    -WorkingDirectory $workspace
$india = [TimeZoneInfo]::FindSystemTimeZoneById('India Standard Time')
$local = [TimeZoneInfo]::Local
$today = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $india).Date
$first = $today.AddHours(9).AddMinutes(45)
$rounds = @(0..11 | ForEach-Object { $first.AddMinutes(30 * $_) })
$rounds += $today.AddHours(15).AddMinutes(31)
$triggers = foreach ($at in $rounds) {
    $localAt = [TimeZoneInfo]::ConvertTime($at, $india, $local)
    New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $localAt
}
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 12) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'IndiaMarketOpportunityAudit' -Action $action `
    -Trigger $triggers -Settings $settings -Principal $principal `
    -Description 'Read-only India market opportunity audit, independent of paper and shadow trading workers.'
