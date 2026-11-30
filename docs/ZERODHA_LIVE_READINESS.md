# Zerodha India trading readiness

**Decision: NO-GO for sandbox and all real execution modes.** Offline implementation and mock checks do not establish broker, market-data, regulatory or operational readiness. No Zerodha account was accessed, no broker endpoint or real order was used, and no operational database or running service was changed during this work. Safe defaults remain `INDIA_EXECUTION_MODE=PAPER`, `KITE_BROKER_ENABLED=false`, `LIVE_TRADING_ENABLED=false`, `LIVE_AUTO_ENABLED=false`, and `INDIA_LIVE_ENTRIES_PAUSED=true`.

## India-only implementation status - 30 November 2026

**India LIVE_MANUAL remains NO-GO.** The current development scope is NSE
cash equities through Kite. US and Germany code, settings, balances and services
are outside this work. Live flags remain off and the ledger remains paused.

**Validation.** The focused India suite passed 79 tests in 5.34 seconds. The
complete regression passed 889 tests, with 0 failures and 5 PostgreSQL skips,
in 239.27 seconds. Python compilation and the Git diff check passed.

### Changes and evidence

- The worker wakes when Kite publishes an order update. Active order monitoring
  uses the stream cache between scheduled REST passes. Full reconciliation and
  connection transitions admit REST fallback. Failed reconciliation attempts
  observe the configured interval. Terminal entries and booked terminal exit
  legs are excluded from scheduled history reads.
  The full-packet decoder reads the exchange timestamp at byte offset 60 and
  ignores quote modes without exchange timestamps for live readiness.
- An increased exit fill count fetches the broker trade book once per exit pass.
  The monitor compares against quantities booked in the episode ledger rather
  than treating broker status as a confirmed fill. A terminal partial
  cancellation stays terminal. Target cancellation confirmation uses
  authoritative history, and a delayed OPEN event cannot release a pending exit
  cancellation claim. Broker trade details remain the source of fill identity.
- POST /india/live/control/resume requires the API token, operator and reason.
  Readiness is checked under the admission lock and a successful resume would
  append an audit event. Environment and production blockers still veto it.
  Tests verify unauthorized and blocked requests leave the ledger paused.
- The adapter accepts a checksum-pinned per-symbol continuous-close manifest.
  Production admission rejects orders with missing or expired coverage, and
  blocks trading after the instrument-specific cutoff. Entry admission also
  reserves the configured flattening window plus five minutes. The monitor uses
  the earlier of the reviewed calendar close and security close for EOD exits,
  and flags residual exposure after cutoff or on the next day. This does not
  prove successful flattening, DAY-order expiry recovery, or historical ownership.
- Simulated 375 minutes at five-second monitor cycles with the actual worker,
  Kite adapter and decoded quote packets. With no exposure and a trial
  900-second reconciliation interval, the fake REST transport recorded **126
  calls**. This included one profile request and 25 five-call reconciliations.
  It made zero order-history calls and zero submissions. This measures the idle
  path only. A ten-entry, three-position replay under partial fills, timeouts
  and reconnects is pending. The default reconciliation interval and 300-call
  rolling local limit remain unchanged. At the unchanged 60-second interval,
  the same idle calculation is 1,876 calls before orders. A separate
  three-order synthetic update probe read all three cached partial-fill
  statuses with zero REST calls. It did not book the fills or place exits.
- Kite publishes 1 quote request per second, 3 historical requests per second,
  10 order placements and 10 other calls per second. Published order limits
  include 400 per minute and 5,000 per day, and 25 modifications per order.
  Treat these as ceilings and retain headroom for recovery. They do not approve
  a new local rolling budget. Source: https://www.kite.trade/docs/connect/v3/exceptions/

### Local India readiness check

Run the following only against the existing India worker. The command reads its
health and admission blockers. It does not start or restart the worker.

