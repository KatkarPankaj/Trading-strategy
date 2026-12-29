$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $PSScriptRoot 'run_india_opportunity_observer.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -WorkingDirectory $workspace -Argument (
    '-NoProfile -NonInteractive -WindowStyle Hidden -File "{0}"' -f $launcher)
$india = [TimeZoneInfo]::FindSystemTimeZoneById('India Standard Time')
$today = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $india).Date
$times = @(0..12 | ForEach-Object { $today.AddHours(9).AddMinutes(25 + 30 * $_) })
$times += $today.AddHours(15).AddMinutes(40)
$times += $today.AddHours(16).AddMinutes(5)
$times += $today.AddHours(17).AddMinutes(10)
$triggers = foreach ($stamp in $times) {
    $localTime = [TimeZoneInfo]::ConvertTime($stamp, $india, [TimeZoneInfo]::Local)
    New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $localTime
}
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -Priority 7 `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 12) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'IndiaOpportunityShadowV1' -Action $action -Principal $principal `
    -Settings $settings -Trigger $triggers -Description 'Local India shadow evidence only. No trading or AI calls.'
