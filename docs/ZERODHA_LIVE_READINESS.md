# Zerodha India trading readiness

**Decision: NO-GO for sandbox and all real execution modes.** Offline implementation and mock checks do not establish broker, market-data, regulatory or operational readiness. No Zerodha account was accessed, no broker endpoint or real order was used, and no operational database or running service was changed during this work. Safe defaults remain `INDIA_EXECUTION_MODE=PAPER`, `KITE_BROKER_ENABLED=false`, `LIVE_TRADING_ENABLED=false`, `LIVE_AUTO_ENABLED=false`, and `INDIA_LIVE_ENTRIES_PAUSED=true`.

## Implemented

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
