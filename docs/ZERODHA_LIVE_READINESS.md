# Zerodha NSE live-manual readiness

**Current decision: NO-GO.** India is the only development priority. Keep
`LIVE_TRADING_ENABLED=false`, `LIVE_AUTO_ENABLED=false`, and India entries
paused. This work uses disposable databases and fake transports. No authenticated
broker calls, orders, changes to operational balances, or service restarts were
performed. The working baseline was commit
`a3c22d601fa843fdd5b452afb3582e52b313f8c5`.

**Validation.** Focused India tests passed 87 cases in 5.63 seconds. The full
suite passed 897 tests in 236.53 seconds, with zero failures and five
disposable PostgreSQL skips. Compilation and the Git diff check passed.

## Current evidence

| Area | What the current implementation establishes |
|---|---|
| Protection reserve | Exhausted ordinary capacity pauses new entries and defers optional full reconciliation. The monitor can still check existing exposure. Durable episode and order IDs scope reserve use for position/holding verification, managed quotes and histories, trade reconciliation, cancellation, and price-only recovery. Account-wide reads are shared records used only within a managed recovery scope. Broker sellable-quantity checks prevent assigning same-symbol operator holdings to a managed exit. Total exhaustion records a protection-capacity emergency. |
| Event processing | Active order updates wake the independent worker. Order history is scheduled when REST fallback is due. Full optional reconciliation runs on the ordinary budget. The broker enforces reserve admission on each call. |
| Candidate watches | Authenticated India routes run the existing Nifty 50 session research, accept one operator watch per instrument per IST session from its current ranked shortlist, and allow rejection while waiting. The worker checks a fresh cached Kite quote against the operator trigger, then calls the existing deterministic signal and risk services before queueing a manual approval. State and evaluation time survive restart. Registration requires retention permission and a reviewed cutoff. The watch worker runs separately from protection. |
| Exit safety | A triggered stop may receive one price-only change if a separately reviewed slippage bound is configured. It requires current history, zero fills, a fresh quote within the bound, and matched broker ownership. The intent is persisted before the broker call. The default remains zero basis points, which disables repricing. Resting managed entries are selected for cancellation before their flattening window. A pending cancellation claim survives delayed OPEN updates. Per-episode position evaluation continues if another episode fails. |
| Existing controls | Prior daily login, authenticated resume gate, WebSocket quote provenance, and reviewed per-security cutoffs were preserved. The operational budget, risk settings, and live flags were left unchanged. |

Component and capacity tests do not constitute account acceptance. The
broker-level replay independently scripts order state and faults. It does not
stand up the production application factory, run AI or strategy logic, or
validate the trading outcome and accounting chain.

## Loaded-session request measurement

Reproduce the fake-transport measurement from the repository root:

```powershell
.\.venv-dev\Scripts\python.exe -m pytest -q -s tests/test_kite_broker.py -k provisional_budget_loaded_nse_adapter_replay
```

The replay used 375 simulated minutes, ten entries, a peak of three positions,
two partial fills per entry, ten protective stops, target and stop exits, three
reconnect boundaries, two accepted submissions whose replies timed out, and
scripted emergency exit recovery. It used the actual Kite adapter and persisted
request budget with a fake transport. The 15-minute reconciliation cadence was
a simulation input. **235 REST requests** were admitted, including **87**
protection requests and **148** ordinary requests.

| Method and endpoint | Category | Requests |
|---|---|---:|
| DELETE /orders/regular/{order_id} | protection | 7 |
| GET /orders | protection | 17 |
| GET /orders | reconciliation | 37 |
| GET /orders/{order_id} | protection | 16 |
| GET /portfolio/holdings | reconciliation | 25 |
| GET /portfolio/positions | reconciliation | 25 |
| GET /trades | protection | 30 |
| GET /trades | reconciliation | 25 |
| GET /user/margins/equity | account | 25 |
| GET /user/profile | account | 1 |
| POST /orders/regular | orders | 10 |
| POST /orders/regular | protection | 17 |

