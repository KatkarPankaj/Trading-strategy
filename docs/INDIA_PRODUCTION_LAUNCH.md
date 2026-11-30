# India NSE LIVE_MANUAL launch

**Release status: NO-GO.** Keep the application paused and both live flags false. The production release gates remain active. This runbook starts at the repository root in PowerShell. Use a dedicated India process and database pair. See the [readiness tracker](ZERODHA_LIVE_READINESS.md) for the current gates.

**December 1 decision.** The explicit `INDIA_LOCAL_PRODUCTION=true` profile passed isolated production-factory startup, process exclusion and restart. The software release gates remain closed for real orders. The first-day profile requires separate approval and can legitimately produce no trade.

**Operator sequence.** Prepare the private configuration, back up existing files, and migrate the primary store. After separate authorization, renew the production token and run the GET-only probe. Run the sandbox LIMIT check in its own shell after separate sandbox authorization. Then start the paused India API and dashboard and inspect account reconciliation, WebSocket freshness and readiness. Keep the pilot activation and manual approval blocks unused while the release decision is NO-GO. The emergency and shutdown blocks apply to a managed instance with known broker state.

## Offline validation

```powershell
$python = '.\.venv-dev\Scripts\python.exe'
& $python -m pytest -q -rs -s tests/test_india_factory_acceptance.py
& $python -m pytest -q -rs tests/test_india_live_execution.py tests/test_india_live_monitor.py tests/test_india_live_controls.py tests/test_india_live_ledger.py tests/test_kite_broker.py tests/test_kite_stream.py tests/test_kite_client_token_expiry.py
& $python -m pytest -q -rs
& $python scripts/india_pilot_economics.py
```

## Operator configuration

