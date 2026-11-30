# Platform Architecture

## Product objective

Build an international market-research and algorithmic-execution platform. AI is the research and strategy-selection intelligence layer: it interprets market/news context, ranks opportunities, recommends a deterministic strategy to evaluate, and explains its reasoning. AI is not an execution authority.

Deterministic strategies produce structured signals. Signal aggregation combines validated evidence. `RiskEngine` makes the final deterministic pre-trade decision, and `OrderManager` owns order lifecycle and submission. Paper is the supported execution mode; live trading remains disabled and unsupported until an explicitly approved implementation supplies a concrete broker adapter and passes all safety gates.

## Authoritative target flow

```text
Instrument registry
    -> universe selection
    -> market session/calendar
    -> market-data providers and quality checks
    -> cheap deterministic filters and preliminary Top-N ranking
    -> technical / news / fundamental / sentiment inputs
    -> market-regime analysis
    -> AI research and opportunity ranking
    -> AI strategy recommendation
    -> deterministic strategy signal
    -> signal aggregation
    -> explainable, ranked TradeProposal (advisory; no risk approval)
    -> explicit paper acceptance with automatic risk-based sizing
       (or an explicitly supervised manual-quantity override)
    -> TradingService
    -> serialized sizing / active-order reservations
    -> RiskEngine (final gate)
    -> OrderManager
    -> PaperExecutor / PaperBroker
    -> PortfolioManager
    -> persistence, audit and monitoring
```

## Simplified product scope

The operational product is one persisted scan-to-paper workflow, not a collection
of independent trading agents: discover candidates, research and rank them, run a
registered deterministic strategy, apply the same final risk and order controls,
then monitor and record the result. The phase-specific services below are
durability and safety boundaries in that workflow; they must not become separate
competing entry paths.

For initial PAPER learning, the explicitly opted-in
`PAPER_EXPLORATORY_AUTO_ENTRIES=true` mode may evaluate unvalidated baseline
strategies. It still uses freshness, session, sizing, risk, execution and exit
controls. Exploratory outcomes are observations, not strategy certification.
Keep the validated Strategy Lab promotion path for later evidence-based review;
do not make its holdout requirement a prerequisite to collecting the first
exploratory paper outcomes. Learning in this phase means persisted outcomes and
clear strategy-level reports. Automatic model training, strategy mutation and
promotion remain out of scope.

Market readiness remains independent. The current US task runs a PAPER loop;
the India task is personal research and India order readiness remains blocked
until verified market data, calendars, instrument mapping and INR funding are
available. Do not relax India readiness checks to make the dashboard appear
active.

The Phase 2A scanner ends at deterministic candidate discovery and Top-N. Phase 2B adds timestamped, persisted candidate research snapshots downstream of RESEARCH scans. Phase 2B-F adds snapshot-only AI assessment, deterministic explainable ranking, and registered-strategy selection; it ends at `STRATEGY_SELECTED` or `REJECTED` and never creates a signal, `TradeProposal`, risk decision or order. Phase 2C-1 composes those persisted services into an idempotent, bounded, PAPER-only research run, with durable run/candidate checkpoints, market/calendar and asset-class/strategy allowlists, and restart reuse. Phase 2C-2 generates deterministic signals from persisted selections. Phase 2C-3 consumes only a persisted actionable signal, validates its linked research/run provenance and freshness, sizes it in account currency, applies `RiskEngine`, and persists the decision plus an approved `TradeProposal` only when allowed. Phase 2C-4 adds explicit, one-shot submission of persisted Phase 2C-3 approvals through `TradingService`, `RiskEngine`, `OrderManager`, and the paper broker; deterministic client IDs and the persisted submission claim prevent repeat submission. Phase 2C-5 monitors fill-created positions against the originating proposal's deterministic stop/target levels and creates persisted, idempotent exit proposals, which pass through the same risk/order boundary. Phase 2C-6 persists paper executor orders, attempts and fills for restart reconciliation; retry is permitted only when durable executor state proves that the client order was not accepted. Phase 2C-7 adds a bounded, manually triggered PAPER cycle that composes those existing services with per-candidate checkpoints, idempotency, a scoped expiring lease and explicit recovery. Exit evaluation is quote-triggered in regular sessions; it does not synthesize future bars or create AI-directed orders. Invalid, missing or stale data, unavailable research, insufficient evidence, or rejected risk decisions must produce no entry order. AI failure is not a trade signal or permission to skip a stage. The opt-in, single-process paper loop schedules this same cycle and monitors pending orders/protective exits between scans. Audited entry pause/resume persists across restart without disabling exits or clearing risk gates; automatic prospective reconciliation remains separate from read-only monitoring. Slow active ticks can delay protective monitoring, so this is not a hard-real-time or production-ready scheduler.