The provisional offline policy was 50,000 requests per rolling 30 days with
20% reserved. Ordinary admissions stop at 40,000 tracked requests and the
last 10,000 are reserved for essential operations. At 235 requests per session,
20 identical replays would use 4,700 requests. At the unchanged default
one-minute reconciliation interval, the same simple estimate adds 1,750 reads
per session. Twenty-two such sessions would exceed the ordinary admission
threshold even before research, burst failures or additional partial fills.
The provisional policy is a useful test candidate. Production approval should
follow a normal-factory replay and separate burst tests. The operational cap
stays at 300 requests per rolling 30 days.

Kite documents limits of one quote request per second, three historical
requests per second, and ten order placements or other endpoint calls per
second. Order limits include 400 per minute, 5,000 placements per day and 25
modifications per order. The application cap and reserve are local controls.
[Official Kite rate limits](https://kite.trade/docs/connect/v3/exceptions/#api-rate-limit)

## Current activation blockers

1. **Genuine application acceptance.** Run the production factory against mocked
   external dependencies with Nifty 50 shortlist, deterministic strategy,
   persistent watch trigger, risk, manual approval, broker fill, protection,
   tracked exit, confirmed charges, net P&L, dashboard and restart. Prove
   profitable, losing, rejected and no-trade cases. No case may rely on a
   pre-approved proposal or direct database manipulation.
2. **Recovery use cases.** Validate stop repricing against the account's
   supported stop behavior, prove bounded target timeout and protection
   restoration through partial fills and cancellation races, and prove
   emergency isolation across all exposed legs. Prove cancellation and actual
   flattening before each reviewed cutoff, and reconcile DAY-order expiry
   and prior-session ownership from authorized durable broker evidence.
3. **Capacity and operational consent.** Replay the actual worker with open
   positions, ambiguous fills, throttling, disconnects and overnight recovery.
   Approve the local cap, reserve, reconciliation interval and the stop
   slippage policy explicitly. The simulated configuration changes no deployed
   setting.
4. **Operator and broker prerequisites.** Set up the app and exact redirect,
   whitelist the fixed deployment egress IP, verify CNC, sell authorization and
   data/order entitlements, approve permitted data uses, pin reviewed Nifty
   constituents, Kite master and per-security NSE cutoff snapshots, and supply
   statement/contract note and historical ownership evidence. Separately
   authorize read-only production, demo sandbox and supervised production
   acceptance. Sandbox LIMIT success cannot verify live stop behavior.

## Preserved India pilot limits

| Control | Limit |
|---|---:|
| Capital allocation | INR 20,000 |
| Maximum entry investment | INR 5,000 |
| Concurrent positions | 3 |
| Daily entries | 10 |
| Daily loss threshold | INR 500 |
| Cumulative loss threshold | INR 500 |
| Maximum committed exposure | INR 15,000 |
| Cash reserve | INR 5,000 |

Only reviewed Nifty 50 NSE long cash equities and manual entry approval are
in scope. The limits block new entries and do not guarantee realized losses
during gaps.

## Operator commands

For India research only, the existing VS Code **Start Personal Research API**
task starts the local worker on port 8001. Keep the Kite broker factory
disabled and both live flags false. For an already-running worker:

```powershell
$indiaToken = (Get-Content -Raw -LiteralPath 'secrets/local_dashboard.secret').Trim()
Invoke-RestMethod -Method Get -Uri 'http://127.0.0.1:8001/health'
Invoke-RestMethod -Method Get -Uri 'http://127.0.0.1:8001/india/live/readiness' -Headers @{
    Authorization = "Bearer $indiaToken"
}
Remove-Variable indiaToken
```

For a later authorized India execution worker, these authenticated routes expose
the watch workflow. Candidate watching and research do not submit orders.

| Method and route | Operator action |
|---|---|
| POST /india/live/candidates/shortlist | Run or retrieve current Nifty 50 session research |
| POST /india/live/candidates/watches/{run_id}/{instrument_id} | Admit a ranked candidate using JSON containing trigger_price |
| GET /india/live/candidates/watches | Inspect persisted watch and approval outcomes |
| POST /india/live/candidates/watches/{run_id}/{instrument_id}/reject | Reject a watch awaiting a trigger using operator and note |

`INDIA_LIVE_STOP_REPRICE_MAX_BPS=0` is the default, and no deployment value
was changed. A future setting above zero requires an agreed loss/slippage
policy and acceptance of broker modification behavior. The code bounds it at
100 basis points and makes at most one price-only attempt per managed stop.

After separately authorizing authentication and the GET-only production probe:

```powershell
$env:PYTHONPATH = 'src'
$env:KITE_API_KEY_FILE = 'C:/private/kite/production-api-key.txt'
$env:KITE_API_SECRET_FILE = 'C:/private/kite/production-api-secret.txt'
$env:KITE_ACCESS_TOKEN_FILE = 'C:/private/kite/production-token.txt'
icacls 'C:/private/kite'
.\.venv-dev\Scripts\python.exe scripts\kite_login.py --environment production
$reviewedSymbol = Read-Host 'Reviewed NSE cash symbol'
.\.venv-dev\Scripts\python.exe scripts\check_kite_production_readonly.py --symbol $reviewedSymbol --authorize-production-read
Get-FileHash -Algorithm SHA256 -LiteralPath $env:INDIA_NIFTY50_CONSTITUENTS_FILE
Get-FileHash -Algorithm SHA256 -LiteralPath $env:INDIA_KITE_INSTRUMENT_MASTER_FILE
Get-FileHash -Algorithm SHA256 -LiteralPath $env:INDIA_NSE_CUTOFFS_FILE
```

Compare each digest with the independently reviewed value. The manifest
contains `valid_from`, `valid_through`, `source` and a map named
`continuous_close_ist` from all 50 broker symbols to continuous-close times.
Register the exact redirect and paste the short-lived request token into the
hidden local prompt. Use separate protected paths for production and demo keys,
secrets and daily tokens. Run sandbox only after separate authorization.

```powershell
$env:KITE_ENVIRONMENT = 'sandbox'
$env:KITE_SANDBOX_TESTING_ENABLED = 'true'
.\.venv-dev\Scripts\python.exe scripts\kite_login.py --environment sandbox
$reviewedSymbol = Read-Host 'Reviewed NSE demo symbol'
$reviewedLimit = Read-Host 'Reviewed demo LIMIT price'
.\.venv-dev\Scripts\python.exe scripts\check_kite_sandbox_limit.py --symbol $reviewedSymbol --limit-price $reviewedLimit --authorize-sandbox-order
```

[Authentication](https://kite.trade/docs/connect/v3/user/) ·
[Static IP](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip) ·
[Sandbox](https://kite.trade/docs/connect/v3/sandbox/)

When all blockers clear, separately authorize production startup and one
supervised acceptance. Verify live entitlements and budget, fresh stream and
matched ownership first. Review one real strategy candidate, manually approve
only if all gates pass, confirm the native protection on the filled quantity,
observe the exit before cutoff, then reconcile confirmed charges and verify
restart produces no duplicate. With ambiguous ownership or cancellation,
pause entries and have the supervising operator reconcile. There is currently
no approved live startup command.

## History

- Commit `a3c22d6` recorded 889 passing tests and five disposable PostgreSQL
  skips. Its idle replay measured 126 calls in 375 minutes and a separate
  three-order cache probe used zero REST requests. The idle measurement lacks
  loaded-position evidence and is superseded for capacity planning by the
  broker-level workload above.
- The previous 886-test baseline covered broker timestamp normalization,
  closed-episode fill replay, charge estimation and confirmation, and startup
  readiness gates. Its polling-based stress estimate was an upper scheduling
  envelope. It was not a measured request count.
- Commit `2a4f490` passed 885 tests with five PostgreSQL skips. It established
  offline mock approval, fill, protection, exit and dashboard history. Its
  injected risk-approved proposal remains component evidence. It has never
  established genuine factory acceptance or broker readiness.