```powershell
$indiaToken = (Get-Content -Raw -LiteralPath 'secrets/local_dashboard.secret').Trim()
Invoke-RestMethod -Method Get -Uri 'http://127.0.0.1:8001/health'
Invoke-RestMethod -Method Get -Uri 'http://127.0.0.1:8001/india/live/readiness' -Headers @{
    Authorization = "Bearer $indiaToken"
}
Remove-Variable indiaToken
```

### Remaining approval blockers

1. Persistent WebSocket candidate watches and the factory-to-worker Nifty 50
   acceptance workflow for profitable, losing, rejected and no-trade scenarios.
   The existing injected-proposal mock is component evidence.
2. A reviewed, measured budget for the ten-entry, three-position workload.
   Explicit operator approval is needed before raising the local cap.
3. A bounded triggered-stop recovery policy, verified target-cancel and
   protection-restoration behavior across all partial-fill cases, and an
   emergency path that isolates failures to the affected episode.
4. Proven pre-close flattening including resting entries, expiry exceptions,
   cross-session restart and historical ownership reconciliation. An unmatched
   operator holding remains outside the managed exit path.
5. Operator-supplied manifest and official source review for the intended
   trading dates, account permissions and read-only production/sandbox evidence.

### India startup and activation sequence

1. For research-only operation, select **Start Personal Research API** in VS
   Code with India market selected and both live flags false. The task starts on
   port 8001. Verify http://127.0.0.1:8001/health and the authenticated India
   readiness endpoint before collecting data. Keep the Kite execution factory
   disabled.
2. Personally register the Kite developer app and exact redirect at the
   Developer Console. Store the API key, API secret and token in distinct
   protected files outside the repository. Register the fixed deployment egress
   IP and confirm CNC buy/sell, quote and stream entitlements, stop types, and
   data licensing. Do not send secrets through chat or command arguments.
3. Verify the Nifty 50 constituents and Kite instrument master SHA-256 values
   using the commands in the next section. Prepare an independently reviewed
   cutoff manifest with valid_from, valid_through, source and
   continuous_close_ist. The last field maps each of the 50 canonical Kite
   symbols to its continuous close in HH:MM IST. Periods must not straddle an
   effective-date change in the exchange rules. Provide the path and digest as
   INDIA_NSE_CUTOFFS_FILE and INDIA_NSE_CUTOFFS_SHA256. Retain the supporting NSE
   circular evidence. Do not infer membership from an index name alone.
4. After separately authorizing connectivity, use the interactive login and
   GET-only production probe below. Re-authenticate when the daily token expires.
   Exercise the sandbox LIMIT probe with dedicated demo files and separate
   authorization. Sandbox cannot validate native stop-limit protection.
5. Before supervised acceptance, approve the measured local budget, order
   recovery and EOD policy, ownership/restart evidence and full mock acceptance.
   Separately authorize a production acceptance session. No live startup
   command applies while the activation gates above remain open.

### Supervised acceptance sequence after separate authorization

1. Schedule a reviewed NSE continuous-trading window with time to flatten
   before the earliest selected cutoff. Record the approved budget and
   protective reserve, the permitted account, the date and mapped symbol.
2. Confirm the daily token with the GET-only probe. Verify managed and
   unrelated holdings, positions, open orders and broker funds before
   admitting any entry. Resolve unexpected activity with the operator first.
3. Start the isolated India worker only under a separate startup approval.
   Confirm authenticated health, per-symbol exchange-timestamped quotes,
   recent matched reconciliation, protection capacity and the expected risk
   limits. Leave automatic entry disabled.
4. When readiness passes in a later build, use the authenticated resume
   control and review the evidence for one pending candidate. If no candidate
   passes the deterministic gates, record a no-trade session. Otherwise
   provide one explicit manual approval within the existing cap.
5. Compare the resulting order and fill against Kite. Confirm protective
   quantity equals remaining managed quantity. Observe protection, the
   coordinated exit and the broker-confirmed position close. Verify flattening
   before cutoff, durable history, and no duplicate order after a separately
   authorized restart.
