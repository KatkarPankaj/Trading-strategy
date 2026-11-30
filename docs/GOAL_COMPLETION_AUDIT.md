# Product goal completion audit

**Reviewed against the supplied goal on 2026-11-25.** Baseline commit and current
HEAD before this audit: `41d02104906a1592eb2ac81a18d52cd0d07a3ad4`. No applicable
`AGENTS.md` was found. The review includes the current source, launch tasks,
existing tests by inspection, prior audit notes and read-only runtime/database
observations. No tests were run at the user's direction. No process, account,
database, balance, pause, kill switch or credential was changed.

This is a dated evidence snapshot, not a live status page. Runtime observations
and provider/model settings below describe 2026-11-25 and may be stale; use the
current VS Code task definitions and the README startup guide for launch
configuration, then use the dashboard/API health views for current readiness.

## Summary

The repository has a substantial paper-trading framework, but the product goal
is **not met operationally**. The sound design choice is to keep AI responsible
for evidence research and ranking while deterministic strategies, risk and the
paper executor remain the only path to orders. The current obstacles are live
feed capacity and continuity, a failed US worker, inadequate cost assumptions,
and India execution evidence—not a lack of another autonomous agent prompt.

This audit adds durable, redacted US paper-loop failure events and exposes them
in the API/dashboard, and aligns scan slots to each market's local session open.
The running APIs have not loaded this code. The observed US loop remains stopped,
and India remains research-only. Nothing in this change enables entries or
relaxes a gate.

## Gap matrix

