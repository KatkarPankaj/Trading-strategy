param(
    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')]
    [string]$Session,
    [switch]$Check,
    [switch]$HeartbeatCheck
)

$ErrorActionPreference = 'Stop'
$india = [TimeZoneInfo]::FindSystemTimeZoneById('India Standard Time')
$indiaNow = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $india)
if (-not $Session) {
    $Session = $indiaNow.ToString('yyyy-MM-dd')
}
if (-not $Check -and ($Session -ne $indiaNow.ToString('yyyy-MM-dd') -or
        $indiaNow.TimeOfDay -ge [TimeSpan]::FromHours(15.5))) {
    throw 'The prospective reviewer requires the current NSE session before close.'
}
$workspace = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $workspace
if ($HeartbeatCheck) {
    $heartbeat = "outputs/india-ai-trade-review-$Session.heartbeat.json"
    $earliest = [DateTimeOffset]::Parse("${Session}T09:12:00+05:30")
    $deadline = $earliest.AddMinutes(1)
    $status = 'MISSED_STARTUP'
    if (Test-Path -LiteralPath $heartbeat) {
        try {
            $record = Get-Content -LiteralPath $heartbeat -Raw | ConvertFrom-Json
            $stamp = [DateTimeOffset]::Parse($record.at)
            $process = Get-Process -Id $record.pid -ErrorAction SilentlyContinue
            if ($record.session -eq $Session -and $record.status -eq 'READY' -and
                    $record.mode -eq 'SYNTHETIC_SHADOW' -and $stamp -ge $earliest -and
                    $stamp -le $deadline -and $stamp -le [DateTimeOffset]::Now -and
                    $process -and $process.ProcessName -eq 'python' -and
                    $process.StartTime.ToUniversalTime() -le $stamp.UtcDateTime) {
                $status = 'READY'
            }
        } catch {
            $status = 'INVALID_HEARTBEAT'
        }
    }
    $summary = [ordered]@{session=$Session; status=$status; checked_at=[DateTimeOffset]::Now.ToString('o')}
    $json = $summary | ConvertTo-Json -Compress
    Write-Output $json
    if ($Check) { exit 0 }
    $json | Set-Content -LiteralPath "outputs/india-ai-trade-review-$Session.startup-status.json" -Encoding utf8
    if ($status -ne 'READY') {
        $notify=Get-Command msg.exe -ErrorAction SilentlyContinue
        if ($notify) { & $notify.Source $env:USERNAME /TIME:25 "India AI shadow observer missed its $Session 09:12 IST startup." }
        exit 1
    }
    exit 0
}
$env:PYTHONPATH = 'src;.'
$env:PYTHONIOENCODING = 'utf-8'
$env:AI_BASE_URL = 'https://api.openai.com/v1'
$env:AI_MODEL = 'gpt-4.1-mini'
$env:AI_API_KEY_FILE = (Resolve-Path -LiteralPath 'secrets/New_apikEY').Path
Remove-Item Env:AI_API_KEY -ErrorAction SilentlyContinue
$env:AI_CONTEXT_WINDOW_TOKENS = '128000'
$env:AI_TIMEOUT_SECONDS = '30'
$env:AI_MAX_RETRIES = '0'

$python = (Resolve-Path -LiteralPath '.venv-dev/Scripts/python.exe').Path
$observerArguments = @(
    '-m', 'scripts.india_trade_review_shadow',
    'outputs/india-multi-strategy-evaluation.db',
    "outputs/india-ai-trade-review-$Session.jsonl",
    '--session', $Session, '--watch', '--limit', '25', '--discover',
    '--comparison', "outputs/india-ai-shadow-comparison-$Session.json"
)
if ($Check) { $observerArguments += '--check' }
& $python @observerArguments
exit $LASTEXITCODE
