param(
    [ValidateSet('Api', 'Dashboard', 'RealApi', 'RealDashboard', 'Observer', 'HeartbeatCheck', 'ProviderProbe')]
    [string]$Service = 'Api',
    [switch]$Check,
    [switch]$AiLed
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$root = (Get-Location).Path
if ($AiLed -and $Service -notin 'RealApi','RealDashboard') {
    throw 'AI-led mode requires the actual-market US profile.'
}
$port = switch ($Service) {
    'Api' { 8000 }
    'Dashboard' { 8503 }
    'RealApi' { if ($AiLed) { 8008 } else { 8005 } }
    'RealDashboard' { if ($AiLed) { 8508 } else { 8505 } }
}
if ($port -and -not $Check -and (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
    throw "Port $port already has a listener."
}
$python = (Resolve-Path -LiteralPath '.venv-dev/Scripts/python.exe').Path
$env:PYTHONPATH = 'src;.'
if ($Service -eq 'ProviderProbe') {
    $env:TWELVEDATA_API_KEY_FILE = (Resolve-Path -LiteralPath 'secrets/twelvedata_api_key.txt').Path
    & $python -m scripts.prepare_twelvedata_quota --market US --quote-report 'outputs/us-synthetic-parity-2026-12-02/twelvedata-open-check-2026-12-10.json'
    exit $LASTEXITCODE
}
$env:API_TOKEN_FILE = (Resolve-Path -LiteralPath 'secrets/local_dashboard.secret').Path
if ($Service -in 'Dashboard','RealDashboard') {
    $env:API_BASE_URL = if ($Service -eq 'RealDashboard') { 'http://127.0.0.1:8005' } else { 'http://127.0.0.1:8000' }
    if ($Service -eq 'RealDashboard') {
        $env:US_DASHBOARD_LEDGER = Join-Path $root 'outputs/us-real-market-paper/twelvedata-paper.db'
    }
    if ($AiLed) {
        $env:API_BASE_URL = 'http://127.0.0.1:8008'
        $env:US_DASHBOARD_LEDGER = Join-Path $root 'outputs/us-ai-watch-iex/paper.db'
    }
    $env:API_BASE_URL_US = $env:API_BASE_URL
    $env:US_PAPER_AUDIT_DIR = if ($Service -eq 'RealDashboard') {
        Join-Path $root 'outputs/us-real-market-paper/market-audit'
    } else { Join-Path $root 'outputs/us-synthetic-parity-2026-12-02/market-audit' }
    Remove-Item Env:API_BASE_URL_IN -ErrorAction SilentlyContinue
    & $python -m streamlit run dashboard_app.py --server.address 127.0.0.1 --server.port $port --server.headless true
    exit $LASTEXITCODE
}

$tasks = (Get-Content -LiteralPath '.vscode/tasks.json' -Raw | ConvertFrom-Json).tasks
$source = $tasks | Where-Object label -eq 'Start existing US paper account (no universe import)'
foreach ($setting in $source.options.env.PSObject.Properties) {
    if ($setting.Name -notmatch '^(TWELVEDATA_|NEWS_PROVIDER|FINNHUB_)') {
        [Environment]::SetEnvironmentVariable($setting.Name, [string]$setting.Value, 'Process')
    }
}
foreach ($name in @('TWELVEDATA_API_KEY','TWELVEDATA_API_KEY_FILE','AI_API_KEY','FINNHUB_API_KEY')) {
    [Environment]::SetEnvironmentVariable($name, $null, 'Process')
}
$database = Resolve-Path -LiteralPath 'outputs/us-synthetic-parity-2026-12-02/us-synthetic-paper.db'
$profile = @{
    APP_ENV='development'; TRADING_MODE='paper'; ENABLE_LIVE_TRADING='false'
    LIVE_TRADING_ENABLED='false'; LIVE_AUTO_ENABLED='false'; KITE_BROKER_ENABLED='false'
    PERSONAL_RESEARCH='false'; INSTRUMENT_BOOTSTRAP='none'; INSTRUMENT_MASTER_FILE=''
    MARKETS='US'; BASE_CURRENCY='USD'; DATA_PROVIDER='mock'; US_SYNTHETIC_PAPER='true'
    US_PAPER_MULTI_STRATEGY='true'; NEWS_PROVIDER=''
    DATABASE_URL=('sqlite:///' + $database.Path.Replace('\','/')); PAPER_STARTING_CASH='100000'
    ENTRY_WINDOW_START='09:45'; ENTRY_WINDOW_END='15:30'; KILL_SWITCH_AUTO='true'
    AI_BASE_URL='https://api.openai.com/v1'; AI_MODEL='gpt-4.1-mini'
    AI_API_KEY_FILE=(Join-Path $root 'secrets/New_apikEY'); AI_CONTEXT_WINDOW_TOKENS='32768'
    AI_TIMEOUT_SECONDS='30'; AI_MAX_RETRIES='0'; AI_MAX_OUTPUT_TOKENS='2048'; AI_TOKEN_BUDGET='150000'
    PAPER_AUTO_LOOP='true'; PAPER_AUTO_LOOP_MARKET='US'; PAPER_AUTO_LOOP_INTERVAL_MINUTES='15'
    PAPER_AUTO_LOOP_TOP_N='25'; PAPER_MONITOR_INTERVAL_SECONDS='60'; PAPER_EOD_FLATTEN_MINUTES='10'
    PAPER_EXPLORATORY_AUTO_ENTRIES='true'; PAPER_DISCOVERY_ENABLED='true'
    PAPER_DISCOVERY_HOLD_MINUTES='30'; AUTOMATIC_EVIDENCE_MAX_AGE_DAYS='90'
}
foreach ($setting in $profile.GetEnumerator()) {
    [Environment]::SetEnvironmentVariable($setting.Key, $setting.Value, 'Process')
}
if ($Service -in 'Observer','HeartbeatCheck') {
    $zone = [TimeZoneInfo]::FindSystemTimeZoneById('Eastern Standard Time')
    $session = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $zone).ToString('yyyy-MM-dd')
    $archive = Join-Path (Split-Path -Parent $database.Path) "us-ai-trade-review-$session.jsonl"
    if ($Service -eq 'HeartbeatCheck') {
        $heartbeat = [IO.Path]::ChangeExtension($archive, '.heartbeat.json')
        $status = 'MISSED_STARTUP'
        if (Test-Path -LiteralPath $heartbeat) {
            try {
                $data = Get-Content -LiteralPath $heartbeat -Raw | ConvertFrom-Json
                $stamp = [DateTimeOffset]::Parse($data.at)
                $process = Get-Process -Id $data.pid -ErrorAction SilentlyContinue
                $instant = [TimeZoneInfo]::ConvertTime($stamp, $zone)
                if ($data.market -eq 'US' -and $data.session -eq $session -and $data.status -eq 'READY' -and
                        $data.mode -eq 'SYNTHETIC_SHADOW' -and $instant.TimeOfDay -lt [TimeSpan]::FromHours(9.5) -and
                        $process -and $process.ProcessName -eq 'python' -and
                        $process.StartTime.ToUniversalTime() -le $stamp.UtcDateTime) {
                    $status = 'READY'
                }
            } catch { $status = 'INVALID_HEARTBEAT' }
        }
        $json = @{session=$session; status=$status; checked_at=[DateTimeOffset]::Now.ToString('o')} | ConvertTo-Json -Compress
        Write-Output $json
        if ($Check) { exit 0 }
        $json | Set-Content -LiteralPath ([IO.Path]::ChangeExtension($archive,'.startup-status.json')) -Encoding utf8
        if ($status -ne 'READY') {
            $notify=Get-Command msg.exe -ErrorAction SilentlyContinue
            if ($notify) { & $notify.Source $env:USERNAME /TIME:25 "US synthetic paper observer missed its pre-open heartbeat." }
            exit 1
        }
        exit 0
    }
    $audit = Join-Path (Split-Path -Parent $database.Path) 'market-audit'
    $argsObserver = @('-m','scripts.india_trade_review_shadow',$database.Path,$archive,
                      '--session',$session,'--market','US','--watch','--discover','--limit','25',
                      '--audit-dir',$audit,'--comparison',
                      (Join-Path $audit "comparison-$session.json"))
    if ($Check) { $argsObserver += '--check' }
    & $python @argsObserver
    exit $LASTEXITCODE
}
if ($Service -in 'Api','RealApi') {
    $env:PAPER_SHORTLIST_PROVIDER = 'codex_subscription'
    $env:PAPER_CODEX_TIMEOUT_SECONDS = '240'
    foreach ($name in @('AI_API_KEY', 'AI_API_KEY_FILE', 'OPENAI_API_KEY', 'CODEX_API_KEY')) {
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    $env:US_REAL_MARKET_PAPER = 'false'
    if ($Service -eq 'RealApi') {
        $env:US_REAL_MARKET_PAPER = 'true'
        $env:US_SYNTHETIC_PAPER = 'false'
        $env:DATA_PROVIDER = 'twelvedata'
        $env:AUTO_MIGRATE = 'true'
        $env:INSTRUMENT_MASTER_FILE = 'config/instruments_us_paper.json'
        $env:SCANNER_UNIVERSES = '[{"universe_id":"US_REAL_PILOT","name":"US actual-price pilot","markets":["US"],"asset_classes":["EQUITY"],"instrument_ids":["XNAS:AAPL"]}]'
        $env:PAPER_AUTO_LOOP_UNIVERSE = 'US_REAL_PILOT'
        $env:PAPER_AUTO_LOOP_TOP_N = '1'
        if (-not $AiLed) {
            $env:TWELVEDATA_API_KEY_FILE = (Resolve-Path -LiteralPath 'secrets/twelvedata_api_key.txt').Path
            $allocation = & $python scripts/prepare_twelvedata_quota.py --market US --emit-env
            if ($LASTEXITCODE -ne 0) { throw 'Twelve Data quota preflight failed' }
            foreach ($setting in $allocation) {
                $pair = $setting -split '=',2
                if ($pair.Length -ne 2 -or $pair[0] -notmatch '^TWELVEDATA_[A-Z0-9_]+$') {
                    throw 'Invalid Twelve Data quota setting'
                }
                [Environment]::SetEnvironmentVariable($pair[0],$pair[1],'Process')
            }
        }
        $ledger = Join-Path $root 'outputs/us-real-market-paper/twelvedata-paper.db'
        if ($AiLed) {
            $env:AI_LED_PAPER = 'true'
            $env:US_AI_WATCH = 'true'
            $env:DATA_PROVIDER = 'alpaca'
            $env:ALPACA_DATA_FEED = 'iex'
            $env:ALPACA_CREDENTIALS_FILE = (Resolve-Path -LiteralPath 'secrets/alpaca').Path
            $env:SCANNER_UNIVERSES = '[{"universe_id":"US_ALL","name":"US AI Watch equities","markets":["US"],"asset_classes":["EQUITY"]}]'
            $env:PAPER_AUTO_LOOP_UNIVERSE = 'US_ALL'
            $env:PAPER_AUTO_LOOP_TOP_N = '25'
            $env:PAPER_MONITOR_INTERVAL_SECONDS = '5'
            $ledger = Join-Path $root 'outputs/us-ai-watch-iex/paper.db'
        }
        if (-not $Check) { New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ledger) | Out-Null }
        $env:DATABASE_URL = 'sqlite:///' + $ledger.Replace('\','/')
    }
    if ($Check) {
        @'
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
from tempfile import TemporaryDirectory
from stockmarket.api.bootstrap import build_context
from stockmarket.core.settings import load_settings

login = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, timeout=10)
assert login.returncode == 0 and "Logged in using ChatGPT" in login.stdout + login.stderr
print("US launcher verified ChatGPT authentication via", shutil.which("codex"))
with TemporaryDirectory(prefix="us-paper-preflight-") as root:
    source = Path(os.environ["DATABASE_URL"].removeprefix("sqlite:///")).resolve()
    clone = Path(root, "paper.db")
    if source.exists():
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(clone)) as dst:
                src.backup(dst)
    env = dict(os.environ, DATABASE_URL="sqlite:///" + clone.as_posix())
    ctx = build_context(load_settings(env), env)
    try:
        assert ctx.mode == "PAPER" and ctx.live is None
        assert ctx.paper_loop.settings.market == "US"
        assert ctx.paper_loop.settings.interval_minutes == 15
        assert ctx.autonomous_research.codex_shortlist is not None
        assert ctx.autonomous_research.codex_shortlist.timeout_seconds == 240
        assert ctx.candidate_assessment.analyst.provider_name == "none"
        if os.environ.get("AI_LED_PAPER") == "true":
            assert {"ai_plan", "orb_vwap", "us_momentum", "us_trend_pullback", "us_range_reversion"} <= set(
                ctx.signal_generation.strategies)
        else:
            assert len(ctx.signal_generation.strategies) >= 4
        if os.environ.get("US_REAL_MARKET_PAPER") == "true":
            assert ctx.monitoring_capacity is not None
            assert not ctx.autonomous_research.codex_shortlist.use_paper_learning
        print("US cloned ledger preflight passed")
    finally:
        ctx.market_data.close()
        if ctx.worker_lease:
            ctx.worker_lease.close()
        ctx.store.db.close()
'@ | & $python -
        exit $LASTEXITCODE
    }
}
& $python -m uvicorn stockmarket.api.bootstrap:create_app_from_env --factory --host 127.0.0.1 --port $port --workers 1
exit $LASTEXITCODE