| Capability | Status | Existing implementation and evidence | Root gap / dependency | Smallest safe next step |
|---|---|---|---|---|
| AI-first discovery and up-to-25 shortlist | **PARTIAL** | Structured schema in `core/ai/schemas.py`; bounded shortlist and evidence manifest in `core/ai/candidate_assessment.py`; session research in `core/autonomous_research.py`. US configured universe is 30; India development scan observed 6 names. | AI result is not execution authority. India does not have a verified 25-name master. The live US session research record from Nov 24 is `AI_UNAVAILABLE`; India’s Nov 25 run failed before data retrieval. | Restore a healthy US research/model cycle; verify source timestamps and one full ranked shortlist. Import a verified, supported India universe before claiming 25 candidates. |
| Deterministic strategies and proposal/risk checks | **PARTIAL** | `core/signal_generation.py`, `core/trade_proposals.py`, `core/risk_portfolio.py`, `core/autonomous_paper_trading.py`; final entry still passes risk/order controls. `core/brokers.py` matches persisted stop triggers against fresh quotes. | Strategy eligibility and automatic promotion require versioned qualified evidence. US instruments are not short-eligible (`shortable=false` in the configured paper master); India metadata is development grade. | Keep BUY/SHORT blocked per instrument unless data, strategy version, short eligibility and final risk all pass. Verify the entry-to-fill trace in an isolated fixture workflow. |
| Pending entry monitoring, fills, exits and recovery | **PARTIAL** | Durable order/fill stores, idempotent order management, recovery and protective monitoring exist in `core/order_management.py`, `core/paper_lifecycle.py`, `core/protective_monitor.py`, `core/paper_loop.py`. | An order’s trigger and a fill are separate; current loop needs healthy feed and protection. Current US loop stopped after three failures. No recent successful cycle proves current lifecycle behavior. | Preserve pending-order and protective-exit monitoring while research is unavailable; inspect new durable error codes, restore feed/capacity evidence, then validate a disposable paper lifecycle. |
| US paper operation | **BLOCKED** | Separate US API/account and opt-in loop are configured in `.vscode/tasks.json`; quota and monitoring controls are in `core/data/twelvedata_monitoring.py`. | Live `/paper/loop`: `STOPPED_AFTER_FAILURES`, entries disabled; blockers included no regular session, unobserved feed continuity, unestablished protective monitor and unconfirmed quota allocation. Last persisted complete cycle: Oct 30. Nov 24 research ended `AI_UNAVAILABLE`. | Resolve provider allocation/continuity and protective-monitor prerequisites first. Controlled restart is an operator action and was not performed. Check actual failure history after the new code is loaded. |
| India data, calendar, costs and paper execution | **BLOCKED** | Low-level, dormant Kite REST client, persistent usage accounting and instrument-master cache exist in `core/data/kite_client.py`, `core/data/kite_usage.py`, and `core/data/kite_instruments.py`; `core/india_readiness.py` fails closed. | No integrated Kite market-data provider or WebSocket monitor; no independently reviewed XNSE/XBOM calendar, verified mapping/entitlement, execution-quality feed, verified 25-name master, explicit INR paper funding, or approved India costs/short rules. India launch runs `PERSONAL_RESEARCH=true`, which prohibits the paper loop. | Build and validate a data-only Kite adapter only with credentials/entitlement and approved usage; review each exchange calendar and instrument master. Keep India execution blocked until all gates pass. |
| Independent US and India workers | **PARTIAL** | Separate ports, databases, markets, currency contexts and launch tasks; shared dashboard routes by market. `core/paper_worker.py` protects single-worker ownership. | Simultaneous workers are explicitly not certified. India is not an execution worker. Do not run duplicate tasks for the same account/database. | Validate isolated account/database ownership and recovery independently before any simultaneous schedule. |
| Opportunity dashboard and day history | **PARTIAL** | API-backed overview, daily journal, shortlist/signals, positions/orders, fills, P&L, audit and health in `dashboard/app.py`; API endpoints include `/paper/diagnostics`, `/paper/outcomes`, `/paper/fills`, `/paper/loop`. | A healthy HTTP endpoint does not mean a healthy trading loop. Orders, fills, closed outcomes and legacy `trades` are separate views; errors were not durably discoverable from the paper-loop status after later idle ticks. | The current change adds `/system/events` and preserves the most recent paper-loop reason code in dashboard health. Confirm it after a controlled restart. Maintain market/currency filters and distinguish closed episodes from legacy backtest trades. |
| P&L and transaction costs | **PARTIAL / BLOCKED FOR LEARNING** | Portfolio fill accounting and `OutcomeFeedbackService` persist closed episodes, gross P&L, fees, slippage and net P&L. Slippage is applied to simulated fill price and recorded; net subtracts fees, so slippage must not be subtracted a second time. | `PaperBroker` defaults to `fee_rate=0` and `slippage_bps=0`; the US DB’s six fills and three outcomes show zero fees/slippage. Current outcomes total -137.20 USD, matching the latest P&L snapshot, but they are not a realistic cost-qualified sample. Legacy `trades` has 0 rows while `paper_outcomes` has 3; those are different ledgers, not evidence that the outcome history is absent. | Define explicit per-market cost policies and persist their versions with each fill/outcome before treating paper performance as learning evidence. Do not invent exchange charges or silently rewrite old outcomes. |
| Persistent learning and controlled promotion | **PARTIAL** | Closed outcomes, exact strategy attribution, strategy comparisons, walk-forward and prospective holdout services exist in `core/outcome_feedback.py`, `core/strategy_comparison.py`, and `core/strategy_lab.py`. Promotion requires qualified evidence. | Only 3 US closed outcomes and 0 India outcomes; no qualified cost-aware out-of-sample sample. AI-unavailable and rejected candidates are not performance evidence. | Accumulate traceable, cost-qualified paper episodes, then evaluate chronological holdouts. Keep promotion advisory/manual. |
| Failure visibility | **PARTIAL; implementation added here** | Before this audit, status retained only the latest tick; an idle `MARKET_CLOSED` could obscure why the loop had stopped. | Root cause could not be recovered from the API snapshot alone; the observed loop was stopped with three failures and stale protection/continuity evidence. | This change records redacted `phase`, `exception_type` and stable `reason_code` in existing `system_events`, adds authenticated `/system/events`, and shows the latest persisted errors in Health. It is code-only until a separately controlled restart. |

## Runtime and database evidence

Read-only checks on 2026-11-25 observed:

- Dashboard `8501`, US API `8000`, India API `8001` and Ollama `11434` responded; Ollama listed `qwen3:8b`.
- Both APIs reported `DEGRADED`. US `/paper/loop` reported `STOPPED_AFTER_FAILURES`, three consecutive failures and `entries_enabled=false`. The last displayed action was `MARKET_CLOSED`; that is not a sufficient explanation for the earlier failure streak.
- US `paper_auto_us.db`: 6 historical orders, 6 fills, 0 open positions, 3 closed outcomes; last order Oct 29 and last complete cycle Oct 30. Closed outcomes and latest P&L snapshot both total -137.20 USD. Costs on those outcomes are zero.
- The latest US autonomous research record (Nov 24) was `PARTIAL`, with shortlist `AI_UNAVAILABLE` / `AI_PROVIDER_ERROR: AIUnavailable`. The currently reachable Ollama model does not retroactively make that run successful.
- India `paper_india.db`: latest personal research record (Nov 25) is `FAILED`, with 6 instruments, 0 accepted; stored reasons include unknown session and unknown data quality, and five development instruments are non-tradable. No India auto cycles, orders, fills, positions or closed outcomes were present.
- The running India API still reported Twelve Data while the current India launch task selects Yahoo. Its configuration is stale relative to the task file. This audit did not restart it.