Copy `config/india-production.env.example` to an operator-owned directory outside the repository. Keep both database files on the same machine on local fixed storage, outside cloud sync and network shares. Restrict directory and file access to the operator and runtime service identity. The profile requires separate SQLite research and execution files, an explicit primary migration, one API process, WAL, FULL synchronous writes, foreign keys and exclusive worker leases. Generate the operator bearer token locally and use the token file in the API and dashboard. Store the Kite key, API secret, interactive token and metadata in the protected directory. Confirm the standard resident retail tariff and permissions for CNC cash trading, WebSocket data, retention and external AI use. Register the exact redirect URL and fixed production egress IP with Zerodha. Set verification flags only after collecting evidence. [Kite authentication](https://kite.trade/docs/connect/v3/user/)

Review the Nifty 50 list, the NSE segment of the Kite equity instrument master, sector classifications and dated, security-specific continuous-session cutoffs. Retain the source and review date for each. Pin the required hashes in the private template. The production data feed and AI configuration must match the operator's licenses. [Kite instruments and quotes](https://kite.trade/docs/connect/v3/market-quotes/)

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath 'C:\private\india\nifty50.csv'
Get-FileHash -Algorithm SHA256 -LiteralPath 'C:\private\india\kite-instruments.csv'
Get-FileHash -Algorithm SHA256 -LiteralPath 'C:\private\india\reviewed-cutoffs.json'
$env:PYTHONPATH = 'src'
function Import-IndiaEnvironment([string]$Path) {
    Get-Content -LiteralPath $Path -ErrorAction Stop | ForEach-Object {
        if ($_ -match '^([A-Z][A-Z0-9_]*)=(.*)$') {
            [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
        }
    }
}
Import-IndiaEnvironment 'C:\private\india\india.env'
```

## Database preparation before broker login

With the dedicated instance stopped and flat, back up each existing file using the commands under **Abort, recovery and backup**. For a new installation the backup loop skips missing files. Migrate the primary database with the supported command. The execution ledger initializes its separate schema at first API startup.

```powershell
& $python -m stockmarket.ops migrate
if ($LASTEXITCODE -ne 0) { throw 'India research schema preparation failed' }
& $python -m stockmarket.ops status
if ($LASTEXITCODE -ne 0) { throw 'India research schema status failed' }
```

The template uses placeholder paths and starts with the Kite adapter off. Confirm that ports 8001 and 8501 are free before starting anything. Keep the protection worker running alongside the API with one Uvicorn worker. Keep the dashboard in a separate loopback-only process. If protected exposure exists, plan service continuity and operator coverage before any restart.

## Separately authorized connectivity tests

Run daily login from the dedicated India shell. Sign in interactively with Kite and use the redirect result when prompted. Store the renewed access token and metadata in the configured protected location. A login does not establish trading readiness.

```powershell
& $python scripts/kite_login.py --environment production
$symbol = Read-Host 'Enter one reviewed NSE cash symbol'
& $python scripts/check_kite_production_readonly.py --symbol $symbol --authorize-production-read
```

The GET-only connectivity script checks profile, funds, positions, holdings, orders, trades and quote freshness. It uses disposable usage accounting and checks response shapes. During a separately authorized paused API session, compare the actual account using the supported reconciliation route below. Starting the Kite adapter authenticates and subscribes. For a strictly read-only API session, use an isolated ledger with **zero managed exposure**, both live flags false and `INDIA_LIVE_ENTRIES_PAUSED=true`. An operational ledger with exposure may activate protective management.

```powershell
# Run only after broker startup and streaming have been authorized.
$env:KITE_BROKER_ENABLED = 'true'
$env:LIVE_TRADING_ENABLED = 'false'
$env:LIVE_AUTO_ENABLED = 'false'
$env:INDIA_LIVE_ENTRIES_PAUSED = 'true'
& $python -m uvicorn stockmarket.api.bootstrap:create_app_from_env --factory --host 127.0.0.1 --port 8001 --workers 1
```

In a second shell, set the operator token path, then inspect the worker and reconciliation. `ready` is expected to be false while paused. Inside the reviewed session, check that the freshness blocker is absent and that account reconciliation reports `MATCHED`.

```powershell
$india = 'http://127.0.0.1:8001'
$operatorToken = (Get-Content -Raw -LiteralPath 'C:\private\india\operator-api-token.txt').Trim()
$headers = @{ Authorization = "Bearer $operatorToken" }
Invoke-RestMethod -Uri "$india/india/live/readiness" -Headers $headers
Invoke-RestMethod -Uri "$india/india/live/reconciliation/run" -Method Post -Headers $headers
Invoke-RestMethod -Uri "$india/india/live/execution-history" -Headers $headers
```

Start the dashboard in a separate shell using the same token file. Verify the India market points to port 8001.

```powershell
$env:PYTHONPATH = 'src'
$env:API_BASE_URL_IN = 'http://127.0.0.1:8001'
$env:API_TOKEN_FILE = 'C:\private\india\operator-api-token.txt'
& '.\.venv-dev\Scripts\python.exe' -m streamlit run dashboard_app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true
```

Run sandbox acceptance in a separate process with separately obtained sandbox credentials and instrument data. The script checks for the shared sandbox key and refuses to run while either live flag is true.

```powershell
$env:PYTHONPATH = 'src'
$python = '.\.venv-dev\Scripts\python.exe'
$env:KITE_ENVIRONMENT = 'sandbox'
$env:KITE_SANDBOX_TESTING_ENABLED = 'true'
$env:LIVE_TRADING_ENABLED = 'false'
$env:LIVE_AUTO_ENABLED = 'false'
$env:KITE_API_KEY_FILE = 'C:\private\india-sandbox\kite-api-key.txt'
$env:KITE_ACCESS_TOKEN_FILE = 'C:\private\india-sandbox\kite-access-token.txt'
$env:INDIA_KITE_INSTRUMENT_MASTER_FILE = 'C:\private\india-sandbox\reviewed-instruments.csv'
$env:INDIA_KITE_INSTRUMENT_MASTER_SHA256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $env:INDIA_KITE_INSTRUMENT_MASTER_FILE).Hash
$symbol = Read-Host 'Enter a reviewed sandbox NSE symbol'
$limit = Read-Host 'Enter a reviewed sandbox limit price on the instrument tick'
& $python scripts/check_kite_sandbox_limit.py --symbol $symbol --limit-price $limit --authorize-sandbox-order
```

## Later supervised production pilot

This is an activation procedure for use only after offline release gates go green, the authorized broker checks pass, and the operator explicitly approves the pilot. The current build still refuses resume. Schedule the start during the reviewed session well before the flattening window. Verify that the account is dedicated to the pilot or that ownership is unambiguous. Keep the independent Kite terminal open. Copy `config/india-first-day.env.example` to `C:\private\india\first-day.env` and select it only with explicit approval. The overlay caps a position at ₹1,000, limits entries and concurrent positions to one, and applies a ₹100 daily and ₹500 cumulative loss limit. It leaves the default strategy intact. If the delivery stress estimate leaves insufficient profit, record a no-trade session. The fresh execution ledger starts paused and requires audited resume. On a reused ledger verify persisted pause in the existing API session before restarting the pilot.

In the dedicated API shell, after the release and broker gates have cleared:

```powershell
if ((Read-Host 'Type AUTHORIZED INDIA PILOT after all sign-offs') -cne 'AUTHORIZED INDIA PILOT') {
    throw 'Pilot activation cancelled'
}
Import-IndiaEnvironment 'C:\private\india\first-day.env'
$env:KITE_BROKER_ENABLED = 'true'
$env:LIVE_TRADING_ENABLED = 'true'
$env:LIVE_AUTO_ENABLED = 'false'
$env:INDIA_LIVE_ENTRIES_PAUSED = 'false'
& $python -m uvicorn stockmarket.api.bootstrap:create_app_from_env --factory --host 127.0.0.1 --port 8001 --workers 1
```

From the operator shell, confirm the durable pause before resuming:

```powershell
$before = Invoke-RestMethod -Uri "$india/india/live/readiness" -Headers $headers
if (-not $before.entries_paused) { throw 'Persisted pause not confirmed. Pause immediately and investigate.' }
$decision = @{ operator = 'india-operator'; note = 'Authorized first supervised pilot' } | ConvertTo-Json
Invoke-RestMethod -Uri "$india/india/live/control/resume" -Method Post -Headers $headers -ContentType 'application/json' -Body $decision
Invoke-RestMethod -Uri "$india/india/live/candidates/shortlist" -Method Post -Headers $headers
Invoke-RestMethod -Uri "$india/india/live/approvals?status=PENDING" -Headers $headers
# Review one approval ID, symbol, size, stop, target, expected charges and cutoff before running the next command.
$approvalId = Read-Host 'Enter the reviewed approval ID'
Invoke-RestMethod -Uri "$india/india/live/approvals/$approvalId/approve" -Method Post -Headers $headers -ContentType 'application/json' -Body $decision
```

Pause new entries immediately after submitting the single approval. Verify the broker acknowledgement and tag, fill quantities and prices, protective stop quantity and price, fresh quotes, absence of competing sells, and the final exit before the reviewed cutoff. Compare the flat ledger against the broker. Record provisional costs separately. Verify final charges against the contract note and the DP debit, if any, against the funds statement. Review gross and net P&L before considering another entry.

## Abort, recovery and backup

Abort for denied authorization, stale ticks, broker/ledger mismatch, ambiguous order acknowledgement, insufficient capacity, missing protection, or an exit that cannot be confirmed before cutoff. Pause first and confirm it through readiness. Use cancellation and emergency exit only with supervision. Review the broker order book by order ID and tag independently before placing a manual recovery order. An unresolved or partial sell can still fill. Confirm cancellation or terminal status and the broker's current sellable quantity before placing another sell. Exit only provably managed shares. Escalate ownership ambiguity to Zerodha and retain the incident, fills and position evidence.

```powershell
$abort = @{ operator = 'india-operator'; note = 'Pause for investigation' } | ConvertTo-Json
Invoke-RestMethod -Uri "$india/india/live/control/pause" -Method Post -Headers $headers -ContentType 'application/json' -Body $abort
Invoke-RestMethod -Uri "$india/india/live/control/cancel-pending-entries" -Method Post -Headers $headers -ContentType 'application/json' -Body $abort
# Only when explicitly authorized to exit all verified managed exposure.
Invoke-RestMethod -Uri "$india/india/live/control/emergency-exit" -Method Post -Headers $headers -ContentType 'application/json' -Body $abort
Invoke-RestMethod -Uri "$india/india/live/execution-history" -Headers $headers
```

Leave the protection worker up while positions, stops, working orders or unknown outcomes remain. Once flat and reconciled, stop the dedicated API and dashboard with Ctrl+C in their respective terminals. Keep live flags off and the latch paused. During a reviewed flat maintenance window, back up the research database and execution ledger into a private timestamped folder. Restore into new isolated files and verify schema, approval audit and reconciliation before considering a controlled cutover.

```powershell
$backup = Join-Path 'C:\private\india\backups' (Get-Date -Format 'yyyyMMdd-HHmmss')
New-Item -ItemType Directory -Path $backup -ErrorAction Stop | Out-Null
$copySqlite = @'
import sqlite3
import sys
from pathlib import Path

source_uri = Path(sys.argv[1]).resolve().as_uri() + '?mode=ro'
with sqlite3.connect(source_uri, uri=True) as source, sqlite3.connect(sys.argv[2]) as backup:
    source.backup(backup)
    if backup.execute('PRAGMA integrity_check').fetchone() != ('ok',):
        raise RuntimeError('SQLite backup failed integrity check')
'@
foreach ($name in 'india-research.db', 'india-execution.db') {
    $source = Join-Path 'C:\private\india' $name
    if (Test-Path -LiteralPath $source -PathType Leaf) {
        $copySqlite | & $python - $source (Join-Path $backup $name)
        if ($LASTEXITCODE -ne 0) { throw 'India database backup failed' }
    }
}
```