6. Reconcile confirmed charges from authorized broker records. If the fill,
   cancel, protection, or ownership evidence is ambiguous, leave entries
   paused and have the supervising operator reconcile directly. Record all
   deviations before admitting another trade.

## Audit follow-up on 30 November 2026

**India LIVE_MANUAL remains NO-GO.** The work below was exercised offline. Both live
flags stay false and India entries stay paused. No operational service, balance, or
database was changed. No Kite endpoint was contacted.

| Audit item | Status |
|---|---|
| Offset-free broker timestamps | Kite timestamps are interpreted in Asia/Kolkata at ingress. Fill accounting prefers the broker fill timestamp. REST quotes and REST/WebSocket order timestamps are normalized. |
| Closed-episode entry replay | An existing per-fill protective order is recognized before checking remaining quantity. Closed episodes no longer generate periodic entry refresh traffic. The stop-fill regression repeats the entry refresh after closing. |
| Charge estimator | The default factory injects the India cash-delivery estimate. It takes the higher-side charge components, adds a conservative local sale-fee buffer, and rounds up. This is a risk assumption that still requires tariff review. |
| Charges and confirmed net | The authenticated charge-confirmation route applies an operator-attested statement line to an existing trade/order ID pair. It stores a short source reference, rejects conflicting actuals, and recomputes closed net only when all fills are confirmed. There is no automatic statement retrieval or broker confirmation. |
| Risk admission | Submission-time local risk reads and intent reservation share the same database risk lock as approval reservations. Broker submission occurs after the database commit. Concurrent admission across separate database connections still needs a production-shaped regression. |
| WebSocket readiness | Connection and heartbeat alone do not make the stream ready. A fresh subscribed quote is required, entry submission checks its own instrument, and reconnect clears cached quotes and order events. REST protection and reconciliation remain available. |
| Monitoring and budget | Entry-refresh exceptions are reported after protection processing when reconciliation permits. Routine open-order reads were removed from the five-second loop because full reconciliation and the exit coordinator check ownership. Managed CNC sell submission and tag lookup can use the local protection reserve. The original overall cap was preserved. |
| Readiness and activation | The endpoint evaluates operational blockers, including connection, stream, monitor age, reconciliation age and charge state. It reports the missing production capabilities. There is still no supported resume operation. |
| Exit safety and restart | Existing mock tests cover partial fills, stop/target races, duplicate exits and some restart states. Production cross-date ownership, closing-auction cutoffs, same-day flattening, and bounded stop-gap/target-timeout recovery remain open. An ambiguous position remains blocked from automatic sale. |
| Acceptance | The mock HTTP scenario now verifies net stays pending until actual charges arrive, idempotent confirmation, conflicting confirmation rejection and INR 34.80 confirmed net from INR 7.20 in synthetic charges. It still injects an approved proposal and refreshes fills directly. The factory-to-monitor Nifty 50 ranking, strategy, approval and restart test remains open. |

### Validation results

- Focused India/Kite and US paper regression: **111 passed** in 14.06 seconds.
- Full offline regression: **886 passed, 5 skipped, 0 failed** in 244.04 seconds. The skipped cases require a disposable PostgreSQL DSN.
- Python compilation, PowerShell parsing and `git diff --check` passed. The broker probes' help and argument-guard checks ran offline.

### REST capacity for a full session

Use 375 minutes as the planning envelope. At the default intervals that is 4,500
protection cycles, 2,250 entry refresh opportunities, and 375 reconciliation cycles.
Six REST calls per full production reconciliation require **2,250 requests even
without an order**, or 2,160 over a 360-minute continuous session. With three active
stops and no reusable stream status, three status reads plus one shared trade read
and three quote fallbacks can add 31,500 calls. One order status and one trade read
for each of ten eligible entry rows on each entry-refresh opportunity can add
45,000 calls. That envelope is **78,750 reads** before startup, submit/cancel,
ambiguous recovery or extra partial-fill stop orders. It describes the configured
polling schedule under stated assumptions. It is not a provider quota or an
enforceable upper bound because ten entries do not bound the number of partial
fills, reconnection attempts, or order-management calls.

