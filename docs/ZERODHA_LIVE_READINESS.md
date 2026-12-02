# Zerodha NSE live-manual readiness

**Current decision: NO-GO.** India is the only development priority. Keep
`LIVE_TRADING_ENABLED=false`, `LIVE_AUTO_ENABLED=false`, and India entries
paused. This work uses disposable databases and fake transports. No authenticated
broker calls, orders, changes to operational balances, or service restarts were
performed. The working baseline was commit
`4fe8f707ccebfb34650b45e680a5f77f3803775b`.

See [the launch runbook](INDIA_PRODUCTION_LAUNCH.md) for the disabled template,
separately authorized broker probes, and first supervised round trip.

## 1 December 2026 release decision

**Broker-validation preflight, 30 November at 23:34 IST.** The operator
authorized production GET-only and separately isolated sandbox LIMIT checks
subject to verified prerequisites. The runbook's private production and
sandbox configuration directories and the default token directory were not
found, and the process had no configured Kite credentials or manifest paths.
No authenticated check ran. The disabled India SQLite and first-day templates
passed offline settings validation. The operator-approved internal 50,000
request budget, with 40,000 ordinary admissions and 10,000 reserved, is in the
disabled template. The running configuration was not changed.

### Final P0 changes

The focused release suite passed 116 tests. The full regression passed 926
tests, with zero failures and five PostgreSQL skips because no disposable DSN
was configured. The 375-minute replay passed
alongside the full suite, closed all ten positions, peaked at three managed
positions, and made 560 REST calls, of which 188 were reserve-eligible. The
maximum was ten calls in one second. The restricted replay made 50 calls,
including 13 reserve-eligible, and rejected a second candidate. Neither used
the reserved tail of the budget. The earlier cutoff contention remains
documented as the defect reproduced and addressed by this candidate.

Two transaction scopes could hold the same SQLite connection mutex needed by
protection. Manual approval held `entry_admission` across broker positions,
holdings, open-order and quote reads. The history endpoint used `BEGIN
IMMEDIATE` for its read-only snapshot. The earlier flatten exception contained
`DATABASE_LOCK_TIMEOUT` but did not log the lock owner. Deterministic tests
reproduce both blocking mechanisms without sharing files across test processes.
Broker reads now occur outside entry admission. Before persisting the intent,
the admission transaction verifies that durable risk inputs, expiry and quote
freshness still match. History uses an independent read-only WAL snapshot and
risk usage groups exits in one query. SQLite timeouts are unchanged.

The monitor now fails entry admission immediately if it cannot persist health
or pause during a database lock. A later cycle durably pauses entries and
forces fresh reconciliation. It never replays an ambiguous order submission.
The deterministic timeout test verifies the fail-closed latch, successful
reconciliation after release, and continued entry pause.

A deterministic cutoff test also changes the fake account snapshot after the
last stop is cancelled but before any flatten order is submitted. The worker
restores the stop, records the escalation and performs one fresh, audited
pre-submit revalidation while still inside the reviewed window. A working,
ambiguous, rejected-after-submit, or partially filled exit is ineligible for
this revalidation. The test observes exactly one flatten sell.

