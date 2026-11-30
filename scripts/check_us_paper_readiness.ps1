param(
    [string]$TokenFile = 'secrets/local_dashboard.secret'
)

$ErrorActionPreference = 'Stop'
$token = (Get-Content -Raw -LiteralPath $TokenFile).Trim()
if (-not $token) { throw 'The local API token file is empty.' }
$headers = @{ Authorization = "Bearer $token" }
$base = 'http://127.0.0.1:8000'

function Get-Status([string]$Path) {
    Invoke-RestMethod -Method Get -Uri "$base$Path" -Headers $headers -TimeoutSec 15
}

$health = Get-Status '/health'
$loop = Get-Status '/paper/loop'
$diagnostics = Get-Status '/paper/diagnostics'
$portfolio = Get-Status '/portfolio'
$lab = Get-Status '/strategy-lab/proposals'
if ($health.trading_mode -ne 'PAPER' -or $portfolio.trading_mode -ne 'PAPER' -or
    $loop.market -ne 'US' -or $portfolio.base_currency -ne 'USD') {
    throw 'The local worker did not identify as a US USD paper account.'
}

[ordered]@{
    app_status = $health.status
    readiness = $health.paper_readiness
    market_data = $health.execution_data_status
    quota_and_capacity = $loop.monitoring_capacity
    ai_configured = $health.ai_research_configured
    ai_inference = $health.checks.ai_inference
    entry_pause_reason = $loop.entry_pause_reason
    worker = $loop.state
    latest_research = $loop.research
    protective_monitor = $loop.protective_monitor
    paper_account = $portfolio
    selection_mode = $diagnostics.selection_mode
    latest_cycle = $diagnostics
    strategy_lab = @($lab.proposals | Select-Object proposal_id, executable, eligibility)
} | ConvertTo-Json -Depth 15