### Independent protective monitoring (PAPER only)

This supersedes the serialized between-scan monitoring described above for the
opt-in background loop; direct, non-background callers retain that legacy path.

With `PAPER_AUTO_LOOP=true`, `core/protective_monitor.py` schedules lifecycle
monitoring separately from research. A single-flight worker and deadline observer
report fresh/failed/stalled checks; `TradingService` blocks new entries until
startup recovery and a successful current check are complete. The supervisor
continues protective work through entry pauses and kill switches, using the
existing execution reservation, RiskEngine and idempotent exit proposals.
Execution quotes have a separate bounded-wait provider lane; exits do not fetch
entry-only historical liquidity statistics. Read-only loop/health monitoring
exposes telemetry, not risk approval.

Cycle budgets, item limits and lock admission timeouts are cooperative bounds,
not a hard real-time guarantee. Entries can still hold the shared execution lock,
database transactions can block progress, and Python cannot cancel a running
vendor call safely. Stalls fail entries closed and retain the existing in-flight
execution path instead of creating duplicate workers or exits.

The subsequent execution-isolation increment prepares entry quotes/statistics
outside that lock, freezes metadata and rejects stale or changed snapshots before
current-state sizing and final RiskEngine validation. Portfolio mutation revisions
also invalidate an observed-and-restored (ABA) state. Bounded state projections,
ordinal-aware fill replay, instrument/episode provenance queries and per-decision
evidence transactions replace routine whole-history payload reads. Provider lanes
cap outstanding reads, including timed-out workers. SQLite admission, busy and
statement budgets fail explicitly; they are not one global transaction deadline.
V24 adds replay/provenance indexes, with operator migration still unapplied.
Live execution and model training/promotion remain disabled.

### Protective-exit preparation and validated recovery

The 8782588 successor splits `PaperPositionManager.manage/flatten` into a short
execution-reserved snapshot, provider reads outside the boundary, and an atomic
authoritative pass. An additional lifecycle single-flight lock never waits while
owning the execution lock; duplicate invocations report incomplete/busy. The snapshot
includes position opening time, quantity/side, pending orders and portfolio mutation
revision. Any concurrent mutation discards that pass. Successful quote objects freeze
instrument identity, adapter-callable source, provider timestamp and fetch timestamp;
missing/failed quotes are explicit failures, not values. Quotes are validated before
preparation and again before marking/submitting; current RiskEngine remains final.
Nested lifecycle exit risk/reservation calculations consume the prepared map without
provider fallback. Entry admission is closed throughout preparation and until a
complete successful pass; protective exits remain possible through independent gates.

