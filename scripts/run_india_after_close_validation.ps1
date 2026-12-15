param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')]
    [string]$Session,
    [ValidateSet(8004)]
    [int]$Port
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$india = [TimeZoneInfo]::FindSystemTimeZoneById('India Standard Time')
$indiaNow = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $india)
if ($indiaNow.ToString('yyyy-MM-dd') -ne $Session -or $indiaNow.TimeOfDay -lt [TimeSpan]::FromMinutes(930)) {
    throw 'The validation is restricted to the scheduled post-close session.'
}

$output = Join-Path (Get-Location) 'outputs/india-market-audit'
New-Item -ItemType Directory -Path $output -Force | Out-Null
$base = Join-Path $output "after-close-validation-$Session"
$env:PYTHONPATH = 'src;.'
$env:PYTHONIOENCODING = 'utf-8'
$headers = @{ Authorization = 'Bearer ' + (Get-Content -LiteralPath 'C:/private/india/operator-api-token.txt' -Raw).Trim() }

function Read-PaperStatus {
    foreach ($workerPort in $(if ($Port) { @($Port) } else { @(8002, 8004) })) {
        $url = "http://127.0.0.1:$workerPort"
        try {
            $positions = Invoke-RestMethod "$url/positions" -Headers $headers -TimeoutSec 10
            $orders = Invoke-RestMethod "$url/orders?open_only=true" -Headers $headers -TimeoutSec 10
            $loop = Invoke-RestMethod "$url/paper/loop" -Headers $headers -TimeoutSec 10
            $recovery = Invoke-RestMethod "$url/recovery" -Headers $headers -TimeoutSec 10
            [ordered]@{
                port = $workerPort
                mode = $positions.trading_mode
                position_count = @($positions.positions | Where-Object { $_ }).Count
                open_order_count = @($orders | Where-Object { $_ }).Count
                protection = $loop.protective_monitor.state
                protection_last_error = $loop.protective_monitor.last_error
                recovery_complete = $loop.protective_monitor.recovery_complete
                recovery_halted = $recovery.halted
                entry_pause_reason = $loop.entry_pause_reason
            }
        } catch {
            [ordered]@{ port = $workerPort; status = 'READ_FAILED'; error_type = $_.Exception.GetType().Name }
        }
    }
}

function Read-PaperReservations {
    @'
import json
import os
from pathlib import Path
import sqlite3

paths = {
    "original": Path(os.environ["TEMP"]) / "india-synthetic-paper-100k-20261204-104651" / "paper-experimental.db",
    "evaluation": Path("outputs/india-multi-strategy-evaluation.db"),
}
result = {}
for account, path in paths.items():
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3) as db:
            result[account] = db.execute("SELECT count(*) FROM execution_reservations").fetchone()[0]
    except sqlite3.Error:
        result[account] = "UNVERIFIED"
print(json.dumps(result))
'@ | & .\.venv-dev\Scripts\python.exe - | ConvertFrom-Json
}

$report = [ordered]@{
    session = $Session
    status = 'RUNNING'
    restart = 'PENDING_GUARDED_PREFLIGHT'
    started_at = $indiaNow.ToString('s') + '+05:30'
    before = @(Read-PaperStatus)
    reservations_before = Read-PaperReservations
    market_close_audit_present = Test-Path -LiteralPath (Join-Path $output "eod-$Session.json")
    audit_schedule = Get-ScheduledTaskInfo -TaskName IndiaMarketOpportunityAudit |
        Select-Object LastRunTime, LastTaskResult, NextRunTime
}
function Write-Result {
    $report | ConvertTo-Json -Depth 7 | Set-Content -LiteralPath "$base.tmp" -Encoding UTF8
    Move-Item -LiteralPath "$base.tmp" -Destination "$base.json" -Force
}
Write-Result
try {
    $unsafe = @($report.before | Where-Object {
        $_.mode -ne 'PAPER' -or $_.position_count -ne 0 -or $_.open_order_count -ne 0 -or
        $_.recovery_halted -ne $false -or $_.protection -ne 'HEALTHY' -or -not $_.recovery_complete
    })
    if ($unsafe.Count -or (-not $Port -and $report.reservations_before.original -ne 0) -or
        $report.reservations_before.evaluation -ne 0 -or -not $report.market_close_audit_present) {
        $report.status = 'PREFLIGHT_BLOCKED'
        $report.restart = 'NOT_ATTEMPTED'
        Write-Result
        exit 1
    }
    $test = Start-Process -FilePath '.\.venv-dev\Scripts\python.exe' -WindowStyle Hidden -Wait -PassThru `
        -ArgumentList '-m','pytest','-p','no:faulthandler','-q','tests/test_paper_end_to_end.py' `
        -RedirectStandardOutput "$base.stdout" -RedirectStandardError "$base.stderr"
    $report.end_to_end_exit_code = $test.ExitCode
    if ($test.ExitCode -eq 0) {
        $report.status = 'REGRESSION_PASSED'
        Write-Result
        $restartArgs = @('-m','scripts.india_paper_worker_profiles','restart-after-close','--session',$Session)
        if ($Port) { $restartArgs += @('--port', [string]$Port) }
        $restart = Start-Process -FilePath '.\.venv-dev\Scripts\python.exe' -WindowStyle Hidden -Wait -PassThru `
            -ArgumentList $restartArgs `
            -RedirectStandardOutput "$base.restart.stdout" -RedirectStandardError "$base.restart.stderr"
        $report.restart_exit_code = $restart.ExitCode
        $report.restart = if ($restart.ExitCode -eq 0) { 'COMPLETE' } else { 'BLOCKED_OR_FAILED' }
        $report.status = if ($restart.ExitCode -eq 0) { 'COMPLETE' } else { 'RESTART_BLOCKED_OR_FAILED' }
    } else {
        $report.restart = 'NOT_ATTEMPTED'
        $report.status = 'REGRESSION_FAILED'
    }
    $report.after = @(Read-PaperStatus)
    $report.reservations_after = Read-PaperReservations
    $report.completed_at = (Get-Date).ToString('o')
    Write-Result
    if ($report.status -ne 'COMPLETE') { exit 1 }
    exit 0
} finally {
    Remove-Variable headers -ErrorAction SilentlyContinue
}