## Changes made in this audit

- `src/stockmarket/core/paper_loop.py:345`: retain a bounded in-memory failure history and emit redacted failure events for tick, recovery and startup-recovery errors. Exception text is not included in these events.
- `src/stockmarket/api/bootstrap.py:1017`: persist those events in the existing `system_events` table. No schema migration is required.
- `src/stockmarket/api/app.py:1382`: add authenticated read-only `GET /system/events`.
- `src/stockmarket/dashboard/app.py:1176`: show the latest paper-loop failure code and persisted system errors on Health.
- `src/stockmarket/core/paper_loop.py:106`: anchor scan intervals to the configured market's local open, so India :15 opens and US daylight-saving time do not shift strategy scan slots relative to the session.
- The live API and dashboard processes have not loaded this code. Their old status and database history remain the only observed runtime evidence until an operator-controlled restart; this audit does not claim that the new diagnostics have been exercised.
- No provider calls, orders, balances, operational database writes, process restarts or tests were performed by this audit.

## Sample isolated acceptance workflow (not executed)

The repository has fixture suites that can be used later without using operator
state: `tests/test_paper_end_to_end.py`, `tests/test_autonomous_paper_trading.py`,
`tests/test_paper_lifecycle.py`, `tests/test_outcome_feedback.py`,
`tests/test_dashboard_paper_activity.py`, `tests/test_india_readiness.py`,
`tests/test_protective_monitor.py`, and `tests/test_paper_mvp_reliability.py`.
Use a disposable SQLite database, injected fixed clock, deterministic bars and
quotes, mock structured AI output, and the existing paper broker. Trace one
eligible BUY and one explicitly short-eligible SHORT from shortlist to strategy,
risk, pending stop, fill, protective exit, outcome and dashboard. Include a
HOLD/no-trade case and prove malformed AI, stale quotes, quota exhaustion,
holiday/DST, partial fill, duplicate request, restart recovery and slow research
cannot bypass gates or block independent protection. None of those fixture
results counts as a live-session feed check or profitable paper sample.

## Windows startup and runtime acceptance

Use the VS Code tasks in `.vscode/tasks.json` after confirming the selected
interpreter and local services. Do not launch a second task against a database
that already has a worker.

1. **US** — `Start US Paper Auto-Loop API` (API `127.0.0.1:8000`; requires fresh
   Twelve Data quota evidence and local `qwen3:8b`); only after reviewing feed,
   continuity, quota and protective readiness.
2. **India** — `Start Personal Research API` (API `127.0.0.1:8001`; Yahoo
   observations, `PERSONAL_RESEARCH=true`; no India orders).
3. **Dashboard** — `Start platform PAPER dashboard` (`127.0.0.1:8501`; routes
   to the separate US and India APIs).

Separate US acceptance requires a regular session, current provider evidence,
confirmed capacity allocation, observed advancing quotes, two successful
protective-monitor cycles, healthy recovery, explicit active entry policy,
and end-to-end paper cycle evidence. Entries must stay blocked until those
independent gates pass. India acceptance additionally requires reviewed XNSE and
XBOM calendars, verified listing/provider mapping and entitlements, explicit INR
cash, approved fees/taxes/slippage and short eligibility, a data-only Kite feed
adapter with bounded use, and clean isolated paper recovery. No live trading is
included in either acceptance path.

## Test record

Tests executed for this audit: **0**. The user requested that testing be skipped.
Pass/fail/skip counts are therefore not applicable. Existing test files were
inspected by name only; historical test totals in earlier audit documents were
not rerun and are not presented as current validation.

## US failure investigation and provider alternatives (2026-11-25)

Read-only recheck of the running US API during its reported regular session:

- `/health` was `DEGRADED`; the last market-data update was Nov 24 20:59 UTC,
  about 18.5 hours old. The live provider circuit showed closed, which is not
  evidence of a successful fresh quote.
- `/paper/loop` was `STOPPED_AFTER_FAILURES` with 3 failures and
  `entries_enabled=false`. `operator_entries_enabled=true`, so the operator
  pause was not the cause. The latest tick deferred research with
  `US_MONITORING_CAPACITY` blockers; no protective positions or pending orders
  existed.