Durable fill/order projections now compare economic fields as well as identities,
with multiplicity for legacy fills. In-memory order transitions roll back on failed
persistence callbacks; conflicting restored orders require restart/reconciliation.
Replay validates strictly advancing keys, contiguous known fill ordinals, expected
row counts and SQLite local/external change revisions. Oversized histories are
rejected before replay, not truncated. There is no durable portfolio checkpoint:
PnL snapshots and rollback checkpoints do not encode a complete restart state and
cursor transaction. PostgreSQL's existing single-connection adapter has no validated
equivalent revision contract and guarded replay explicitly refuses it.
See [operations](OPERATIONS.md#protective-exit-preparation-and-recovery-validation)
for limitations and opt-in disposable PostgreSQL tests.

## Existing implementation map

| Responsibility | Existing implementation | Integration status |
|---|---|---|
| Domain/instrument definitions | `src/stockmarket/core/models.py`, `markets.py` | Instrument metadata is validated; helper checks cover tick-grid prices and lot/minimum quantities. Market factories inject currency, timezone and local trading hours. |
| Sessions and calendars | `core/market_session.py`, `core/trading_calendar.py`, `core/calendars/` | Time-aware abstractions handle weekdays, explicit holidays, covered-year fail-closed behavior, early closes and recurring intraday pauses. US and Xetra have 2026 calendars; India and future years remain uncovered and fail closed. |
| Market data | `core/data/provider.py`, `mock.py`, `yahoo.py`, `twelvedata.py`, `yahoo_fundamentals.py`, `quality.py`, `resilient.py`, `factory.py` | The active US paper task configures Twelve Data through `ResilientProvider`, subject to quota and quote-quality checks (identity, freshness and instrument tick grid). India currently uses a personal-research task and does not have a validated order-execution data path. Mock and Yahoo adapters are available for research/observation; do not treat their presence as India execution readiness. Quote failures become missing data, which RiskEngine rejects. |
| Instrument universe and scanner | `core/scanner.py`, `core/models.py`, `core/persistence/repositories.py`; authenticated `/universes` and `/scanner/*`; `stockmarket scan` | `Instrument` now carries optional registry metadata and tradability/activity flags. Data-only `UniverseDefinition` values are resolved by an injectable universe provider (default: configured-market instruments in the registry, optionally overridden with validated `SCANNER_UNIVERSES` JSON). The separate scanner applies market/session, instrument, price, liquidity, volatility, history and data-quality gates; computes deterministic currency-relative ranking; limits output to Top-N; and persists runs/candidates in migration V6. A bounded worker pool and per-instrument failure records distinguish COMPLETE/PARTIAL/FAILED. RESEARCH can scan completed historical bars; PAPER candidate generation allows known OPEN/PRE_OPEN/POST_CLOSE sessions and requires a current quality-checked quote. The scanner has no AI, order, broker or risk-approval dependency. |
| Candidate research snapshots | `core/candidate_research.py`, `core/research.py`, `core/regime.py`, `core/persistence/repositories.py`; authenticated `/research/candidates`, `/research/runs/{run_id}`, `/research/snapshots/{snapshot_id}`; `stockmarket research` | Phase 2B accepts persisted RESEARCH scanner runs and selected Top-N candidates, then records canonical as-of snapshots with deterministic momentum, relative-volume and moving-average evidence, the existing regime evaluator, raw source-attributed news, and timestamped fundamental/sector observations when configured. Each component reports AVAILABLE/MISSING/UNAVAILABLE/REJECTED; macro and sentiment are explicitly MISSING until providers exist. Migration V7 persists scanner as-of/selection metadata, research runs, snapshots and evidence. A bounded worker pool and bounded TTL cache constrain work. Historical news and non-point-in-time providers are withheld unless an adapter explicitly declares point-in-time capability. This layer does not invoke AI, create strategy signals, approve risk or submit orders; runs will often be PARTIAL because optional sources are not configured. |
| Snapshot AI assessment and opportunity ranking | `core/ai/candidate_assessment.py`, `core/ai/analyst.py`, `core/ai/schemas.py`, `core/persistence/repositories.py`; authenticated `/research/assessments/*`, `/research/opportunities`; `stockmarket research-assess` and `research-assessment-show` | Explicitly reads persisted snapshots only; supplies no fresh external facts. Validates identity, timezone-aware point-in-time evidence and cited evidence IDs, preserves missing/unavailable/rejected states, and reuses `AIAnalyst.select_strategies()` with the registered strategy catalog. A bounded deterministic 0–100 ranking records component values and risk-flag penalties; it is advisory and is not a probability. Migration V8 persists provider/model/prompt/schema provenance, hashes, input context, strategy validation, lifecycle and ranking. The terminal success state is `STRATEGY_SELECTED`; failures are `REJECTED`. It creates no signals, proposals, risk decisions, orders or broker calls. |
| Autonomous PAPER research orchestrator | `core/autonomous_research.py`, `core/persistence/repositories.py`; authenticated `/research/autonomous*`; `stockmarket research-autonomous*` | Manually triggered bounded composition of RESEARCH scanning, persisted candidate snapshots, and AI assessment/strategy selection. Durable idempotency key/request hash and per-candidate checkpoints support restart reuse; candidate failures are isolated. Market calendar coverage/trading day plus market, asset-class and strategy allowlists are checked; Top-N is capped at 10 and concurrency at 4 (also bounded by lower configured stage limits). Migration V9 records run and candidate state. Explicitly rejects LIVE and ends at `STRATEGY_SELECTED` or `REJECTED`; invokes no strategy evaluation, signal, TradeProposal, sizing, RiskEngine, order, broker, executor or portfolio path. This is a research orchestrator, not autonomous order execution. |
| Autonomous PAPER trading cycle | `core/autonomous_paper_trading.py`, `core/persistence/repositories.py`; authenticated `/paper/cycles*`; `stockmarket paper-cycle*` | Manually triggered, bounded PAPER-only composition of autonomous research, deterministic signals, persisted risk proposals, proposal execution and position-exit services. Durable idempotency, candidate checkpoints/events, an account-scope lease, and explicit recovery support safe restart continuation; candidate failures are isolated and cannot create fallback signals or trades. Every order still passes through `TradingService`/`RiskEngine`; exit management can run while entries are halted. V13 persists paper executor orders/attempts and fill sequence; V14 adds lease ownership and expiry. No scheduler or unattended-operation claim is made. |
| News and AI research | `src/stockmarket/news/`, `core/ai/analyst.py`, `core/ai/schemas.py`, `core/ai/openai_compatible.py`, `core/research.py`, `core/data/yahoo_fundamentals.py`, `core/data/nse_sector_indices.py` | `NewsEvidenceProducer` validates recent instrument-scoped events before analysis. `SectorEvidenceProducer` and `FundamentalEvidenceProducer` accept bounded, timestamped, cited `ResearchObservation` snapshots from provider adapters, validate their instrument, market and freshness, then request a strict AI directional score. Evidence scores are the model score multiplied by its uncalibrated model-reported confidence; this is advisory and not a calibrated forecast. Empty or invalid data yields a warning or a fail-closed pipeline result, never a default score. The opt-in NSE adapter reads the public NSE live-indices endpoint and requires an explicit `NSE_SECTOR_INDEX_MAP` of operator-reviewed NSE symbol→index assignments (`SECTOR_PROVIDER=nse`). Unmapped instruments receive no sector evidence; access can be blocked/rate-limited and failures stop the research request. Membership is not inferred, and the adapter is research-only. An opt-in Yahoo adapter provides only timestamped past earnings-event EPS evidence (`FUNDAMENTAL_PROVIDER=yahoo`); undated profile metrics are excluded. The optional OpenAI-compatible adapter requires an explicitly configured HTTPS endpoint, model and secret key; the bootstrap additionally requires per-market `RESEARCH_SESSIONS` before enabling research. `AIAnalyst.select_strategies()` ranks only caller-supplied deterministic strategy names. |
| News and AI research | `src/stockmarket/news/`, `core/ai/analyst.py`, `core/ai/schemas.py`, `core/ai/openai_compatible.py`, `core/research.py`, `core/data/yahoo_fundamentals.py`, `core/data/nse_sector_indices.py` | `NewsEvidenceProducer` validates recent instrument-scoped events before analysis. The opt-in Finnhub company-news adapter uses timestamped events and sends its key in the `X-Finnhub-Token` header; non-US symbol translations require explicit `FINNHUB_SYMBOL_MAP` entries. Sector/fundamental producers accept bounded, timestamped observations and enforce source identity and freshness. Research scores are multiplied by uncalibrated AI-reported confidence and are advisory only. NSE sector data needs explicit operator-reviewed mappings and is not a guaranteed feed; Yahoo fundamentals are limited to dated reported-EPS events. The OpenAI-compatible provider and explicit per-market `RESEARCH_SESSIONS` remain opt-in. `AIAnalyst.select_strategies()` ranks only caller-supplied deterministic strategy names. |
| Market-intelligence orchestrator | `core/market_intelligence.py`, authenticated `POST /intelligence/opportunities` and `POST /intelligence/proposals/{proposal_id}/submit` | Runs each requested instrument through the existing regime/news/selection/signal/aggregation pipeline at one required `as_of`; ranks actionable `TradeProposal` values by deterministic aggregate confidence, aggregate-score magnitude, then instrument ID. Proposals include timestamped evidence and explanations, and `risk_status` is `NOT_EVALUATED`. Acceptance defaults to automatic sizing through the existing sizing helper; explicit `MANUAL_OVERRIDE` requires an operator-supplied quantity. Proposal payload, one-shot submission claim, sizing mode, outcome and timestamps are persisted. Replays return the recovered order or fail closed for an ambiguous in-progress submission. Unclaimed research contexts remain process-local and require a fresh research run after restart. |
| Deterministic strategies | `core/strategies/base.py`, `core/strategies/orb_vwap.py`; `src/stockmarket/strategy.py` remains a compatibility surface | The platform `Strategy` contract and `OrbVwapStrategy` produce validated domain `Signal` objects from instrument-, session- and time-aware inputs. Long entries are deterministic; shorts require explicit opt-in. Legacy backtest/dashboard callers still use the DataFrame interface and have not been switched. |
| Market regime | `core/regime.py` | A deterministic, provider-independent evaluator classifies recent validated bars as trending up/down, range-bound or high-volatility and returns a bounded directional score plus per-bar volatility. The score can be explicitly supplied as supporting `SignalInputs.regime`; it is not a signal or risk approval. |
| Strategy research pipeline | `core/strategy_pipeline.py`, `core/research.py` | Composes resilient OHLCV retrieval, regime evaluation, optional news/sector/fundamental producers, AI ranking of registered strategies, deterministic strategy evaluation and signal aggregation. All `ResearchEvidence` must be instrument-matched, timestamped, fresh and unique by component; invalid evidence stops the pipeline. `submit_decision()` now fails closed: in-memory research results cannot become orders and must first pass persisted Phase 2C-3 signal sizing/risk evaluation. |
| Signal aggregation | `core/aggregation.py` | Deterministic strategy signals can now be passed directly to aggregation. The signal replaces the caller-supplied technical score, is identity/freshness/pricing checked, is included in the decision hash and explanation, and gates the aggregate from reversing or inventing a strategy direction. Research scores (including optional AI-derived news scores) remain supporting evidence, never standalone authority to submit an order. |
| Risk and sizing | `core/risk.py`, `risk_portfolio.py`, `sizing.py`, `trade_proposals.py` | Phase 2C-3 evaluates a persisted Phase 2C-2 signal with deterministic sizing and the existing RiskEngine, persisting each risk decision and only risk-approved proposals. This separate advisory workflow does not submit or reserve an order and does not mutate portfolio state. Legacy dashboards are not universally routed through the platform RiskEngine. |
| Portfolio and order lifecycle | `core/portfolio.py`, `core/order_management.py`, `core/trading_service.py` | `TradingService` serializes submissions within one process, includes active orders as exposure/cash reservations, and sends risk-checked orders through `OrderManager`. Durable PaperBroker state is reconciled on restart, but portfolio reservations remain process-local; operate a single API worker. |
| Paper broker/execution | `core/brokers.py`, `core/executors.py` | `PaperBroker`/`OrderManager` execute persisted approved proposals through RiskEngine approval, durable executor acceptance/fills, fill replay and portfolio accounting. Stable client IDs prevent duplicate execution; inconsistent executor/order/fill records fail closed. A restored resting order waits for a fresh quote update. No concrete live broker adapter is implemented. |
| Persistence and audit | `core/persistence/`, `core/audit_trail.py`, `core/recovery.py` | Database/repository, hash-chained audit and recovery foundations exist. Proposal submissions, order transitions, paper executor orders/attempts, linked fills, positions, exit proposals/evaluations, and cycle checkpoints/events are persisted. Fills replay to rebuild portfolio state; unknown or inconsistent executor/order/fill state halts new entries rather than triggering a resend. Legacy JSON/CSV state remains separate. |
| API and dashboard | `api/`, `dashboard.py`, `dashboard_simple.py` | Authenticated API supports timestamped opportunity ranking, persisted-signal risk evaluation, PAPER-only proposal submission, a bounded `/paper/cycles` workflow with status/recovery, quote-triggered position exits, and normal orders through `TradingService`/`RiskEngine`. In-memory market-intelligence proposals are not executable. Both legacy dashboards fail closed at their order-mutating helpers before changing their separate paper ledgers; their research/backtest displays and old state files are not migrated. AI/news/session settings remain opt-in, and unsupported calendar coverage fails closed. |
| Persisted signal risk evaluation and paper lifecycle | `core/trade_proposals.py`, `core/paper_lifecycle.py`, `core/autonomous_paper_trading.py`, `core/persistence/`, authenticated `/paper/cycles*` and `/paper/positions/manage` | Phase 2C-3 validates stored signal provenance and applies account-currency sizing plus RiskEngine. Phase 2C-4 revalidates approval and current quote/risk before order creation. Phase 2C-5 persists deterministic exit proposals/evaluations and routes exits with `OrderIntent.EXIT`. Phase 2C-6 persists/reconciles executor state and safely retries only proven-absent submissions. Phase 2C-7 composes existing services with durable checkpoints, idempotency, candidate bounds and account-scope locking. Cycle starts and exit monitoring remain explicit/manual; active-order reservations remain process-local, so multi-worker order entry is unsupported. |
| CI and operations | `.github/workflows/ci.yml`, `docs/OPERATIONS.md`, `Dockerfile`, `docker-compose.yml`, `deploy/` | GitHub Actions runs the unit suite, Bandit and pip-audit. Operations guidance covers local and Compose setup, required secrets, explicit schema migration, backup/restore, and known limitations. The Compose deployment remains a single-process, loopback-bound paper setup; it is not production/live readiness. |

## Single-authority rules

1. For new order-producing platform code, use `TradingService` as the entry boundary. It evaluates the proposal through `RiskEngine`, then delegates lifecycle handling to `OrderManager`; do not submit directly to a broker or executor.
2. `core/order_management.py` and `core/executors.py` are the current order-lifecycle and executor modules.
3. `core/orders.py` and `core/execution.py` are retained compatibility implementations used by existing tests and exposed through explicit `Legacy*` aliases. Do not extend these as a second platform pipeline; migrate any callers deliberately and preserve compatibility until removal is approved.
4. Strategies return structured domain signals; AI returns validated research data or recommendations. Neither is an order source.
5. `RiskEngine` is the final deterministic entry gate. UI, AI, aggregation scores and API handlers cannot override its rejection.
6. `OrderManager` owns order state transitions and idempotency. Executors/brokers handle execution only after a risk-approved request reaches that boundary.
7. `PortfolioManager` and repositories own platform portfolio/accounting state. Legacy dashboard file formats remain supported only as legacy paths until migrated explicitly.
8. Live execution remains disabled. The API bootstrap's paper wiring is not evidence of a working live path.
9. `TradingService` serialization and order reservations are process-local. Multi-worker operation is unsupported until cross-process reservations are implemented and tested.
10. The market scanner only discovers, filters and ranks candidates. PAPER scan mode labels candidate generation; it does not place paper orders or authorize entries. Risk and execution remain downstream.

## Global-market boundary

Market-specific behavior belongs in market definitions, instrument definitions and trading calendars, not in strategies, scanner rules or risk logic. Keep identity, optional provider/exchange identifiers, asset class, currency, timezone, tick/lot constraints, activity and trading status explicit. `Instrument.is_valid_price()` and `Instrument.is_valid_order_quantity()` expose instrument-constraint checks; order-creating and approval services must apply them at the appropriate boundary. `TradingCalendar` treats regular sessions as half-open (open included, close excluded); a pause interval `[start, end)` closes at `start` and reopens at `end`. Unknown calendar years are non-trading days. Preserve India support; do not assume a single market's hours, holidays or currency apply globally. Missing calendar or instrument facts must fail closed when they affect a trading decision. The scanner keeps turnover in native currency and only compares liquidity by relative rank within the same currency; it does not apply implicit FX conversion.

## Integration sequence

Continue incrementally from the existing October platform layer:

1. Phase 2A establishes global instrument/universe scanning; Phase 2B persists timestamped source evidence for accepted RESEARCH candidates.
2. Phase 2B-F adds snapshot-only AI assessment, deterministic opportunity ranking and selection from registered strategies, stopping before signal generation and execution.
3. Phase 2C-1 makes the existing RESEARCH-to-strategy-selection workflow resumable and idempotent under bounded PAPER-only orchestration.
4. Phase 2C-2 separately generates timestamped deterministic signals from persisted selections. It reuses the registered strategy contract and persists provenance/idempotency in V10; it fails closed on stale/future inputs, unknown strategy versions, unavailable sessions/calendars and invalid market data. It does not create proposals or autonomous paper orders; RiskEngine remains the final gate in downstream workflows.
5. Phase 2C-3 evaluates persisted signals and persists risk-approved proposals in V11; Phase 2C-4 submits those approvals through the deterministic PAPER risk/order path; Phase 2C-5 monitors and routes deterministic stop/target exits. Phase 2C-6 persists executor state and fill sequences for restart reconciliation, failing closed on discrepancies. Phase 2C-7 supplies a bounded, manually triggered PAPER cycle with durable candidate checkpoints, idempotency, explicit recovery and scoped leases. Neither service is a scheduler or evidence of unattended readiness; unresolved order/fill state halts entries.
6. Migrate legacy ORB/VWAP backtest/dashboard callers deliberately, preserving their existing behavior behind a compatibility adapter and regression tests.
7. Add and validate real provider adapters and source-to-instrument/sector mappings for the new sector/fundamental producer contracts; the core does not supply vendor data.
8. Configure an approved OpenAI-compatible endpoint and explicit session definitions for the API research endpoint; keep it advisory and do not couple research requests to order submission.
9. Continue evolving the API-backed dashboard carefully; proposal acceptance is now explicit and RiskEngine-gated, while legacy dashboard workflows and local state remain separate.
10. Expand service/integration tests, then CI and deployment validation.

Do not implement the full pipeline as one rewrite. Do not enable live trading or claim production readiness as a result of architecture scaffolding alone.