The prior-session restore endpoint requires a paused live-manual service, exact
reviewed trade identities and broker account hash, terminal historical orders
or matching archived terminal rows, and a current settled, authorized CNC
holding without overlapping net positions, working orders, or today's trades.
Protection is placed through the existing deterministic stop order intent.
Duplicates, including a retry after restart, do not create another order.
Broker rejection, unsettled or unauthorized holdings, and missing or
conflicting evidence remain for operator recovery. Review and stop recovery
do not release the entry latch. [Kite holdings and sell authorization](https://kite.trade/docs/connect/v3/portfolio/#holdings)

Current validation passed 110 focused tests in the serial rerun and 920 full
tests with zero failures and five disposable PostgreSQL skips. The serial
restricted replay used 50 requests, including 13 reserve-eligible requests.
The loaded replay used 560 requests, including 188 reserve-eligible requests.
The configured reserve threshold was not reached. Endpoint peaks per second
were 1 profile, 3 funds, 3 positions, 3 holdings, 4 orders, 4 trades, 2 order
placements, 2 cancellations, and 4 order-history calls. Overall peak was 10.
The one 429 was followed by a healthy scheduled reconciliation. The accepted
buy with a timed-out acknowledgement was adopted by tag without another POST.

The follow-up candidate adds a paused, authenticated, audited prior-session
exposure review. The reviewer must match the exact broker entry order and tag,
the complete booked entry and exit trade IDs, remaining quantity and four
separate evidence hashes. The endpoint records evidence and returns
`OPERATOR_RECOVERY_REQUIRED`. It does not convert a review into authority to
sell. Expired protection and carried shares still require broker-side operator
recovery. The overnight factory test rejected conflicting and duplicate
reviews and kept automated sells blocked.

The restricted factory replay loaded the actual first-day overlay, completed
one manually approved round trip through the strategy and risk services, and
rejected a second candidate after the first trade closed. It used the existing
offline-only 2% acceptance strategy parameter to exercise fills. The deployed
0.8% target stays unchanged.

The execution-enabled factory ran a 375-minute clock replay with ten accepted
buys and up to three simultaneous positions. It used real strategy, risk and
manual approval, plus mocked external HTTP, WebSocket and AI. It exercised
partial fills, target and stop exits, a 429, a disconnect/reconnect, one accepted
buy with a timeout, emergency exit and flattening followed by a next-session
factory restart. The standalone run measured 560 REST requests, 188 essential,
and a peak of 10 in one second. The synthetic strategy used a 3% fixture-only
target. The full regression passed, but a concurrent focused run escalated the
last flatten on a SQLite lock timeout. Loaded capacity is demonstrated offline.
Repeatable flattening under contention remains a release gate.

The replay exposed two application defects. Fully closed NSE proposals now
release upstream risk reservations only after their entry and exits are
terminal. The monitor no longer performs restart recovery on an in-flight exit
coordinator or reopens terminal protective orders from stale events.

At ₹5,000 entry and ₹5,040 exit, production admission charges are ₹27.47:
₹0 brokerage, ₹11 STT, ₹0.308228 exchange, ₹0.01004 SEBI, ₹0.00001004 IPFT,
₹0.05729005 GST, ₹0.75 stamp duty, ₹15.34 DP and ₹0.00443191 per-leg paise rounding.
STT includes conservative whole-rupee rounding per leg. The ₹20.08 slippage
allowance is separate and applied once. Total ₹47.55 leaves −₹7.55 net against
₹40 gross. Estimated same-session fees are ₹5.08 and net is ₹14.84 with the
same slippage. Actual fills already reflect execution price and do not get a
second slippage deduction. The cumulative risk limit now directly consumes
confirmed episode net when available. India live outcomes remain outside the
paper-only learning pipeline. [Zerodha tariff](https://www.zerodha.com/charges)

Final `d455d8f` candidate validation passed 108 focused tests in 167.75 seconds
and 918 full-suite tests in 395.30 seconds, with zero failures and five
PostgreSQL skips because no disposable DSN was supplied.

The `d455d8f` candidate adds an authenticated zero-fill prior-day entry
review. It binds the archived broker ID and idempotency tag to the original
instrument, session and quantity, requires four reviewed evidence hashes, and
records the operator and evidence in execution history. Conflicting tags and
incomplete submissions were rejected before state changed. A successful review
still requires fresh broker reconciliation and separate resume authorization.
This covers reviewed zero-fill entry cancellations and rejections. Prior-day
fills, carried positions and missing ownership proof remain manual escalation.
The factory also recovered an accepted entry whose acknowledgement timed out by
matching its broker tag, without a duplicate buy. This is a single fault case.

A separate virtual-clock run of the existing client limiter measured peaks of
1 quote/second, 3 historical requests/second, 10 other requests/second, and
400 order placements/minute. This check used no provider calls and does not
qualify the loaded factory for release. [Kite rate limits](https://kite.trade/docs/connect/v3/exceptions/#api-rate-limit)

The proposed first-day overlay now caps entry at ₹5,000 and preserves one
position, one daily entry, ₹100 daily loss and ₹500 cumulative loss. Settings
validation confirmed that it stays disabled and paused. At an illustrative
₹100 entry for 50 shares, 0.8% gross reward is ₹40.00, fee stress is ₹27.47,
and the template's 20 bps per-side slippage allowance is ₹20.08. The net
estimate of −₹7.55 correctly fails the positive-net gate. No strategy target
or risk gate changed. The historical ₹1,000 evaluation below is retained for
comparison.

Final offline validation passed 107 focused tests in 157.68 seconds and
917 full-suite tests in 386.68 seconds, with zero failures and five PostgreSQL
integration skips because no disposable DSN was configured.

| Gate | Result |
|---|---|
| Production factory startup | PASS offline using explicit India-only local SQLite, real production settings and fake Kite HTTP/WebSocket. |
| Database ownership and clean restart | PASS for the single-machine profile. Both files used WAL and FULL sync. A second process could acquire neither lease. The factory reopened both after shutdown. |
| Protective execution | PASS for the tested isolated branches. Loaded concurrency and broker behavior remain unverified. |
| Cross-session reconciliation | FAIL for release. Known DAY-entry cancellation is recoverable from terminal broker history. Missing history or overnight exposure pauses entries and requires operator reconciliation. |
| Loaded factory capacity | PASS on completed offline runs. A SQLite lock timeout during flattening under concurrent test load prevents release sign-off. |
| Economics | PASS for offline fee and no-trade validation. The production account tariff and actual contract-note charges require confirmation. |
| Read-only connectivity | Ready for separate authorization with reviewed credentials and broker permissions. |
| Sandbox LIMIT | Ready for separate authorization with demo credentials and reviewed sandbox instrument data. |
| Supervised LIVE_MANUAL | NO-GO. Static release gates remain active. |

The separately selectable first-day overlay caps gross entry at ₹1,000, uses
one daily entry and one concurrent position, and caps daily loss at ₹100.
Allocated capital remains ₹20,000 and cumulative loss remains ₹500. Both
live flags are false and the overlay starts paused. The normal pilot remains
available with its existing limits. At ₹1,000 the unchanged 0.8% target has
about ₹8 gross before tick rounding. The delivery-stress DP debit alone is
₹15.34, so the tested restricted setup correctly fails expected net profit.
No trade is an acceptable outcome. The production local profile keeps charges
as estimates until actual broker evidence arrives. It stresses both settlement
paths for entry risk and charges slippage separately in the profit gate.

Execution history now reads fills, episodes and totals in one database
transaction. This closes a race observed in the target test where the response
could show a closed episode while omitting its last fill.

## Earlier release-candidate findings

Prior-session exposure now fails production broker reconciliation even when
position quantity matches. New protective sells and stop modifications require
same-session ownership. The next-session factory test verifies a paused ledger,
preserved unresolved exposure and zero new broker writes after an emergency
exit request. The absence of proof still requires operator reconciliation.
Same-session closes and the earlier stop, target and flatten tests retain their
normal execution path. Static release gates remain active.

The execution-enabled factory exercised three additional protective branches.
A triggered stop received exactly one price-only modification under a
fixture-only 50 bps bound and escalated while still unfilled. A partially
filled target timed out after 60 seconds and regained protection for 38 of the
original 39 shares. An unfilled closing LIMIT was cancelled once and its full
39-share protection restored while entries paused. These are isolated branch
tests. The later loaded-session section above records current capacity evidence.
The emergency endpoint now reports working or escalated exits as unresolved
and excludes completed exits. Factory tests cover both a confirmed emergency
close and a prior-session episode held for operator reconciliation.

Official resident retail tariffs distinguish same-session CNC closure from
delivery, including BTST. The offline calculator models brokerage, STT,
NSE transaction fees, SEBI, IPFT, GST, stamp duty, and delivery DP charges.
At ₹5,000 nominal entry and 5 bps of adverse execution per leg, the estimated
profits below are conditional on reaching the target. They do not measure
strategy performance. Fees and slippage sit in separate calculations.
[Official tariff](https://www.zerodha.com/charges) ·
[Same-session CNC treatment](https://support.zerodha.com/category/trading-and-markets/charts-and-orders/order/articles/what-does-cnc-mis-and-nrml-mean) ·
[BTST treatment](https://support.zerodha.com/category/trading-and-markets/trading-faqs/general/articles/how-to-do-btst) ·
[STT rounding](https://support.zerodha.com/category/account-opening/resident-individual/ri-charges/articles/how-is-the-securities-transaction-tax-stt-calculated)

| Target | Gross before slippage | Same-session net | Delivery net |
|---:|---:|---:|---:|
| 0.8% | ₹40.00 | ₹29.90 | ₹8.51 |
| 1.0% | ₹50.00 | ₹39.90 | ₹18.50 |
| 1.2% | ₹60.00 | ₹49.88 | ₹28.50 |
| 1.5% | ₹75.00 | ₹64.87 | ₹43.49 |
| 2.0% | ₹100.00 | ₹89.85 | ₹68.48 |

For approval, evaluate a side-, session- and settlement-aware estimate with a
delivery stress case and separate slippage model. Confirm the account tariff
and aggregate actual costs from the contract note and funds statement. The
active conservative estimator and strategy defaults were preserved. No
permission-verified chronological Nifty execution dataset was identified for
this run. Net expectancy, win rate, drawdown, frequency and holding duration
remain unmeasured. Keep all five targets as replay candidates and leave target
selection pending. In the replay, use chronological holdouts, point-in-time
constituents, realistic tick/lot rounding and conservative fill ordering for
bars that touch the stop and target. Report no-fill and expiry rates as well.

**Previous validation.** Focused India tests passed 103 cases in 139.12 seconds.
Full regression passed 913 tests in 370.68 seconds with zero failures and
five PostgreSQL integration skips because no disposable DSN was supplied.
The production template passed settings validation with a synthetic DSN. This
check opened no database and did not run API startup. All 11 PowerShell blocks
passed syntax parsing. The Git diff check passed.

## Execution-enabled factory acceptance

The stateful offline fixture uses disposable SQLite files, fake credentials,
mocked HTTP and WebSocket transports, and a socket guard against outbound
connections. It first verifies that the production release gates refuse resume.
The test then overrides only the static release-attestation list in its own
process. The authenticated resume endpoint still checks all dynamic account,
stream, cutoff and reconciliation gates. The readiness cutoff check now uses
the same clock as the executor. No release gate was removed from the application.

The successful scenarios start from ranked Nifty watches and a qualifying
binary WebSocket tick. The actual strategy and risk services produce the
approval, the authenticated route submits it once, and the independent worker
processes two entry fills (1 and 38 shares) and protects each fill. The factory
restarts with open exposure before exit and restarts again after close. Broker
and ledger reconcile on both restarts and no duplicate orders are sent.

| Scenario | Approved entry | Protective sells | Exit | Gross INR | Confirmed synthetic charges INR | Net INR |
|---|---|---:|---|---:|---:|---:|
| Stop loss | 39 × 102.00 | 2 | 39 × 101.50, in two fills | −19.50 | 3.00 | −22.50 |
| Target | 39 × 102.00 | 2, cancelled before target | 39 × 104.05, in two fills | 79.95 | 3.00 | 76.95 |
| Same-day flattening | 39 × 102.00 | 2, cancelled before flatten | 39 × 101.50 at 15:06 IST | −19.50 | 3.00 | −22.50 |

These individual round trips used 46, 64 and 68 REST requests respectively,
including restarts. The default-economics and missing-sector risk cases each
rejected at the watch stage with zero approvals and broker writes. The paused
factory tests separately verify the no-breakout, no-trade case.

The successful tests use an offline-only 2% target and a 60-second target
timeout. The default 0.8% target yields about INR 40 at the INR 5,000 trade
cap before tick rounding. The conservative charge estimator includes a fixed
INR 25 buffer per leg plus turnover charges. The default strategy failed the
expected-net-profit gate in the execution fixture. A reviewed and viable India
target or charge policy is an activation prerequisite. No production parameter
was changed.

## Paused factory acceptance on 30 November 2026

Offline tests use the normal India application factory, actual Kite transport
budget controller and protection worker, real signal/risk services, and fake
external HTTP, WebSocket, market-data and AI providers. The fixture creates a
50-equity Nifty universe from broker-shaped CSVs. Both live flags are off and
the live ledger starts paused. It neither injects approved proposals nor
edits the live latch with SQL.

| Case | Observed evidence |
|---|---|
| Breakout | The normal shortlist route ranks up to 25 candidates. The real strategy preview supplies the watch price. Eligible watches are stored without per-symbol operator input. |
| No trade | The same factory and real strategy run against bars without a breakout. No watches or approvals are created. |
| Real risk approval and rejection | The normal signal route produces BUY from the breakout. The normal risk route approves with independently supplied fixture sector metadata and rejects with SECTOR_UNKNOWN without it. Entry submission remains blocked. |
| Restart | The normal factory reopens the same disposable ledgers. Persisted watches are identical after restart and approvals remain empty. |
| Paused full session | 375 simulated minutes and 25 actual worker reconciliations produce 126 requests. The prior 235-request replay supplies a separate broker-adapter workload comparison. |

The factory replay checks one provider profile, plus 25 each for funds,
positions, holdings, order book and trades. Protection requests are zero
because the fixture remains paused with zero exposure. The report prints the
peak of 10 calls measured over a one-second wall-clock window in the fake
transport. A 20-session projection for this idle profile is 2,520 REST
requests. This is an idle baseline and omits the ten-entry workload, protective
requests, burst failures and account-specific throttling.

The fixture uses `KITE_MONTHLY_CREDIT_BUDGET=50000`,
`KITE_HARD_STOP_PERCENT=80`, `KITE_RESERVE_PERCENT=20`,
`INDIA_LIVE_RECONCILIATION_INTERVAL_SECONDS=900` and a separate
`INDIA_RESEARCH_INTERVAL_SECONDS=900` in the shortlist cases. The measured
idle session keeps scheduled research separated from the REST replay. The
shortlist test verifies reuse within the same 15-minute bucket. A separate
factory probe advanced the clock 15 minutes, established a different research
run, and saw zero approvals. No deployed setting changed.

The factory exposed missing market-status imports and clocks that were out of
sync in injected-clock runs. The Kite market session, stream, usage ledger,
broker and protection worker now use the factory clock. Nifty bootstrap
preserves pre-registered sector classifications. India risk evaluation selects
the committed execution signal even when a research preview shares its
timestamp. The REST pacing margin reduced the observed peak from 11 to 10
requests in one second in the paused fixture. The 50-name fixture
also exposed the AI digest size requirement. The fixture uses a 32,768-character
limit for its advisory model. Production must verify model and budget capacity
for the reviewed universe.

Target exit handling now supports a bounded opt-in
`INDIA_LIVE_TARGET_TIMEOUT_SECONDS` of at most 60 seconds. Zero preserves the
previous immediate-cancellation behavior. The component test advances an
active target past its deadline after one partial fill, observes one
cancellation, and checks that only the residual position receives a restored
stop. The stop repricing and deployed budget settings were preserved.

## Current evidence

| Area | What the current implementation establishes |
|---|---|
| Protection reserve | Exhausted ordinary capacity pauses new entries and defers optional full reconciliation. The monitor can still check existing exposure. Durable episode and order IDs scope reserve use for position/holding verification, managed quotes and histories, trade reconciliation, cancellation, and price-only recovery. Account-wide reads are shared records used only within a managed recovery scope. Broker sellable-quantity checks prevent assigning same-symbol operator holdings to a managed exit. Total exhaustion records a protection-capacity emergency. |
| Event processing | Active order updates wake the independent worker. Order history is scheduled when REST fallback is due. Full optional reconciliation runs on the ordinary budget. The broker enforces reserve admission on each call. |
| Candidate watches | Authenticated India routes run the existing Nifty 50 session research, register one deterministic strategy watch per instrument per IST session from the current ranked shortlist, and allow rejection while waiting. The worker checks a fresh cached Kite quote against the strategy trigger, then calls the existing deterministic signal and risk services before queueing a manual approval. State and evaluation time survive restart. Registration requires retention permission and a reviewed cutoff. The watch worker runs separately from protection. |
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

1. **Recovery boundaries.** Reviewed, fully booked and settled carry passed
   offline restoration. Unbooked prior-session fills, ambiguous or overlapping
   holdings, missing sell authorization, and rejected or uncertain recovery
   submissions still require manual broker reconciliation. The loaded replay
   and deterministic timeout handling passed offline. Real CNC order and
   settlement behavior still need supervised broker validation.
2. **Missing operator configuration.** Provide independently
   reviewed sector classification alongside the Nifty and Kite mapping,
   security cutoffs, charge records and prior-session ownership evidence.
   Register the app, redirect and fixed egress IP. Approve production budgets,
   cadence, and target and protective price policies separately.
3. **External broker permission.** Confirm CNC sell permission, account tariff,
   licensed market data, retention and transfers to external AI providers.
4. **Authorized integration test.** Authorize production GET-only connectivity,
   WebSocket freshness, account reconciliation and sandbox LIMIT acceptance.
   Verify broker stop modification,
   cancellation, partial fills, emergency isolation, EOD flattening and
   settlement/expiry behavior. Keep entries paused on unexplained activity.
5. **Supervised production acceptance.** Complete one small manual round trip
   and reconcile broker fills, protection, charges and P&L before another entry.

Replay the current authorized offline acceptance and exit evidence:

```powershell
.\.venv-dev\Scripts\python.exe -m pytest -q -rs -s tests/test_india_factory_acceptance.py
.\.venv-dev\Scripts\python.exe -m pytest -q -rs tests/test_india_live_execution.py -k 'target_timeout or stop_reprice or cancel'
.\.venv-dev\Scripts\python.exe -m pytest -q -rs
```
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
| POST /india/live/candidates/shortlist | Run or retrieve current Nifty 50 research and register strategy-qualified watches |
| POST /india/live/candidates/watches/{run_id}/{instrument_id} | Check a requested trigger_price against the deterministic preview |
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