- The protective monitor had 416 consecutive failures, 0 consecutive successes,
  `last_error=MONITORING_STALE`, and its last success was Nov 24 21:03 UTC. The
  API summarized the underlying failure as `DATA_UNAVAILABLE`. Read-only
  inspection of the retained US stderr log found the repeated concrete
  exception: `DataUnavailable: US_QUOTA_OR_ISOLATED_ALLOCATION_UNCONFIRMED`
  (including Nov 25 11:22 UTC and 15:28 UTC). `USMonitoringFeed._reserve` raises
  this before sending a Twelve Data quote request whenever its quota snapshot
  is stale. When flat, the SPY continuity probe is treated as a monitoring
  request only if quota evidence is current, so it cannot refresh feed
  continuity after the UTC-day rollover.
- The audit chain records automatic `KILL_SWITCH_TRIGGERED` with
  `SYSTEM_HEALTH_FAILURE` on Nov 24 20:55 UTC when health was `DOWN`. A later
  `KILL_SWITCH_RESET` says recovery was clean and confirms entries remained
  blocked by stale feed/quota/protection. Clearing that latch did not clear the
  loop's separate three-failure stop.
- Authenticated `GET /system/events` returned 404, proving the running API has
  not loaded the diagnostic endpoint in this workspace. The `system_events`
  table had no rows. The direct cause of today's feed/monitor failure is stale
  quota evidence; the exact original tick error that tripped the three-failure
  stop remains unrecorded by the old running version. The upstream provider
  itself was not queried after the local quota guard began rejecting requests,
  so its current availability/entitlement still needs a controlled check.
- The latest saved autonomous research run remains `AI_UNAVAILABLE` from Nov 24;
  current health says local AI is available. This is a separate research
  reliability issue, not the immediate protective-feed blocker. The latest
  completed paper cycle on Oct 30 had ten `AI_INVALID` candidate results and
  submitted zero orders.

### Provider choices

| Market | Option | Fit and trade-offs | Configuration or code still needed |
|---|---|---|---|
| US | Keep Twelve Data | Already integrated for bars and REST quotes. The recorded Basic profile is 8 credits/minute and 800/day. The launch task divides the daily allowance into 679 US plus 121 India credits, leaving effectively no discretionary capacity. The provider's pricing documentation lists higher API limits/no daily cap on paid plans, but current `DATA_UNAVAILABLE` is too generic to conclude that buying a plan would fix the problem. | First obtain a fresh `/api_usage` preflight (one provider credit), confirm account entitlement for configured US exchanges and symbols, and observe advancing timestamps for SPY. Consider higher quota only if those checks show limit exhaustion. The application has no Twelve Data WebSocket adapter; its streaming mode remains unsupported. |
| US | Alpaca market data | Official WebSocket and REST feeds. Free live feed is IEX only; consolidated SIP is a separately entitled feed. IEX is insufficient as a substitute for consolidated market coverage when validating quotes across a broad US stock universe. | New feed adapter, account credentials/subscription and explicit feed selection; preserve the internal paper broker. Verify the relevant data-use terms and entitlement before rollout. |
| India | Upstox Analytics market data | Official read-only Analytics Token supports market-data and WebSocket APIs, is documented as one-year validity, and cannot place/modify/cancel orders. This reduces daily token operations for a data-only India paper feed. | New Upstox adapter, instrument-key mapping, entitlement/terms review and freshness/continuity acceptance. The currently deployed app does not use this provider. |
| India | Complete existing Kite integration | Repository has a dormant Kite REST client, usage tracking and instrument cache; Kite documents streaming quotes and historical candles. This has the best code reuse, but the documented access token expires at 6 a.m. the next day. | Add the missing market-data REST/WebSocket adapter, token renewal/login operations, verified instruments and calendar. |

### Recommended sequence

1. The launch task refreshes `/api_usage` at startup, but stores the evidence
   only in process environment. It becomes invalid at UTC midnight; a process
   left running across that boundary does not refresh it. Before a controlled
   restart, persist an operator entry pause, run the startup preflight (one
   Twelve Data credit), then verify two consecutive protective-monitor
   successes and fresh advancing quotes. Boot success alone is not feed
   readiness. A supervised daily refresh or runtime quota-refresh path is
   required for continuous multi-day operation.
2. For the immediate US path, diagnose Twelve Data entitlement and transport
   with a bounded, operator-approved preflight and one controlled live-session
   SPY quote check. Persist specific redacted provider error codes before the
   next autonomous restart. Increase quota only if usage evidence proves
   capacity is the cause.