Keep the rolling 300-request local cap. Before activation, make broker events
drive fill/status fetches, share session snapshots across orders, bound partial
fill and recovery work, then measure a three-position ten-entry full-session
replay against the broker-confirmed rate limits and protected reserve. A healthy
stream alone does not solve this capacity gap.

### Operator validation commands

Run connectivity commands only after separate authorization for the selected
environment. Use a private terminal and protected local paths. Keep
LIVE_TRADING_ENABLED=false, LIVE_AUTO_ENABLED=false, and India entries paused.

```powershell
$env:PYTHONPATH = 'src'
$env:KITE_API_KEY_FILE = 'C:/private/kite/production-api-key.txt'
$env:KITE_API_SECRET_FILE = 'C:/private/kite/production-api-secret.txt'
$env:KITE_ACCESS_TOKEN_FILE = 'C:/private/kite/production-token.txt'
icacls 'C:/private/kite'
.\.venv-dev\Scripts\python.exe scripts\kite_login.py --environment production
.\.venv-dev\Scripts\python.exe scripts\check_kite_production_readonly.py --symbol RELIANCE --authorize-production-read
Get-FileHash -Algorithm SHA256 -LiteralPath $env:INDIA_NIFTY50_CONSTITUENTS_FILE
Get-FileHash -Algorithm SHA256 -LiteralPath $env:INDIA_KITE_INSTRUMENT_MASTER_FILE
```

Review directory permissions before writing credentials. Only your operating
identity and required system administrators should have access. Use the registered
redirect and paste the short-lived request token into the hidden login prompt.
The production probe issues GETs only and stores its request ledger in memory.
Use a reviewed NSE symbol and compare the CSV results with independently reviewed
digests. Register the production host's fixed outbound IP in the Kite Developer
Console and verify it matches the route used by the deployment. See the broker
references below.

For sandbox, switch all three credential/token paths to separate demo files.
After separate authorization, use a reviewed NSE symbol and a tick-aligned
resting price close to its current demo quote.

```powershell
$env:KITE_ENVIRONMENT = 'sandbox'
$env:KITE_SANDBOX_TESTING_ENABLED = 'true'
.\.venv-dev\Scripts\python.exe scripts\kite_login.py --environment sandbox
$reviewedSymbol = Read-Host 'Reviewed NSE symbol'
$reviewedLimit = Read-Host 'Reviewed sandbox limit price'
.\.venv-dev\Scripts\python.exe scripts\check_kite_sandbox_limit.py --symbol $reviewedSymbol --limit-price $reviewedLimit --authorize-sandbox-order
```

The probe requires the shared demo key, checks the instrument-master hash, and
uses one sandbox LIMIT order. It reads the order and fill state and cancels an
open remainder. If submission or cancellation is uncertain, reconcile the
reported demo tag before any retry. The application approval path stays paused.
Sandbox cannot validate stop-limits.
No production order command is provided while the production acceptance gate is
open. It requires approved calendar/flattening and safety recovery, independent
review, and separate authorization for a supervised pilot.

### US paper preflight

```powershell
.\scripts\check_us_paper_readiness.ps1
```

The command reads the local API on port 8000 and reports the US USD paper account,
worker, feed freshness, quota/capacity, AI and entry blockers, strategy evidence,
and protective monitoring. The existing VS Code tasks start the worker and
dashboard when separately authorized. No runtime probe or restart was performed
during this change. The current research shortlist is session-scoped, the
entry evaluation runs on a 30-minute task cadence, and protective monitoring runs
independently every 60 seconds. An intrabar or brief entry signal can expire
between evaluations. A more frequent entry monitor needs separate capacity and
behavior validation before changing this cadence. US risk settings were preserved.