3. For a durable two-market design, keep provider choice market-specific: US
   Alpaca SIP (if entitled) and India Upstox Analytics WebSocket (if an account
   is available) are viable alternatives for fresh monitoring. Reuse the
   existing Kite work instead if the user has Zerodha and prefers daily
   authentication over a new provider integration. The internal paper broker
   remains responsible for simulated orders/fills.
4. Do not enable India order simulation until its independent reviewed exchange
   calendar, verified instrument map, provider feed, explicit INR cash, cost
   model and short rules are accepted. A fresh clock/session is necessary but
   does not waive those gates.

Sources checked (official provider documentation): [Twelve Data API usage and
credit limits](https://twelvedata.com/docs/advanced/batch-requests), [Twelve
Data plans](https://twelvedata.com/pricing), [Alpaca real-time stock
feeds](https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data),
[Alpaca IEX versus SIP](https://docs.alpaca.markets/us/docs/market-data-faq),
[Upstox Analytics Token](https://upstox.com/developer/api-documentation/announcements/analytics-token/),
[Upstox V3 market data feed](https://upstox.com/developer/api-documentation/v3/get-market-data-feed/),
[Kite WebSocket](https://kite.trade/docs/connect/v3/websocket/), [Kite
historical data](https://kite.trade/docs/connect/v3/historical/), and [Kite
session token lifetime](https://kite.trade/docs/connect/v3/user/).

### Quota refresh implementation and current rollout state

- On Nov 25 2026, a single authenticated Twelve Data `/api_usage` request using
  the configured `secrets/twelvedata_api_key.txt` returned HTTP 200, Basic,
  8 credits/minute, 4/800 daily credits used, and timestamp 16:00:30 UTC. The
  request succeeded; the API key was not printed or persisted. The refresh cost
  one provider credit.
- `TwelveDataProvider.get_api_usage()` now supports authenticated quota reads
  without placing the key in the URL. The US monitoring feed refreshes stale
  quota evidence before its next quote, derives the daily baseline from the
  shared local ledger, and limits failures to three attempts per UTC date with
  15-minute spacing. Status reports refresh attempts, last success and a
  redacted error code. This prevents the midnight evidence expiry from
  permanently blocking a process that remains running.
- The earlier report that Python 3.11 was missing was incorrect. The base
  interpreter and project venv both report Python 3.11.9 when invoked with the
  required host permission; the restricted shell could not execute the base
  interpreter, which caused the misleading error. VS Code tasks also depended
  on its cached `${command:python.interpreterPath}` selection. The workspace now
  points to `.venv/Scripts/python.exe`, and task commands call that interpreter
  directly with valid PowerShell separators.
- On Nov 25 2026 at 16:12 UTC, the US paper API was restarted from the existing
  account task after persisting an operator pause on automatic entries. Its
  first new quote succeeded, health returned `OK`, the paper loop returned to
  `RUNNING`, and the protective supervisor recorded a healthy check. Entry
  readiness remained blocked by feed continuity/current-minute capacity and
  the intentional operator pause. No live trading was enabled and no database
  was reset. Tests remain skipped at the user's request.

### OpenAI key rollout (Nov 25, 2026; supersedes earlier rollout status)

- The user added an OpenAI key in the ignored file `secrets/New_apikEY`. Its
  value was never printed or committed. A non-billable `/v1/models` request
  confirmed the key can access `gpt-6-luna`.
- The US automatic-paper and India research tasks now select
  `https://api.openai.com/v1`, `gpt-6-luna`, strict structured output, and the
  provided key file. Startup checks model access without generating tokens.
  Per-process AI use is capped at 150,000 tokens; OpenAI completion requests
  use `max_completion_tokens` and Luna's `reasoning_effort=none`.
- Session research now allows up to two retries after `AI_UNAVAILABLE` or
  `AI_INVALID`, spaced by 15 minutes, and uses distinct persisted run keys.
  The US API was restarted on this configuration. No paid completion request
  was issued during rollout.
- At 19:09 UTC (00:39 IST Nov 26), the loop was running in PAPER mode with live
  trading disabled, automatic entries enabled, and per-order validation as the
  only readiness requirement. The temporary operator pause was removed after
  feed capacity and protective monitoring recovered. However, the current US
  research run had remained `RUNNING/SCANNING` since 19:00 UTC, with no
  candidates and no AI shortlist; orders still numbered six historical fills
  from October, with no open position. OpenAI `/models` access is verified, but
  no paid completion had been issued. This confirms the main remaining blocker
  is completing fresh research in time for the five-minute opportunity window,
  not the paper execution toggle.