**Mode decisions.** India LIVE_MANUAL, LIVE_AUTO and full sandbox acceptance are
NO-GO. India offline mocks are GO. India research is conditional on permitted
fresh data and reviewed mapping. US automated PAPER is conditional on live runtime
preflight and the selected exploratory or evidence-qualified policy.

## Prior handoff from 27 November 2026

The sections below preserve the original audit context. Use the dated follow-up above for the current implementation and status.

### Implemented

- Reuses the existing candidate research, strategy proposal, deterministic risk and manual-approval pipeline. The India Kite adapter is now an explicit, disabled-by-default dependency-factory option; constructing it performs no network request. When an operator explicitly enables the option, API startup authenticates the account profile, starts its stream, then starts the India monitor. Shutdown stops the monitor and stream.
- Added `scripts/kite_login.py` for a once-per-trading-day interactive sign-in and token exchange. Request-token input is hidden. The bearer token defaults to the per-user OS state directory; expiry metadata is fingerprint-bound and expires at 06:00 IST. The login utility only contacts Kite when an operator runs it.
- Added in-memory WebSocket quote/order-event parsing, bounded reconnect and full-mode resubscription, health/freshness reporting, and sanitized error handling. New entry queue/submit requires a healthy required stream. Existing position protection and reconciliation can use REST fallback while the monitor marks entries unhealthy. Raw market payloads are not stored.
- Adapter supports account funds, NSE instrument lookup, net positions, demat holdings, orders, fills and order actions. The existing isolated live ledger, manual approvals, risk limits, protective-stop coordination, exit monitoring and dashboard views are reused.
- Existing pilot limits are preserved: INR 20,000 allocation, INR 5,000 per position, 3 concurrent positions, 10 entries/day, INR 15,000 maximum exposure, INR 5,000 reserve, INR 500 daily loss and INR 500 cumulative loss. No leverage, derivatives or short entries. US risk configuration is unchanged.

## Critical gaps / external blockers

1. No sandbox or authenticated broker integration has been exercised. Sandbox must be explicitly enabled and tested with disposable demo credentials. Verify actual sandbox support for each adapter endpoint and order type before relying on it; broker sandbox does not prove production behavior.
2. The daily user login/token exchange is implemented but not run. No credentials were loaded. Operator authentication, token file ACLs and expiry/re-authentication must be confirmed on the deployment host. Tokens and API secrets must never be logged, committed, pasted into chat or copied into dashboard responses.
3. WebSocket functionality is validated only with synthetic frames/events. Production broker connection, quote entitlements, packet behavior, network reconnect, order postbacks, throttling and stream/resubscription during an actual session remain unvalidated. If quote freshness, stream, reconciliation or monitoring health fails, new entries must remain blocked. Existing exits must continue to be monitored through broker-native protection and REST fallback.
4. Kite `/orders` and `/trades` data are session-scoped. A complete prior-session broker source/recovery method is still required to establish managed episodes after restart across dates. Broker positions, holdings and orders not tagged to this app must never be assigned to it. Unknown same-symbol holdings/positions block exits when ownership cannot be proved.
5. Confirmed transaction charges are not reliably returned by the current trade payload path. Until reconciled to a broker-confirmed charge/contract-note source, display charges as pending/estimated and do not present estimated net P&L as confirmed. No charges or P&L may be fabricated.
6. Stop-limit orders can trigger without filling across a price gap. No bounded, reviewed repricing/recovery policy exists; ambiguous or gapped exits require escalation and operator reconciliation. Broker-supported stop behavior, partial fills, target/stop races, cancellation latency, emergency exits and end-of-day square-off require supervised validation.
7. Local reviewed current instrument-master and Nifty 50 constituent snapshots/checksums, current NSE calendar evidence (including special sessions), static egress IP and live data entitlement are not confirmed here. BSE, leverage, derivatives, short entries and automatic live trading stay blocked.
8. An integrated deterministic offline acceptance test now follows a synthetic ranked-candidate result through the existing strategy/risk handoff, pending manual approval, mocked fill, protective exit, explicitly supplied synthetic confirmed charges, and the dashboard execution-history response. A rejected/no-edge result creates no order. This verifies application wiring, not a production AI ranking, live price trigger, broker fill or profitability.
9. Five PostgreSQL tests are skipped unless `STOCKMARKET_TEST_POSTGRES_DSN` points to an explicitly disposable `stockmarket_test_*` database. They cover timeout/recovery, advisory-lock contention, transaction rollback, single-connection serialization and unsupported snapshot revision. Lock/rollback/serialization coverage is relevant if PostgreSQL is selected. The configured pilot live ledger is SQLite and has separate atomic reservation/concurrency coverage. No PostgreSQL service or Docker engine was available; do not point tests at operational data.

## Authentication and sandbox setup (operator action only)

1. For production, create/select the Kite Connect app in the Developer Console, record its API key and secret in separate local secret files, and register a redirect URL that returns the one-time `request_token`. For local development, Zerodha's signup guide lists `http://127.0.0.1:8000` as a localhost example; configure the exact URL used by the operator. The current CLI expects the operator to copy the token from the redirected browser address and paste it into the hidden prompt; it does not host a callback listener. Never put the API secret in a URL or callback. The login and checksum flow is described in [Kite's user authentication docs](https://kite.trade/docs/connect/v3/user/).
2. Register the deployment host's fixed public egress IP in the Kite Connect Developer Console (primary, plus a reviewed failover IP if needed). Zerodha currently states a static IP is required for API-based order placement effective 1 April 2026; other data/account endpoints may still be accessible without it, but order requests from an unregistered IP are rejected. Verify the actual outbound address and whitelist status. `KITE_STATIC_IP_VERIFIED` is only an application gate; it does not register an IP with Zerodha. See [Zerodha static-IP instructions](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip).
3. For isolated sandbox validation only, use the shared demo credentials `sandboxdemo` / `sandboxdemo-secret` and never production credentials. Set `KITE_ENVIRONMENT=sandbox` and `KITE_SANDBOX_TESTING_ENABLED=true`; use the sandbox API/WebSocket host and include the authenticated `user_id` in the WebSocket URL. The official [sandbox documentation](https://kite.trade/docs/connect/v3/sandbox/) currently says sandbox API order placement supports LIMIT orders only (not MARKET); consequently it cannot validate this app's protective STOP_LIMIT order lifecycle. It also lacks some production operations. Sandbox orders are synthetic and cannot establish production fills, liquidity or charges. Treat sandbox testing as limited endpoint validation, not full acceptance.
4. Only after separate authorization to contact that environment, run the operator login in a private terminal:

   ```powershell
   $env:KITE_ENVIRONMENT = 'sandbox'
   $env:KITE_API_KEY_FILE = 'secrets/kite_api_key.txt' # contents: sandboxdemo
   $env:KITE_API_SECRET_FILE = 'secrets/kite_api_secret.txt' # contents: sandboxdemo-secret
   .\.venv-dev\Scripts\python.exe scripts\kite_login.py --environment sandbox
   ```

   Complete sign-in in the browser, copy `request_token` from the registered redirect and paste it at the hidden terminal prompt. Do not share the callback URL or terminal output. Daily authentication is required after token expiry.

5. For limited adapter sandbox composition, first configure local reviewed instrument-master and Nifty 50 constituent CSVs with independently verified SHA-256 values, a separate `INDIA_LIVE_DATABASE_URL`, `INDIA_EXECUTION_MODE=LIVE_MANUAL`, and `INDIA_LIVE_ENTRIES_PAUSED=true`. Only after approval to contact sandbox, set `KITE_BROKER_ENABLED=true` and start the dedicated sandbox API. Do not set live trading flags to true. Sandbox connectivity is an external action and was not performed here. Its lack of STOP_LIMIT support means it cannot validate automatic protective exits.
6. Confirm broker account/API permissions, cash-equity CNC/LIMIT/STOP_LIMIT restrictions, supported protective orders, rate limits, market-data entitlements, WebSocket use, order tagging, static-IP requirements, data retention/licensing, external-AI restrictions and relevant SEBI/exchange/broker obligations. Zerodha's current plan FAQ says Personal API does not include live/historical market data while the paid Kite Connect plan is ₹500/month per API key; verify current pricing and account entitlements before choosing a source. Kite data remains blocked from external AI and permanent retention absent documented permission. See [current Kite API FAQ](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/kite-connect-api-faqs).

## Configuration guardrails

These values are explicit fail-closed defaults. Keep them unchanged until the separate gates above are met:

```dotenv
INDIA_EXECUTION_MODE=PAPER
KITE_BROKER_ENABLED=false
KITE_ENVIRONMENT=production
KITE_SANDBOX_TESTING_ENABLED=false
KITE_LIVE_MARKET_DATA_PERMISSION_CONFIRMED=false
LIVE_TRADING_ENABLED=false
LIVE_AUTO_ENABLED=false
INDIA_LIVE_ENTRIES_PAUSED=true
INDIA_PILOT_CAPITAL_ALLOCATION_INR=20000
INDIA_PILOT_MAX_POSITION_VALUE_INR=5000
INDIA_PILOT_MAX_CONCURRENT_POSITIONS=3
INDIA_PILOT_MAX_TRADES_PER_DAY=10
INDIA_PILOT_MAX_SIMULTANEOUS_EXPOSURE_INR=15000
INDIA_PILOT_MIN_CAPITAL_RESERVE_INR=5000
INDIA_PILOT_DAILY_LOSS_LIMIT_INR=500
INDIA_PILOT_CUMULATIVE_LOSS_LIMIT_INR=500
KITE_PAPER_MARKET_DATA_PERMITTED=false
KITE_EXTERNAL_AI_DATA_PERMISSION_CONFIRMED=false
KITE_DATA_RETENTION_PERMISSION_CONFIRMED=false
KITE_STATIC_IP_VERIFIED=false
KITE_ALGO_APPROVAL_CONFIRMED=false
```

The access-token file defaults outside the repository under the user's local OS state directory. If overridden, use a user-only protected location. Never enable the optional broker factory in the production environment merely to test readiness; it will initiate authenticated network activity on API startup.

## Tests and validation status (2026-11-27)

- Latest focused offline run after auth/stream wiring: **50 passed** across `test_kite_stream.py`, `test_kite_broker.py`, `test_kite_client_token_expiry.py`, `test_india_live_execution.py`, and `test_india_live_monitor.py`.
- The WebSocket cases use synthetic binary and text frames and an injected fake socket. They cover full-quote timestamp parsing, partial order events, safe errors, reconnect and resubscription. They do not connect to Kite.
- Full regression after this continuation: **885 passed, 5 skipped in 243.64s** using `.venv-dev\Scripts\python.exe -m pytest -q -rs` on 2026-11-27. No failures.
- PostgreSQL skips are documented above. No disposable DSN was supplied and no database/server was started or changed.
- US automated paper path was green in the earlier full regression (candidate/paper-cycle and end-to-end suites). This does not prove today's worker, provider quota or market feed is ready. No US risk changes were made.

## Mode decisions

| Mode | Decision | Evidence / remaining gate |
|---|---|---|
| US automated paper | **GO for offline-tested software; runtime conditional** | Earlier full suite passed US paper E2E. Check API, worker, fresh feed, quota and diagnostics before each session. |
| India research-only | **GO with permitted source/session evidence** | Manual research and non-order preview are available. Check current NSE calendar, reviewed universe, data permissions and freshness. |
| India mocked execution | **GO for deterministic offline scenarios only** | Focused stream/adapter/execution tests pass (48); integrated accepted and no-trade dashboard-history acceptance is included in the full suite. Synthetic fixtures do not establish broker behavior. |
| India sandbox | **NO-GO pending explicit sandbox setup and validation** | Credentials, documented sandbox feature compatibility and endpoint exercise remain outstanding. No broker endpoint was contacted. |
| India LIVE_MANUAL | **NO-GO** | No authenticated integration, live streaming, session recovery, confirmed charges, static IP/data permission or external review. Entries stay paused and disabled. |
| India LIVE_AUTO | **NO-GO / unsupported** | `LIVE_AUTO_ENABLED=false`; no automated live-entry path or authorization. |

## Monday 30 November 2026 operator checklist

This is a supervised **research/PAPER** checklist only. It is not approval to place live orders.

1. From VS Code **Terminal → Run Task**, run `Start US Paper Auto-Loop API`, `Start Personal Research API`, and `Start platform PAPER dashboard`. The first uses US PAPER on `127.0.0.1:8000`; India research uses `127.0.0.1:8001`; the shared dashboard uses `127.0.0.1:8501`. Ensure the tasks use `.venv-dev` or first run `scripts\repair_venv.ps1` in a PowerShell terminal. Do not select any future Kite/live task.
2. Open `http://127.0.0.1:8501/`; inspect `http://127.0.0.1:8000/health` and `http://127.0.0.1:8001/health`. Confirm US PAPER, India research/PAPER, and live flags disabled/paused.
3. Before each exchange session, inspect calendar/session, provider readiness, data timestamps, candidate count and strategy/risk reasons. Run research/scan only on data whose terms allow this use. No eligible candidate is a valid no-trade outcome.
4. Review daily activity grouped by exchange-local date: research runs, decisions, orders, fills, open/closed positions and charges. Keep estimated charges/net separate from confirmed broker values.
5. At close, confirm positions/exits and persisted history. Save blockers and health details before any restart. Do not change risk limits to force orders.

## Exact Windows commands

```powershell
# Repair/reuse only .venv-dev; this installs declared requirements.
.\scripts\repair_venv.ps1

# Tests (offline; full run is several minutes)
.\.venv-dev\Scripts\python.exe -m pytest tests/test_kite_stream.py tests/test_kite_broker.py tests/test_kite_client_token_expiry.py tests/test_india_live_execution.py tests/test_india_live_monitor.py -q -rs
.\.venv-dev\Scripts\python.exe -m pytest -q -rs

# APIs/dashboard: use VS Code Terminal → Run Task for configured environment.
# Start US Paper Auto-Loop API; Start Personal Research API;
# Start platform PAPER dashboard.
```

## Activation checklist (all unchecked)

- [x] Full regression after the current changes: 885 passed, 5 PostgreSQL-related skips.
- [x] Deterministic offline acceptance: synthetic ranked candidate → existing strategy/risk handoff → manual approval → mock fill → protective exit → explicitly synthetic confirmed charges/net P&L → dashboard history; no-edge no-trade creates no order. The mock acceptance does not prove the live AI ranker or external broker.
- [x] Mock suite contains stop/target races, partial fills, ambiguous submissions, stop-limit gap escalation, restart recovery and emergency exits; see the focused India live execution/monitor tests. Results remain offline evidence only.
- [ ] If PostgreSQL will be deployed, run its five tests on a dedicated disposable `stockmarket_test_*` DSN.
- [ ] Operator validates sandbox prerequisites and explicitly authorizes sandbox-only endpoint calls; record results and discrepancies.
- [ ] Zerodha confirms application, redirect, API/order/data entitlements, fixed public IP, product/type constraints and operational rules.
- [ ] Operator validates current NSE calendar and instrument master/constituents; no unreviewed mapping is enabled.
- [ ] Market-data licensing, retention and external-AI use permissions are recorded; prohibited data flows remain blocked.
- [ ] Independent reviewer signs off reconciliation ownership, charges, exit protection, race and recovery behavior.
- [ ] User separately reviews all results/regulatory requirements and authorizes any later activation. Keep both live flags false and entries paused until then.
