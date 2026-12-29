"""FastAPI application. Handlers only authenticate, validate and delegate; business rules live in core."""

from __future__ import annotations

import hmac
import json
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from ..core.audit_trail import AuditContext, reconstruct
from ..core.api_contract import DASHBOARD_CONTRACT_VERSION, DASHBOARD_FEATURES
from ..core.candidate_research import CandidateResearchService
from ..core.ai.candidate_assessment import (
    CandidateAssessmentError,
    CandidateAssessmentService,
)
from ..core.ai.market_audit_learning import audit_learning_receipt
from ..core.autonomous_research import (
    AutonomousResearchError,
    AutonomousResearchService,
    IdempotencyConflict,
)
from ..core.executors import LIVE_CONFIRMATION_PHRASE, LiveTradingRefused, TradingMode
from ..core.kill_switch import KillSwitchError
from ..core.markets import UnknownMarket
from ..core.market_watch import MarketWatch
from ..core.observability import HealthMonitor
from ..core.order_management import IdempotencyConflict, InvalidOrderTransition, OrderManagerError, UnknownOrder
from ..core.paper_lifecycle import (
    PaperLifecycleError,
    PaperPositionManager,
    PaperProposalExecutionService,
)
from ..core.paper_diagnostics import paper_diagnostics
from ..core.paper_experiment import PaperExperimentService
from ..core.strategies.base import strategy_parameters, strategy_parameters_hash
from ..core.strategies.india_intraday import INDIA_INTRADAY_SETUPS, US_INTRADAY_SETUPS
from ..core.personal_research import PersonalResearchService
from ..core.autonomous_paper_trading import (
    AutonomousPaperCycleError,
    AutonomousPaperTradingService,
)
from ..core.market_session import MarketSession
from ..core.market_intelligence import (
    MarketIntelligenceOrchestrator,
    ProposalSubmissionContext,
)
from ..core.models import Instrument
from ..core.persistence import Store, to_json
from ..core.recovery import RecoveryError
from ..core.scanner import MarketScanner, ScanPersistenceError, UnknownUniverse
from ..core.signal_generation import SignalGenerationService
from ..core.trade_proposals import TradeProposalService
from ..core.security import Secret
from ..core.strategy_lab import StrategyLabService, StrategyLabError
from ..core.strategy_ranking import StrategyRankingService
from ..core.strategy_comparison import StrategyComparisonService
from ..core.prospective_evidence import ProspectiveEvidenceService
from ..core.outcome_feedback import OutcomeFeedbackService
from ..core.data.provider import DataProviderError
from ..core.india_live import IndiaExecutionSettings
from ..core.india_live_ledger import IndiaLiveLedgerError
from ..core.india_manual_research import evaluate_watch, journal, record_fill
from ..core.india_publisher import publisher_reconciliation
from ..core.settings import AppSettings
from ..core.strategy_pipeline import StrategyResearchPipeline
from ..core.trading_service import (
    AmbiguousTradeIntent, OrderTicket, TradingService, UnknownInstrument,
    summarize_trades,
)
from .schemas import (
    PaperExperimentBody,
    WatchInstrumentBody,
    StrategyLabProposalBody,
    StrategyLabEvaluationBody,
    StrategyLabTransitionBody,
    StrategyComparisonBody,
    ProspectiveDatasetBody,
    PersonalResearchBody,
    CandidateResearchRunBody,
    AutonomousPaperCycleBody,
    AutonomousResearchRunBody,
    KillResetBody,
    KillTriggerBody,
    OpportunityRunBody,
    OrderBody,
    ProposalSubmitBody,
    IndiaLiveApprovalDecisionBody,
    IndiaPriorDayEntryEvidenceBody,
    IndiaPriorSessionExposureEvidenceBody,
    IndiaCandidateWatchBody,
    IndiaLiveConfirmedChargesBody,
    ResearchRunBody,
    ResumeBody,
    PaperLoopControlBody,
    SignalGenerationBody,
    TradeProposalRiskBody,
    ScannerRunBody,
)


class IndiaManualFillBody(BaseModel):
    symbol: str = Field(pattern=r"^[A-Z0-9&-]{1,32}$")
    side: str = Field(pattern=r"^(BUY|SELL)$")
    quantity: int = Field(gt=0, le=100)
    price: float = Field(gt=0, le=1000000, allow_inf_nan=False)
    operator_reference: str = Field(min_length=1, max_length=100)


@dataclass(slots=True)
class ApiContext:
    settings: AppSettings
    paper: TradingService
    live: TradingService | None
    store: Store
    health: HealthMonitor
    api_token: Secret | None = None
    gate: Any = None
    recovery: Any = None
    markets: Any = None
    readiness: Any = None
    kill_switch: Any = None
    monitor: Any = None
    market_data: Any = None
    instruments: Mapping[str, Instrument] = field(default_factory=dict)
    research_pipeline: StrategyResearchPipeline | None = None
    research_sessions: Mapping[str, MarketSession] = field(
        default_factory=dict)
    market_intelligence: MarketIntelligenceOrchestrator | None = None
    scanner: MarketScanner | None = None
    candidate_research: CandidateResearchService | None = None
    candidate_assessment: CandidateAssessmentService | None = None
    autonomous_research: AutonomousResearchService | None = None
    signal_generation: SignalGenerationService | None = None
    trade_proposals: TradeProposalService | None = None
    paper_proposal_execution: PaperProposalExecutionService | None = None
    paper_position_manager: PaperPositionManager | None = None
    autonomous_paper_trading: AutonomousPaperTradingService | None = None
    personal_research: PersonalResearchService | None = None
    personal_research_mode: bool = False
    instrument_discovery: Mapping[str, Any] = field(default_factory=dict)
    paper_loop: Any = None
    monitoring_capacity: Any = None
    outcome_feedback: OutcomeFeedbackService | None = None
    strategy_lab: StrategyLabService | None = None
    strategy_ranking: StrategyRankingService | None = None
    prospective: ProspectiveEvidenceService | None = None
    market_watch: MarketWatch | None = None
    india_readiness: Any = None
    india_execution_settings: IndiaExecutionSettings | None = None
    india_live_ledger: Any = None
    india_live_executor: Any = None
    india_live_monitor: Any = None
    india_candidate_watch: Any = None
    worker_lease: Any = None
    auto_monitor_interval: float | None = None

    @property
    def primary(self) -> TradingService:
        return self.live or self.paper

    @property
    def mode(self) -> str:
        return TradingMode.LIVE.value if self.live else TradingMode.PAPER.value


INDIA_PRODUCTION_RELEASE_BLOCKERS = (
    "production broker validation of prior-session protection recovery remains pending",
    "production broker validation of protective-gap and target-timeout recovery remains pending",
)


def _plain(value: Any) -> Any:
    return json.loads(to_json(value))


def create_app(ctx: ApiContext) -> FastAPI:
    app = FastAPI(title="Trading Platform API", version="0.1.0")
    proposal_contexts: OrderedDict[str,
                                   ProposalSubmissionContext] = OrderedDict()
    proposal_contexts_lock = RLock()
    def shutdown_paper_services() -> None:
        if ctx.paper_loop is not None:
            ctx.paper_loop.stop()
        stop_feed = getattr(ctx.monitoring_capacity, "stop", None)
        if callable(stop_feed):
            stop_feed()
        if ctx.india_candidate_watch is not None and not ctx.india_candidate_watch.stop():
            raise RuntimeError("India candidate watch did not stop; live ledger remains open")
        if ctx.india_live_monitor is not None:
            stopped = ctx.india_live_monitor.stop()
            if not stopped:
                raise RuntimeError("India monitor did not stop; live ledger remains open")
        if ctx.india_live_executor is not None:
            disconnect = getattr(ctx.india_live_executor.broker, "disconnect", None)
            if callable(disconnect):
                disconnect()
        if ctx.monitor is not None:
            ctx.monitor.stop()
        if ctx.market_data is not None:
            ctx.market_data.close()
        if ctx.market_watch is not None:
            ctx.market_watch.close()
        if ctx.worker_lease is not None:
            ctx.worker_lease.close()
        if ctx.india_live_ledger is not None:
            ctx.india_live_ledger.db.close()

    app.router.add_event_handler("shutdown", shutdown_paper_services)
    if ctx.auto_monitor_interval is not None:
        app.router.add_event_handler("startup", lambda: ctx.monitor.start(ctx.auto_monitor_interval))
    if ctx.paper_loop is not None:
        if ctx.mode != TradingMode.PAPER.value or ctx.live is not None:
            raise RuntimeError("the paper loop may only run with PAPER execution")
        start_feed = getattr(ctx.monitoring_capacity, "start", None)
        if callable(start_feed):
            app.router.add_event_handler("startup", start_feed)
        app.router.add_event_handler("startup", ctx.paper_loop.start)
    if ctx.india_live_monitor is not None:
        def connect_india_live_services() -> None:
            broker = ctx.india_live_executor.broker
            connect = getattr(broker, "connect", None)
            if callable(connect) and not getattr(broker, "is_connected", False):
                connect()
            start_streaming = getattr(broker, "start_streaming", None)
            if callable(start_streaming) and not start_streaming(timeout=15.0):
                raise RuntimeError("KITE_STREAM_STARTUP_FAILED; India entries remain blocked")

        app.router.add_event_handler("startup", connect_india_live_services)
        app.router.add_event_handler("startup", ctx.india_live_monitor.start)
    if ctx.india_candidate_watch is not None:
        app.router.add_event_handler("startup", ctx.india_candidate_watch.start)

    @app.middleware("http")
    async def show_mode(request: Request, call_next):  # the trading mode is never hidden
        path = request.url.path.rstrip("/")
        execution_path = (
            path in {"/paper/orders", "/live/orders", "/paper/positions/manage",
                     "/paper/cycles", "/recovery/resume", "/recovery/reconcile",
                     "/kill-switch/reset", "/kill-switch/trigger"}
            or (path.startswith("/paper/cycles/") and path.endswith("/recover"))
            or (path.startswith("/intelligence/proposals/") and path.endswith("/submit"))
            or (path.startswith("/orders/") and path.endswith("/cancel"))
        )
        if ctx.personal_research_mode and request.method != "GET" and execution_path:
            response = JSONResponse(
                {"detail": "PERSONAL_RESEARCH: recommendations only; execution is disabled"},
                status_code=403)
        else:
            response = await call_next(request)
        response.headers["X-Trading-Mode"] = ctx.mode
        response.headers["X-Application-Mode"] = (
            "PERSONAL_RESEARCH" if ctx.personal_research_mode else ctx.mode)
        return response

    def auth(authorization: str | None = Header(default=None)) -> None:
        if ctx.api_token is None:
            raise HTTPException(
                503, "API token is not configured; protected endpoints are disabled")
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
                token.encode(), ctx.api_token.reveal().encode()):
            raise HTTPException(401, "invalid or missing bearer token", headers={
                                "WWW-Authenticate": "Bearer"})

    def live_guard(x_live_confirm: str | None = Header(default=None)) -> TradingService:
        if ctx.live is None or ctx.settings.execution.mode is not TradingMode.LIVE:
            raise HTTPException(
                403, "live trading is not enabled on this server")
        if x_live_confirm != LIVE_CONFIRMATION_PHRASE:
            raise HTTPException(
                403, "missing or incorrect X-Live-Confirm header")
        return ctx.live

    def submit(service: TradingService, body: OrderBody, actor: str) -> dict[str, Any]:
        fields = body.model_dump()
        audit = fields.pop("audit")
        if audit is not None:
            audit["ai_analysis_ids"] = tuple(audit["ai_analysis_ids"])
            fields["audit"] = AuditContext(**audit)
        ticket = OrderTicket(**fields)
        try:
            result = service.submit(ticket, actor=actor)
        except AmbiguousTradeIntent as exc:
            raise HTTPException(422, str(exc)) from exc
        except UnknownInstrument as exc:
            raise HTTPException(404, f"unknown instrument {exc}") from exc
        except IdempotencyConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except LiveTradingRefused as exc:
            raise HTTPException(403, str(exc)) from exc
        return {"mode": service.mode.value, "duplicate": result.duplicate,
                "order": _plain(result.order), "risk_decision": _plain(result.risk)}

    @app.get("/metrics", dependencies=[Depends(auth)], response_class=PlainTextResponse)
    def metrics() -> str:
        report = ctx.health.report()
        p = ctx.primary.portfolio
        rows = [
            ("trading_up", "", 1), ("trading_health_ok",
                                    "", int(report["status"] == "OK")),
            ("trading_mode_live", "", int(ctx.live is not None)),
            ("trading_halted", "", int(bool(ctx.gate and ctx.gate.halted))),
            ("trading_kill_switch_active", "", int(
                bool(ctx.kill_switch and ctx.kill_switch.active))),
            ("trading_equity", "", p.equity), ("trading_drawdown",
                                               "", p.drawdown), ("trading_daily_pnl", "", p.daily_pnl),
        ]
        if report["market_data_age_seconds"] is not None:
            rows.append(("trading_market_data_age_seconds",
                        "", report["market_data_age_seconds"]))
        rows += [("trading_errors_total", f'{{component="{c}"}}', n)
                 for c, n in report["error_counts"].items()]
        for service in (ctx.paper, ctx.live):
            if service is not None:
                rows.append(("trading_open_orders", f'{{mode="{service.mode.value}"}}', len(
                    service.order_manager.open_orders())))
        return "".join(f"{name}{labels} {value}\n" for name, labels, value in rows)

    @app.get("/market-data/upstox/status", dependencies=[Depends(auth)])
    def upstox_feed_status() -> dict[str, Any]:
        status = getattr(ctx.market_data, "upstox_status", lambda: None)()
        if status is None:
            raise HTTPException(404, "Upstox is not configured")
        return status

    @app.get("/health")
    def health() -> JSONResponse:
        report = ctx.health.report()
        report["dashboard_contract"] = {
            "version": DASHBOARD_CONTRACT_VERSION, "features": list(DASHBOARD_FEATURES)}
        report["trading_mode"] = ctx.mode
        report["application_mode"] = "PERSONAL_RESEARCH" if ctx.personal_research_mode else ctx.mode
        report["execution_enabled"] = not ctx.personal_research_mode
        report["instrument_count"] = len(
            ctx.personal_research.instruments if ctx.personal_research else ctx.instruments)
        report["ai_research_configured"] = ctx.candidate_assessment is not None
        if (getattr(ctx.monitoring_capacity, "name", None) == "alpaca"
                or (ctx.signal_generation is not None and set(ctx.signal_generation.strategies) == {"ai_plan"})):
            report["paper_decision_mode"] = "AI_LED"
        if ctx.settings.data_provider == "upstox":
            report["upstox_market_data"] = True
        at = datetime.fromisoformat(report["timestamp"])
        worker = ctx.india_readiness.status() if ctx.india_readiness is not None else None
        sessions = {}
        if ctx.markets is not None:
            for market in ctx.settings.markets:
                mic = None
                if (market == "IN" and worker
                        and worker.get("execution_market") == market and worker.get("india")):
                    mic = worker["india"][0]["instrument_id"].split(":", 1)[0]
                sessions[market] = ctx.markets.get(market).phase(at, mic).value
        report["paper_worker"] = worker
        capacity = ctx.monitoring_capacity.status() if ctx.monitoring_capacity is not None else None
        report["monitoring_capacity"] = _plain(capacity)
        blockers = []
        if capacity is not None:
            blockers.extend(capacity["blockers"])
        execution_market = worker["execution_market"] if worker else (
            ctx.paper_loop.settings.market if ctx.paper_loop is not None else ctx.settings.markets[0])
        if worker and execution_market == "IN" and worker["india_status"] == "BLOCKED":
            report["execution_enabled"] = False
        if sessions.get(execution_market) != "REGULAR":
            blockers.append("NO_REGULAR_MARKET_SESSION")
        regular_session = sessions.get(execution_market) == "REGULAR"
        fresh = report["checks"]["market_data"]["healthy"]
        report["execution_data_status"] = {
            "market": execution_market,
            "session": sessions.get(execution_market, "UNKNOWN"),
            "status": ("FRESH" if fresh else
                       "MISSING_OR_STALE_DURING_SESSION" if regular_session else
                       "MISSING_OR_STALE_OUTSIDE_SESSION"),
            "source_timestamp": report.get("last_market_data_timestamp"),
            "age_seconds": report.get("market_data_age_seconds"),
            "entry_data_ready": bool(regular_session and fresh),
            "detail": (
                "Stored data is not refreshed by this status request. During the selected market's "
                "verified regular session, each entry needs a fresh provider quote and final risk "
                "validation. A closed market is not repaired by switching markets or retimestamping data."),
        }
        if worker and execution_market == "IN":
            blockers.extend(sorted({reason for row in worker["india"] for reason in row["blockers"]}))
            if not worker["india"]:
                blockers.append("NO_REGISTERED_INDIA_INSTRUMENTS")
        if not report["checks"]["market_data"]["healthy"]:
            blockers.append("MISSING_OR_STALE_EXECUTION_DATA")
        blockers.extend(f"{name.upper()}_UNHEALTHY" for name, check in report["checks"].items()
                        if name != "market_data" and not check["healthy"])
        if ctx.gate is not None and ctx.gate.halted:
            blockers.append(ctx.gate.blocked_reason())
        if ctx.personal_research_mode:
            blockers.append("PERSONAL_RESEARCH_EXECUTION_DISABLED")
        if ctx.paper_loop is not None and not ctx.paper_loop.status()["entries_enabled"]:
            blockers.append("AUTOMATIC_ENTRIES_DISABLED")
        report["paper_readiness"] = {
            "status": "BLOCKED" if blockers else "PER_ORDER_VALIDATION_REQUIRED",
            "sessions": sessions, "blockers": blockers,
            "execution_market": execution_market,
            "risk_approval": False,
            "detail": "Read-only status, not order authorization. Closed-session or stale prices "
                      "are never refreshed by changing timestamps. Each order needs its own fresh "
                      "validated quote, sizing and final RiskEngine approval.",
        }
        return JSONResponse(report, status_code=200 if report["status"] != "DOWN" else 503)

    @app.get("/paper/monitoring-capacity", dependencies=[Depends(auth)])
    def monitoring_capacity() -> Any:
        if ctx.monitoring_capacity is None:
            raise HTTPException(503, "US Twelve Data monitoring-capacity gate is not configured")
        return _plain(ctx.monitoring_capacity.status())

    @app.get("/paper/market-readiness", dependencies=[Depends(auth)])
    def market_readiness() -> Any:
        if ctx.india_readiness is None:
            raise HTTPException(503, "paper market readiness is not configured")
        return _plain(ctx.india_readiness.status())

    def watch_service() -> MarketWatch:
        if ctx.market_watch is None:
            raise HTTPException(503, "market watch is not configured")
        return ctx.market_watch

    @app.get("/market-watch/markets", dependencies=[Depends(auth)])
    def watch_markets() -> Any:
        return _plain(watch_service().profiles())

    @app.get("/market-watch/instruments", dependencies=[Depends(auth)])
    def watch_search(market: str = Query(min_length=1, max_length=16),
                     q: str = Query(default="", max_length=128),
                     after: str = Query(default="", max_length=128),
                     limit: int = Query(default=50, ge=1, le=100)) -> Any:
        try:
            return _plain(watch_service().search(market.upper(), q, after=after, limit=limit))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/watchlist", dependencies=[Depends(auth)])
    def watchlist(market: str = Query(min_length=1, max_length=16)) -> Any:
        try:
            return _plain(watch_service().rows(market.upper()))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/watchlist", dependencies=[Depends(auth)])
    def watch_add(body: WatchInstrumentBody) -> Any:
        try:
            watch_service().add(body.instrument_id)
            return {"instrument_id": body.instrument_id, "execution": "NOT_SUBMITTED"}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/watchlist/remove", dependencies=[Depends(auth)])
    def watch_remove(body: WatchInstrumentBody) -> Any:
        try:
            watch_service().remove(body.instrument_id)
            return {"instrument_id": body.instrument_id, "execution": "NOT_SUBMITTED"}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/market-watch/refresh", dependencies=[Depends(auth)])
    def watch_refresh(market: str = Query(min_length=1, max_length=16)) -> Any:
        try:
            return _plain(watch_service().refresh(market.upper()))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/india/manual/research", dependencies=[Depends(auth)])
    def india_manual_research() -> dict[str, Any]:
        if "IN" not in ctx.settings.markets:
            raise HTTPException(404, "India is disabled")
        watch = watch_service()
        provider = watch.providers.get("IN")
        # The existing mock feed is permitted for software validation.
        if provider is not None and provider.name != "mock":
            provider = None
        rows = []
        now = datetime.now(timezone.utc)
        for item in watch.rows("IN"):
            instrument = ctx.instruments.get(item["instrument_id"])
            if instrument is None or instrument.exchange != "XNSE":
                continue
            rows.append(evaluate_watch(instrument, provider, ctx.markets, now,
                                       slippage_bps=ctx.settings.risk.max_slippage_bps))
        return {"candidates": rows, "execution": "NOT_SUBMITTED", "publisher_enabled": False}

    @app.get("/india/manual/publisher/{approval_id}", dependencies=[Depends(auth)])
    def india_publisher_reconciliation(
        approval_id: str, stop_order_id: str | None = Query(default=None, max_length=64),
        exit_limit: float | None = Query(default=None, gt=0, le=1000000),
    ) -> dict[str, Any]:
        if "IN" not in ctx.settings.markets or ctx.india_live_ledger is None:
            raise HTTPException(404, "India Publisher reconciliation is unavailable")
        approval = ctx.india_live_ledger.get_approval(approval_id)
        if approval is None:
            raise HTTPException(404, "Unknown India approval")
        executor = ctx.india_live_executor
        snapshot = getattr(executor.broker, "publisher_snapshot", None) if executor else None
        if snapshot is None:
            raise HTTPException(503, "Read-only Kite snapshot is unavailable")
        try:
            orders, trades, personal = snapshot()
            return publisher_reconciliation(approval, orders, trades, personal_symbols=personal,
                                            stop_order_id=stop_order_id, exit_limit=exit_limit)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, "Read-only Kite snapshot is unavailable") from exc

    @app.get("/india/manual/fills", dependencies=[Depends(auth)])
    def india_manual_fills() -> dict[str, Any]:
        if "IN" not in ctx.settings.markets:
            raise HTTPException(404, "India is disabled")
        return {"fills": journal(ctx.store.audit)}

    @app.post("/india/manual/fills", dependencies=[Depends(auth)])
    def india_manual_fill(body: IndiaManualFillBody) -> dict[str, Any]:
        if "IN" not in ctx.settings.markets or f"XNSE:{body.symbol}" not in ctx.instruments:
            raise HTTPException(404, "Unknown NSE instrument")
        try:
            return record_fill(ctx.store, **body.model_dump())
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/markets", dependencies=[Depends(auth)])
    def markets() -> dict[str, Any]:
        if ctx.personal_research_mode and ctx.personal_research is not None:
            profiles = ctx.personal_research.market_profiles.status()["profiles"]
            return {"trading_mode": ctx.mode, "markets": [
                {**profile, "phase": profile["session"],
                 "instruments": sum(
                     instrument.market == profile["market"]
                     for instrument in ctx.personal_research.instruments.values())}
                for profile in profiles
            ]}
        rows = ctx.store.instruments.list()
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["market"]] = counts.get(r["market"], 0) + 1
        now = datetime.now(timezone.utc)
        out = []
        for m in ctx.settings.markets:
            row: dict[str, Any] = {"market": m,
                                   "instruments": counts.get(m, 0)}
            if ctx.markets is not None:
                definition = ctx.markets.get(m)
                row.update(phase=definition.phase(now).value, currency=definition.currency,
                           timezone=definition.timezone, calendar_covered=definition.is_covered(
                               now.astimezone(ZoneInfo(definition.timezone)).date()))
            out.append(row)
        return {"trading_mode": ctx.mode, "markets": out}

    @app.get("/markets/status", dependencies=[Depends(auth)])
    def market_status(
        selected_market: str = Query(default="AUTO", min_length=1, max_length=16),
    ) -> dict[str, Any]:
        if ctx.personal_research is None:
            raise HTTPException(503, "personal market profiles are not configured")
        try:
            result = ctx.personal_research.market_profiles.status(selected_market)
        except UnknownMarket as exc:
            raise HTTPException(404, "unknown market") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return _plain({
            **result,
            "ai_status": "CONFIGURED" if ctx.personal_research.assessment else "CONFIGURATION_MISSING",
            "execution": "NOT_SUBMITTED",
        })

    @app.get("/instruments", dependencies=[Depends(auth)])
    def instruments(market: str | None = Query(default=None, max_length=16)) -> list[dict[str, Any]]:
        return _plain([
            row for row in ctx.store.instruments.list(market.upper() if market else None)
            if row["market"] in (
                ctx.personal_research.markets.codes()
                if ctx.personal_research_mode and ctx.personal_research else ctx.settings.markets)])

    @app.get("/research/personal/status", dependencies=[Depends(auth)])
    def personal_status() -> dict[str, Any]:
        return {
            "mode": "PERSONAL_RESEARCH" if ctx.personal_research_mode else ctx.mode,
            "configured": ctx.personal_research is not None,
            "discovery": dict(ctx.instrument_discovery),
            "instrument_count": len(
                ctx.personal_research.instruments if ctx.personal_research else ctx.instruments),
            "provider": ctx.market_data.name if ctx.market_data else "NOT_CONFIGURED",
            "ai_status": "CONFIGURED" if ctx.candidate_assessment else "CONFIGURATION_MISSING",
            "sessions": list(ctx.research_sessions),
            "strategies": list(ctx.personal_research.strategies) if ctx.personal_research else [],
            "execution": "NOT_SUBMITTED",
            "empty_reason": None if (
                ctx.personal_research.instruments if ctx.personal_research else ctx.instruments
            ) else "EMPTY_REGISTRY: configure an instrument master and restart API",
        }

    @app.get("/research/personal/diagnostics/{instrument_id}", dependencies=[Depends(auth)])
    def personal_diagnostics(instrument_id: str, as_of: datetime | None = None) -> dict[str, Any]:
        if ctx.personal_research is None:
            raise HTTPException(503, "personal research service is not configured")
        try:
            return _plain(ctx.personal_research.diagnostics(instrument_id, as_of))
        except KeyError as exc:
            raise HTTPException(404, "unknown instrument") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/research/personal/runs", dependencies=[Depends(auth)])
    def personal_run(body: PersonalResearchBody) -> dict[str, Any]:
        if ctx.personal_research is None:
            raise HTTPException(503, "personal research service is not configured")
        try:
            return ctx.personal_research.run(**body.model_dump())
        except UnknownUniverse as exc:
            raise HTTPException(404, "unknown universe") from exc
        except UnknownMarket as exc:
            raise HTTPException(404, "unknown market") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/research/personal/runs", dependencies=[Depends(auth)])
    def personal_runs(limit: int = Query(default=10, ge=1, le=100)) -> list[dict[str, Any]]:
        return ctx.store.personal_research.recent(limit)

    @app.get("/research/personal/runs/{run_id}", dependencies=[Depends(auth)])
    def personal_run_detail(run_id: str) -> dict[str, Any]:
        result = ctx.store.personal_research.get(run_id)
        if result is None:
            raise HTTPException(404, "unknown personal research run")
        return result

    @app.get("/universes", dependencies=[Depends(auth)])
    def universes() -> list[dict[str, Any]]:
        if ctx.scanner is None:
            raise HTTPException(503, "market scanner is not configured")
        output = []
        for definition in ctx.scanner.list_universes():
            _, instruments = ctx.scanner.get_universe(definition.universe_id)
            output.append({
                "universe": _plain(definition),
                "instrument_count": len(instruments),
            })
        return output

    @app.get("/universes/{universe_id}", dependencies=[Depends(auth)])
    def universe(universe_id: str) -> dict[str, Any]:
        if ctx.scanner is None:
            raise HTTPException(503, "market scanner is not configured")
        try:
            definition, instruments = ctx.scanner.get_universe(universe_id)
        except UnknownUniverse as exc:
            raise HTTPException(
                404, f"unknown universe {universe_id!r}") from exc
        return {"universe": _plain(definition), "instrument_count": len(instruments)}

    @app.post("/scanner/scan", dependencies=[Depends(auth)])
    def run_scan(body: ScannerRunBody) -> dict[str, Any]:
        if ctx.scanner is None:
            raise HTTPException(503, "market scanner is not configured")
        try:
            return _plain(ctx.scanner.scan(
                body.universe_id, body.mode, top_n=body.top_n, as_of=body.as_of,
            ))
        except UnknownUniverse as exc:
            raise HTTPException(
                404, f"unknown universe {body.universe_id!r}") from exc
        except ScanPersistenceError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/scanner/runs/{scan_id}", dependencies=[Depends(auth)])
    def scanner_run(scan_id: str) -> dict[str, Any]:
        run = ctx.store.scanner_runs.get(scan_id)
        if run is None:
            raise HTTPException(404, f"unknown scan run {scan_id!r}")
        return _plain(run)

    @app.get("/scanner/candidates", dependencies=[Depends(auth)])
    def scanner_candidates(
        scan_id: str = Query(min_length=1, max_length=64),
        accepted_only: bool = False,
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> list[dict[str, Any]]:
        if ctx.store.scanner_runs.get(scan_id) is None:
            raise HTTPException(404, f"unknown scan run {scan_id!r}")
        return _plain(ctx.store.scanner_runs.candidates(
            scan_id, accepted_only=accepted_only, limit=limit, offset=offset,
        ))

    @app.post("/research/candidates", dependencies=[Depends(auth)])
    def run_candidate_research(body: CandidateResearchRunBody) -> dict[str, Any]:
        if ctx.candidate_research is None:
            raise HTTPException(503, "candidate research is not configured")
        try:
            run, snapshots = ctx.candidate_research.run_scan(
                body.scan_id, as_of=body.as_of, limit=body.limit)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "research_only": True,
            "execution": "NOT_SUBMITTED",
            "risk_status": "NOT_EVALUATED",
            "run": _plain(run),
            "snapshots": [_plain(snapshot) for snapshot in snapshots],
        }

    @app.post("/research/autonomous", dependencies=[Depends(auth)])
    def run_autonomous_research(body: AutonomousResearchRunBody) -> dict[str, Any]:
        if ctx.autonomous_research is None:
            raise HTTPException(503, "autonomous research is not configured")
        try:
            return ctx.autonomous_research.run(
                body.universe_id,
                idempotency_key=body.idempotency_key,
                mode=body.mode,
                as_of=body.as_of,
                top_n=body.top_n,
            )
        except IdempotencyConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except AutonomousResearchError as exc:
            raise HTTPException(422, str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.get("/research/autonomous/{run_id}", dependencies=[Depends(auth)])
    def get_autonomous_research(run_id: str) -> dict[str, Any]:
        if ctx.autonomous_research is None:
            raise HTTPException(503, "autonomous research is not configured")
        with getattr(ctx.store.db, "read_snapshot", nullcontext)():
            result = ctx.autonomous_research.get_run(run_id)
        if result is None:
            raise HTTPException(404, "unknown autonomous research run")
        return result

    @app.get("/research/session", dependencies=[Depends(auth)])
    def session_research() -> Any:
        if ctx.paper_loop is None or ctx.autonomous_research is None:
            return {"status": "NOT_SCHEDULED", "research_only": True, "execution": "NOT_SUBMITTED",
                    "reason": "No automatic single-market research worker is configured"}
        loop = ctx.paper_loop
        latest = loop.status().get("research") or {}
        latest_id = latest.get("run_id")
        with getattr(ctx.store.db, "read_snapshot", nullcontext)():
            run = ctx.autonomous_research.get_run(latest_id) if latest_id else None
            if run is not None:
                request = run["payload"].get("request") or {}
                scope = request.get("session_shortlist") or {}
                zone = ZoneInfo(ctx.markets.get(loop.settings.market).timezone)
                if (scope.get("market") != loop.settings.market
                        or scope.get("session") != loop.clock().astimezone(zone).date().isoformat()):
                    run = None
            if run is None:
                run = ctx.autonomous_research.get_session_run(loop.settings.universe_id, loop.settings.market)
        if run is None:
            return {"status": "NOT_RUN", "market": loop.settings.market,
                    "reason": "No persisted research shortlist for the current market session",
                    "research_only": True, "execution": "NOT_SUBMITTED"}
        with getattr(ctx.store.db, "read_snapshot", nullcontext)():
            linked = next((
                row for row in ctx.store.autonomous_paper_cycles.recent(50)
                if row["payload"].get("research_run_id") == run["run_id"]), None)
            paper_cycle = (ctx.autonomous_paper_trading.get_run(linked["run_id"])
                           if linked is not None and ctx.autonomous_paper_trading is not None else None)
        return _plain({
            "market": loop.settings.market,
            "status": ((run["payload"].get("shortlist") or {}).get("status", "RUNNING")
                       if run["status"] not in {"RUNNING", "RECOVERING"} else "RUNNING"),
            "run": run, "entry_blocker": loop.entry_blocker(),
            "paper_cycle": paper_cycle,
            "detail": "AI ranking and research-only signals never authorize orders. "
                      "An actual paper cycle must independently revalidate evidence, data, strategy and risk.",
        })

    @app.post(
        "/research/autonomous/{run_id}/candidates/{candidate_id}/signal",
        dependencies=[Depends(auth)],
    )
    def generate_research_signal(
        run_id: str,
        candidate_id: str,
        body: SignalGenerationBody,
    ) -> dict[str, Any]:
        if ctx.signal_generation is None:
            raise HTTPException(503, "signal generation is not configured")
        try:
            result = ctx.signal_generation.generate(
                run_id, candidate_id, evaluation_as_of=body.evaluation_as_of)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return _plain(result)

    @app.get(
        "/research/autonomous/{run_id}/candidates/{candidate_id}/signal",
        dependencies=[Depends(auth)],
    )
    def get_research_signal(run_id: str, candidate_id: str) -> dict[str, Any]:
        if ctx.signal_generation is None:
            raise HTTPException(503, "signal generation is not configured")
        candidate = ctx.store.autonomous_research.get_candidate(
            run_id, candidate_id)
        if candidate is None:
            raise HTTPException(404, "unknown autonomous research candidate")
        result = ctx.store.signal_generations.latest_for_candidate(
            run_id, candidate["instrument_id"])
        if result is None:
            raise HTTPException(
                404, "no signal generation result for candidate")
        return _plain(result["payload"])

    @app.post(
        "/research/autonomous/{run_id}/candidates/{candidate_id}/risk",
        dependencies=[Depends(auth)],
    )
    def evaluate_research_signal_risk(
        run_id: str,
        candidate_id: str,
        body: TradeProposalRiskBody,
    ) -> dict[str, Any]:
        if ctx.trade_proposals is None:
            raise HTTPException(
                503, "trade proposal risk evaluation is not configured")
        try:
            return _plain(ctx.trade_proposals.evaluate(
                run_id, candidate_id,
                evaluation_as_of=body.evaluation_as_of,
            ))
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(
        "/research/autonomous/{run_id}/candidates/{candidate_id}/risk",
        dependencies=[Depends(auth)],
    )
    def get_research_signal_risk(
        run_id: str,
        candidate_id: str,
    ) -> dict[str, Any]:
        if ctx.trade_proposals is None:
            raise HTTPException(
                503, "trade proposal risk evaluation is not configured")
        candidate = ctx.store.autonomous_research.get_candidate(
            run_id, candidate_id)
        if candidate is None:
            raise HTTPException(404, "unknown autonomous research candidate")
        result = ctx.trade_proposals.get_latest(
            run_id, candidate["instrument_id"])
        if result is None:
            raise HTTPException(
                404, "no persisted risk evaluation for candidate")
        return _plain(result)

    @app.get("/research/runs/{run_id}", dependencies=[Depends(auth)])
    def get_candidate_research_run(run_id: str) -> dict[str, Any]:
        if ctx.candidate_research is None:
            raise HTTPException(503, "candidate research is not configured")
        row = ctx.store.research_runs.get_run(run_id)
        if row is None:
            raise HTTPException(404, "unknown research run")
        return {
            "run": row["payload"],
            "snapshots": [
                item["payload"]
                for item in ctx.store.research_runs.snapshots(run_id)
            ],
        }

    @app.get("/research/snapshots/{snapshot_id}", dependencies=[Depends(auth)])
    def get_candidate_research_snapshot(snapshot_id: str) -> dict[str, Any]:
        if ctx.candidate_research is None:
            raise HTTPException(503, "candidate research is not configured")
        row = ctx.store.research_runs.get_snapshot(snapshot_id)
        if row is None:
            raise HTTPException(404, "unknown research snapshot")
        return {
            "snapshot": row["payload"],
            "evidence": [
                item["payload"]
                for item in ctx.store.research_runs.evidence(snapshot_id)
            ],
        }

    @app.post("/research/assessments/{snapshot_id}", dependencies=[Depends(auth)])
    def assess_candidate_snapshot(snapshot_id: str) -> dict[str, Any]:
        if ctx.candidate_assessment is None:
            raise HTTPException(
                503, "AI candidate assessment is not configured")
        try:
            opportunity = ctx.candidate_assessment.assess(snapshot_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except CandidateAssessmentError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "research_only": True,
            "execution": "NOT_SUBMITTED",
            "risk_status": "NOT_EVALUATED",
            "opportunity": _plain(opportunity),
        }

    @app.get("/research/assessments/{assessment_id}", dependencies=[Depends(auth)])
    def get_candidate_assessment(assessment_id: str) -> dict[str, Any]:
        if ctx.candidate_assessment is None:
            raise HTTPException(
                503, "AI candidate assessment is not configured")
        assessment = ctx.candidate_assessment.get_assessment(assessment_id)
        if assessment is None:
            raise HTTPException(404, "unknown AI research assessment")
        return assessment

    @app.get("/research/opportunities", dependencies=[Depends(auth)])
    def list_research_opportunities(
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        if ctx.candidate_assessment is None:
            raise HTTPException(
                503, "AI candidate assessment is not configured")
        return {
            "research_only": True,
            "execution": "NOT_SUBMITTED",
            "risk_status": "NOT_EVALUATED",
            "opportunities": ctx.candidate_assessment.opportunities(
                limit=limit, offset=offset),
        }

    @app.get("/signals", dependencies=[Depends(auth)])
    def signals(limit: int = Query(default=100, ge=1, le=1000)) -> list[dict[str, Any]]:
        return _plain(ctx.store.signals.recent(limit))

    @app.get("/positions", dependencies=[Depends(auth)])
    def positions() -> dict[str, Any]:
        holdings = _plain(list(ctx.primary.portfolio.positions().values()))
        manager = ctx.paper_position_manager
        if ctx.mode == "PAPER" and manager is not None and manager.us_profit_slippage is not None:
            for holding in holdings:
                rows = ctx.store.db.query(
                    """SELECT status, quote_timestamp, payload FROM position_exit_evaluations
                       WHERE instrument_id = ? AND quote_timestamp >= ?
                       ORDER BY quote_timestamp DESC LIMIT 1""",
                    (holding["instrument_id"], holding["opened_at"]))
                if rows:
                    check = rows[0]
                    payload = json.loads(check["payload"])
                    policy = payload.get("profit_exit_policy") or {}
                    holding.update(exit_evaluation=check["status"], exit_checked_at=check["quote_timestamp"],
                                   profit_target=payload.get("target_price"), protective_stop=payload.get("stop_price"),
                                   stop_policy=policy.get("stop_mode"),
                                   partial_profit_fraction=policy.get("partial_fraction", 0))
        return {"trading_mode": ctx.mode, "positions": holdings}

    @app.get("/orders", dependencies=[Depends(auth)])
    def orders(open_only: bool = False) -> list[dict[str, Any]]:
        out = []
        for service in (ctx.paper, ctx.live):
            if service is None:
                continue
            manager = service.order_manager
            for o in (manager.open_orders() if open_only else manager.orders()):
                out.append({"mode": service.mode.value, **_plain(o)})
        return out

    @app.get("/trades", dependencies=[Depends(auth)])
    def trades(limit: int = Query(default=100, ge=1, le=1000)) -> list[dict[str, Any]]:
        return _plain(ctx.store.trades.recent(limit))

    @app.get("/paper/fills", dependencies=[Depends(auth)])
    def paper_fills(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        return {"trading_mode": TradingMode.PAPER.value,
                "fills": _plain(ctx.store.fills.recent(limit))}

    @app.get("/paper/outcomes", dependencies=[Depends(auth)])
    def paper_outcomes(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        with getattr(ctx.store.db, "read_snapshot", nullcontext)():
            return {"trading_mode": TradingMode.PAPER.value,
                    "outcomes": ctx.store.paper_outcomes.recent(limit)}

    @app.get("/strategy-lab/proposals", dependencies=[Depends(auth)])
    def strategy_lab_proposals(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        proposals = ctx.store.strategy_lab.recent(limit)
        if ctx.strategy_lab is not None:
            for proposal in proposals:
                proposal["eligibility"] = ctx.strategy_lab.eligibility(proposal["proposal_id"])
                proposal["executable"] = proposal["lifecycle"]["state"] == "ACTIVE_FOR_PAPER"
                proposal["paper_strategy_name"] = "lab_" + proposal["proposal_id"]
        return {"trading_mode": "PAPER", "monitoring_only": True, "proposals": proposals}

    @app.post("/strategy-lab/proposals/{proposal_id}/transition", dependencies=[Depends(auth)])
    def transition_strategy(proposal_id: str, body: StrategyLabTransitionBody) -> dict[str, Any]:
        if ctx.strategy_lab is None:
            raise HTTPException(503, "AI strategy laboratory is not configured")
        if ctx.personal_research_mode:
            raise HTTPException(403, "paper activation is disabled in personal research mode")
        try:
            with ctx.paper.paper_strategy_change():
                return ctx.strategy_lab.transition(proposal_id, **body.model_dump())
        except KeyError as exc:
            raise HTTPException(404, "unknown strategy proposal") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/strategy-lab/proposals", dependencies=[Depends(auth)])
    def propose_strategy(body: StrategyLabProposalBody) -> dict[str, Any]:
        if ctx.strategy_lab is None:
            raise HTTPException(503, "AI strategy laboratory is not configured")
        try:
            return ctx.strategy_lab.propose(body.snapshot_id)
        except KeyError as exc:
            raise HTTPException(404, "unknown research snapshot") from exc
        except (StrategyLabError, CandidateAssessmentError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/strategy-lab/proposals/{proposal_id}/evaluate", dependencies=[Depends(auth)])
    def evaluate_strategy(proposal_id: str, body: StrategyLabEvaluationBody) -> dict[str, Any]:
        if ctx.strategy_lab is None:
            raise HTTPException(503, "AI strategy laboratory is not configured")
        try:
            return ctx.strategy_lab.evaluate(proposal_id, **body.model_dump())
        except KeyError as exc:
            raise HTTPException(404, "unknown strategy proposal") from exc
        except DataProviderError as exc:
            raise HTTPException(503, f"historical data unavailable: {exc.code}") from exc
        except (StrategyLabError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/strategy-lab/proposals/{proposal_id}/holdout", dependencies=[Depends(auth)])
    def register_strategy_holdout(proposal_id: str, body: StrategyLabEvaluationBody) -> dict[str, Any]:
        if ctx.strategy_lab is None:
            raise HTTPException(503, "AI strategy laboratory is not configured")
        try:
            return ctx.strategy_lab.register_holdout(
                proposal_id, **body.model_dump(exclude={"evaluation_kind"}))
        except KeyError as exc:
            raise HTTPException(404, "unknown strategy proposal") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/paper/strategy-performance", dependencies=[Depends(auth)])
    def paper_strategy_performance() -> dict[str, Any]:
        # Read the same decision clock; monitoring never processes fills or calls AI.
        service = ctx.outcome_feedback
        if service is None:
            raise HTTPException(503, "Paper outcome feedback is not configured")
        as_of = service.clock()
        shortlist = getattr(ctx.autonomous_research, "codex_shortlist", None)
        lesson_reader = getattr(shortlist, "india_watch_lessons", None)
        with getattr(ctx.store.db, "read_snapshot", nullcontext)():
            result = {"trading_mode": TradingMode.PAPER.value, "as_of": as_of.isoformat(),
                      "performance": service.performance(as_of)}
            if lesson_reader is not None:
                result["india_watch_learning"] = lesson_reader(as_of)
            us_synthetic = ctx.paper_loop is not None and ctx.paper_loop.progressive_us_universe_size > 0
            if us_synthetic or (ctx.trade_proposals is not None
                                and ctx.trade_proposals.sizing_limits.allocation is not None):
                registered = ctx.signal_generation.strategies if ctx.signal_generation is not None else {}
                allowed = (ctx.autonomous_research.settings.strategy_allowlist
                           if ctx.autonomous_research is not None else ())
                catalog = US_INTRADAY_SETUPS if us_synthetic else INDIA_INTRADAY_SETUPS
                result["active_strategies"] = [name for name in allowed if name in registered
                                               and name in {"orb_vwap", *catalog}]
                result["by_strategy"] = [row for row in service.performance(as_of, by_strategy=True)
                                         if row["market"] == ("US" if us_synthetic else "IN")]
            return result

    @app.post("/strategy-lab/comparisons", dependencies=[Depends(auth)])
    def compare_strategies(body: StrategyComparisonBody) -> dict[str, Any]:
        if ctx.strategy_lab is None:
            raise HTTPException(503, "strategy laboratory is not configured")
        if ctx.mode != TradingMode.PAPER.value:
            raise HTTPException(403, "strategy comparison is available only in PAPER mode")
        try:
            return StrategyComparisonService(ctx.strategy_lab).compare(**body.model_dump())
        except DataProviderError as exc:
            raise HTTPException(503, f"historical data unavailable: {exc.code}") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/strategy-lab/comparisons/{comparison_id}", dependencies=[Depends(auth)])
    def strategy_comparison(comparison_id: str) -> dict[str, Any]:
        report = ctx.store.strategy_lab.comparison(comparison_id)
        if report is None:
            raise HTTPException(404, "unknown strategy comparison")
        return {"trading_mode": "PAPER", "monitoring_only": True, **report}

    @app.get("/strategy-lab/comparisons/{comparison_id}/data", dependencies=[Depends(auth)])
    def strategy_comparison_data(comparison_id: str) -> dict[str, Any]:
        report = ctx.store.strategy_lab.comparison(comparison_id)
        if report is None:
            raise HTTPException(404, "unknown strategy comparison")
        data = ctx.store.strategy_lab.comparison_data(report["data_hash"])
        if data is None:
            raise HTTPException(503, "comparison data snapshot unavailable")
        return {"trading_mode": "PAPER", "monitoring_only": True, **data}

    @app.get("/intelligence/prospective/decisions", dependencies=[Depends(auth)])
    def prospective_decisions(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        try:
            return {"trading_mode": "PAPER", "monitoring_only": True,
                    "decisions": ctx.store.prospective.decisions()[-limit:]}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/intelligence/prospective/decisions/{decision_id}", dependencies=[Depends(auth)])
    def prospective_decision(decision_id: str) -> dict[str, Any]:
        if ctx.prospective is None:
            raise HTTPException(503, "prospective evidence is not configured")
        try:
            return {"trading_mode": "PAPER", "monitoring_only": True,
                    **ctx.prospective.observation(decision_id)}
        except KeyError as exc:
            raise HTTPException(404, "unknown prospective decision") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/intelligence/prospective/reconcile", dependencies=[Depends(auth)])
    def reconcile_prospective() -> dict[str, Any]:
        if ctx.prospective is None or ctx.mode != "PAPER":
            raise HTTPException(503, "prospective PAPER evidence is not configured")
        try:
            return ctx.prospective.reconcile()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/intelligence/prospective/readiness", dependencies=[Depends(auth)])
    def prospective_readiness() -> dict[str, Any]:
        if ctx.prospective is None:
            raise HTTPException(503, "prospective evidence is not configured")
        try:
            return {"monitoring_only": True, **ctx.prospective.readiness()}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/intelligence/prospective/datasets", dependencies=[Depends(auth)])
    def prospective_dataset(body: ProspectiveDatasetBody) -> dict[str, Any]:
        if ctx.prospective is None or ctx.mode != "PAPER":
            raise HTTPException(503, "prospective PAPER evidence is not configured")
        try:
            return ctx.prospective.create_dataset(**body.model_dump())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/intelligence/prospective/datasets/{manifest_id}", dependencies=[Depends(auth)])
    def prospective_manifest(manifest_id: str) -> dict[str, Any]:
        try:
            result = ctx.store.prospective.manifest(manifest_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "unknown prospective dataset")
        return {"monitoring_only": True, **result}

    @app.get("/paper/strategy-rankings", dependencies=[Depends(auth)])
    def strategy_rankings() -> dict[str, Any]:
        if ctx.strategy_ranking is None:
            raise HTTPException(503, "strategy ranking measurements are not configured")
        return dict(ctx.strategy_ranking.measurements())

    @app.get("/portfolio", dependencies=[Depends(auth)])
    def portfolio() -> dict[str, Any]:
        p = ctx.primary.portfolio
        allocation_state = {}
        proposals = ctx.trade_proposals
        if proposals is not None and (allocation := proposals.sizing_limits.allocation) is not None:
            allocation_state["capital_allocation"] = allocation.as_mapping()
            reference = next((i for i in ctx.instruments.values() if i.market == "IN"), None)
            if reference is not None:
                account = proposals._account_context(reference, datetime.now(timezone.utc), include_market_stats=False)
                if isinstance(account, dict):
                    provenance = account["provenance"]
                    allocation_state["capital_allocation"].update(
                        available_cash_inr=account["available_cash"],
                        reserved_cash_inr=provenance["reserved_cash_from_open_orders"]
                        + provenance["proposal_reserved_cash"] + provenance["short_collateral"],
                    )
        return _plain({
            "trading_mode": ctx.mode, "base_currency": p.base_currency, "equity": p.equity,
            "cash": p.cash, "cash_base": p.cash_base, "realized_pnl": p.realized_pnl,
            "unrealized_pnl": p.unrealized_pnl, "fees": p.fees, "slippage": p.slippage,
            "gross_exposure": p.gross_exposure, "net_exposure": p.net_exposure,
            "sector_exposure": p.sector_exposure(), "currency_exposure": p.currency_exposure(),
            "peak_equity": p.peak_equity, "drawdown": p.drawdown,
            "daily_pnl": p.daily_pnl, "monthly_pnl": p.monthly_pnl, **allocation_state})

    @app.get("/performance", dependencies=[Depends(auth)])
    def performance() -> dict[str, Any]:
        return _plain({"trading_mode": ctx.mode, "trades": summarize_trades(ctx.store.trades.recent(1000)),
                       "latest_pnl_snapshot": ctx.store.pnl.latest()})

    @app.post("/research", dependencies=[Depends(auth)])
    def run_research(body: ResearchRunBody) -> dict[str, Any]:
        if ctx.research_pipeline is None:
            raise HTTPException(
                503, "strategy research pipeline is not configured")
        instrument = ctx.instruments.get(body.instrument_id)
        if instrument is None:
            raise HTTPException(404, "unknown instrument")
        session = ctx.research_sessions.get(instrument.market)
        if session is None:
            raise HTTPException(
                503, f"market session is not configured for {instrument.market}")
        as_of = body.as_of or datetime.now(timezone.utc)
        if ctx.markets is not None:
            try:
                market = ctx.markets.get(instrument.market)
            except UnknownMarket as exc:
                raise HTTPException(
                    503, f"market calendar is unavailable for {instrument.market}") from exc
            market_date = as_of.astimezone(ZoneInfo(market.timezone)).date()
            if not market.is_exchange_covered(market_date, instrument.exchange):
                raise HTTPException(
                    503, f"market calendar is not covered for {instrument.exchange} "
                    f"in {market_date.year}")
            if not market.calendar_for(instrument.exchange).is_trading_day(market_date):
                raise HTTPException(
                    422, f"research date is not a trading day for {instrument.market}")
        try:
            evidence = tuple(
                item.to_domain(instrument.instrument_id) for item in body.evidence)
            result = ctx.research_pipeline.run(
                instrument, session, as_of=as_of, research_evidence=evidence)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "trading_mode": ctx.mode,
            "status": result.status.value,
            "reason": result.reason,
            "instrument_id": instrument.instrument_id,
            "as_of": as_of.isoformat(),
            "regime": _plain(result.regime) if result.regime is not None else None,
            "selection": _plain(result.selection) if result.selection is not None else None,
            "signal": _plain(result.strategy_signal)
            if result.strategy_signal is not None else None,
            "decision": _plain(result.decision) if result.decision is not None else None,
            "research_evidence": [
                {
                    "instrument_id": item.instrument_id,
                    "component": item.component,
                    "score": item.score,
                    "observed_at": item.observed_at.isoformat(),
                    "source": item.source,
                    "history_trades": item.history_trades,
                    "max_age_seconds": item.max_age.total_seconds()
                    if item.max_age is not None else None,
                }
                for item in result.research_evidence
            ],
            "research_warnings": list(result.research_warnings),
            "bar_count": len(result.bars) if result.bars is not None else 0,
            "latest_bar_at": result.bars.index[-1].isoformat()
            if result.bars is not None and not result.bars.empty else None,
        }

    @app.post("/intelligence/opportunities", dependencies=[Depends(auth)])
    def rank_opportunities(body: OpportunityRunBody) -> dict[str, Any]:
        if ctx.market_intelligence is None:
            raise HTTPException(
                503, "market intelligence service is not configured")
        if ctx.mode != TradingMode.PAPER.value:
            raise HTTPException(
                403, "market-intelligence proposals are available only in PAPER mode")
        now = datetime.now(timezone.utc)
        if body.as_of > now:
            raise HTTPException(422, "as_of must not be in the future")

        candidates: list[tuple[Instrument, MarketSession]] = []
        for instrument_id in body.instrument_ids:
            instrument = ctx.instruments.get(instrument_id)
            if instrument is None:
                raise HTTPException(
                    404, f"unknown instrument {instrument_id!r}")
            session = ctx.research_sessions.get(instrument.market)
            if session is None:
                raise HTTPException(
                    503, f"market session is not configured for {instrument.market}")
            if ctx.markets is not None:
                try:
                    market = ctx.markets.get(instrument.market)
                except UnknownMarket as exc:
                    raise HTTPException(
                        503, f"market calendar is unavailable for {instrument.market}") from exc
                market_date = body.as_of.astimezone(
                    ZoneInfo(market.timezone)).date()
                if not market.is_exchange_covered(market_date, instrument.exchange):
                    raise HTTPException(
                        503, f"market calendar is not covered for {instrument.exchange} "
                        f"in {market_date.year}")
                if not market.calendar_for(instrument.exchange).is_trading_day(market_date):
                    raise HTTPException(
                        422, f"research date is not a trading day for {instrument.market}")
            candidates.append((instrument, session))

        try:
            result = ctx.market_intelligence.run(
                candidates, as_of=body.as_of)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        with proposal_contexts_lock:
            for submission_context in result.submission_contexts:
                proposal_id = submission_context.proposal.proposal_id
                proposal_contexts.pop(proposal_id, None)
                proposal_contexts[proposal_id] = submission_context
            while len(proposal_contexts) > 1000:
                proposal_contexts.popitem(last=False)
        return {
            "trading_mode": TradingMode.PAPER.value,
            "execution": "NOT_SUBMITTED",
            "risk_status": "NOT_EVALUATED",
            "as_of": result.as_of.isoformat(),
            "generated_at": result.generated_at.isoformat(),
            "ranking_method": (
                "deterministic aggregate confidence descending; "
                "absolute aggregate score descending; instrument_id ascending"),
            "proposals": [
                {**_plain(item), "intent": item.intent.value} for item in result.proposals],
            "assessments": [_plain(item) for item in result.assessments],
        }

    @app.post(
        "/intelligence/proposals/{proposal_id}/submit",
        dependencies=[Depends(auth)],
    )
    def submit_proposal(proposal_id: str, body: ProposalSubmitBody) -> dict[str, Any]:
        executor = ctx.paper_proposal_execution
        if executor is None or ctx.mode != TradingMode.PAPER.value:
            raise HTTPException(
                503, "persisted paper proposal submission is not configured")
        try:
            result = executor.submit(
                proposal_id,
                operator=body.operator,
                sizing_mode=body.sizing_mode,
                quantity=body.quantity,
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except PaperLifecycleError as exc:
            raise HTTPException(409, str(exc)) from exc
        except InvalidOrderTransition as exc:
            raise HTTPException(409, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        return {
            "trading_mode": TradingMode.PAPER.value,
            "operator": body.operator,
            **_plain(result),
        }

    @app.post("/paper/positions/manage", dependencies=[Depends(auth)])
    def manage_paper_positions() -> dict[str, Any]:
        manager = ctx.paper_position_manager
        if manager is None or ctx.mode != TradingMode.PAPER.value:
            raise HTTPException(
                503, "paper position management is not configured")
        try:
            return _plain(manager.manage())
        except PaperLifecycleError as exc:
            raise HTTPException(409, str(exc)) from exc
        except InvalidOrderTransition as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/paper/cycles", dependencies=[Depends(auth)])
    def run_paper_cycle(body: AutonomousPaperCycleBody) -> dict[str, Any]:
        service = ctx.autonomous_paper_trading
        if service is None or ctx.mode != TradingMode.PAPER.value:
            raise HTTPException(
                503, "autonomous paper trading is not configured")
        try:
            return _plain(service.run(
                body.universe_id,
                idempotency_key=body.idempotency_key,
                operator=body.operator,
                as_of=body.as_of,
                top_n=body.top_n,
            ))
        except AutonomousPaperCycleError as exc:
            raise HTTPException(409, str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/paper/experiments", dependencies=[Depends(auth)])
    def register_paper_experiment(body: PaperExperimentBody) -> dict[str, Any]:
        if ctx.mode != "PAPER" or ctx.settings.execution.mode is not TradingMode.PAPER:
            raise HTTPException(403, "experiments require PAPER mode")
        if ctx.paper_loop is None or ctx.scanner is None or ctx.candidate_assessment is None:
            raise HTTPException(409, "configured single-market paper loop and research are required")
        loop = ctx.paper_loop
        market = ctx.markets.get(loop.settings.market)
        benchmark = ctx.instruments.get(body.benchmark_instrument_id)
        if benchmark is None or benchmark.market != market.code \
                or benchmark.currency != ctx.settings.base_currency or not benchmark.tradable:
            raise HTTPException(422, "benchmark must be a tradable canonical instrument in the account market/currency")
        definition, instruments = ctx.scanner.get_universe(loop.settings.universe_id)
        if tuple(definition.markets) != (market.code,) or not instruments \
                or any(i.market != market.code or i.currency != ctx.settings.base_currency for i in instruments):
            raise HTTPException(409, "experiment requires a nonempty single-market account-currency universe")
        catalog = {
            name: {"version": strategy.version, "parameters": strategy_parameters(strategy),
                   "parameters_hash": strategy_parameters_hash(strategy)}
            for name, strategy in ctx.candidate_assessment.strategies.items()
        }
        if not catalog or any(v["parameters_hash"] is None for v in catalog.values()):
            raise HTTPException(409, "experiment requires versioned strategy configuration fingerprints")
        runtime = _plain({
            "mode": "PAPER", "single_market": True, "market": market.code,
            "timezone": market.timezone, "currency": ctx.settings.base_currency,
            "universe": definition, "instrument_ids": sorted(i.instrument_id for i in instruments),
            "benchmark": benchmark, "strategy_baselines": catalog,
            "loop": asdict(loop.settings), "risk": asdict(ctx.settings.risk),
            "selection_mode": "EXPLORATORY_UNVALIDATED" if loop.cycles.exploratory else "VALIDATED_AUTOMATIC",
            "market_data_provider": ctx.settings.data_provider,
            "market_data_routes": ctx.settings.data_provider_routes,
            "ai_model_version": ctx.candidate_assessment.model_version,
            "ai_provider": ctx.candidate_assessment.analyst.provider_name,
            "cost_policy_status": "NOT_INDEPENDENTLY_CERTIFIED",
        })
        try:
            return PaperExperimentService(
                ctx.store, mode=TradingMode.PAPER, clock=loop.clock,
            ).register(
                experiment_id=body.experiment_id, start_date=body.start_date,
                duration_days=body.duration_days, operator=body.operator,
                acceptance_policy_ref=body.acceptance_policy_ref, runtime=runtime)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/paper/experiments/{experiment_id}", dependencies=[Depends(auth)])
    def paper_experiment_status(experiment_id: str) -> dict[str, Any]:
        if ctx.mode != "PAPER":
            raise HTTPException(403, "experiments require PAPER mode")
        try:
            return PaperExperimentService(
                ctx.store, mode=TradingMode.PAPER,
                clock=ctx.paper_loop.clock if ctx.paper_loop is not None else
                lambda: datetime.now(timezone.utc),
            ).status(experiment_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/paper/cycles", dependencies=[Depends(auth)])
    def paper_cycles(
        limit: int = Query(default=50, ge=1, le=500),
        unfinished_only: bool = False,
    ) -> list[dict[str, Any]]:
        if ctx.autonomous_paper_trading is None:
            raise HTTPException(
                503, "autonomous paper trading is not configured")
        rows = (
            ctx.store.autonomous_paper_cycles.unfinished()
            if unfinished_only
            else ctx.store.autonomous_paper_cycles.recent(limit)
        )
        return _plain(rows[:limit])

    @app.get("/paper/loop", dependencies=[Depends(auth)])
    def paper_loop_status() -> dict[str, Any]:
        if ctx.paper_loop is None:
            return {"state": "DISABLED", "trading_mode": TradingMode.PAPER.value,
                    "detail": "set PAPER_AUTO_LOOP=true (PAPER mode only) to enable"}
        status = ctx.paper_loop.status()
        research = ctx.autonomous_research
        if research is not None and status.get("market") in {"IN", "US"}:
            status["shortlist_provider"] = (
                "codex_subscription" if research.codex_shortlist is not None
                else "openai_web_search" if status.get("market") == "IN"
                and research.india_web_research is not None
                else research.candidate_assessment.analyst.provider_name)
        if status.get("market") == "IN":
            if ctx.trade_proposals is not None and ctx.trade_proposals.count_opening_trades:
                status["daily_trade_counter"] = {
                    "mode": "DISTINCT_OPENING_ORDERS",
                    "used": ctx.primary.portfolio.opening_trade_count(ctx.paper_loop.clock()),
                    "limit": ctx.trade_proposals.risk_engine.limits.max_trades_per_day,
                }
            status["runtime_checks"] = {
                "audit_learning_receipt": audit_learning_receipt(datetime.now(timezone.utc)),
                "sqlite_file_read_snapshots": (
                    ctx.store.db.dialect == "sqlite" and getattr(ctx.store.db, "path", ":memory:") != ":memory:"
                    and hasattr(ctx.store.db, "read_snapshot")),
            }
        return _plain(status)

    @app.get("/paper/diagnostics", dependencies=[Depends(auth)])
    def paper_cycle_diagnostics() -> dict[str, Any]:
        service = ctx.autonomous_paper_trading
        if service is None:
            raise HTTPException(503, "autonomous paper trading is not configured")
        latest = ctx.store.autonomous_paper_cycles.recent(1)
        loop = ctx.paper_loop.status() if ctx.paper_loop is not None else None
        return _plain(paper_diagnostics(
            run=service.get_run(latest[0]["run_id"]) if latest else None,
            market=(loop or {}).get("market") or ctx.settings.markets[0],
            loop_status=loop, ledger_orders=len(ctx.store.orders.all()),
            ledger_fills=len(ctx.store.fills.all()),
            now=service.clock().astimezone(timezone.utc),
            exploratory=service.exploratory))

    @app.post("/paper/loop/control", dependencies=[Depends(auth)])
    def paper_loop_control(body: PaperLoopControlBody) -> dict[str, Any]:
        if ctx.paper_loop is None or ctx.mode != "PAPER" or ctx.personal_research_mode:
            raise HTTPException(403, "automatic PAPER entry control is not enabled")
        try:
            return _plain(ctx.paper_loop.set_entries_enabled(
                body.entries_enabled, operator=body.operator, reason=body.reason))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/paper/cycles/{run_id}", dependencies=[Depends(auth)])
    def paper_cycle(run_id: str) -> dict[str, Any]:
        if ctx.autonomous_paper_trading is None:
            raise HTTPException(
                503, "autonomous paper trading is not configured")
        result = ctx.autonomous_paper_trading.get_run(run_id)
        if result is None:
            raise HTTPException(404, "unknown autonomous paper cycle")
        return _plain(result)

    @app.post("/paper/cycles/{run_id}/recover", dependencies=[Depends(auth)])
    def recover_paper_cycle(run_id: str) -> dict[str, Any]:
        service = ctx.autonomous_paper_trading
        if service is None:
            raise HTTPException(
                503, "autonomous paper trading is not configured")
        try:
            return _plain(service.recover(run_id))
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except AutonomousPaperCycleError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/orders/{client_order_id}/audit", dependencies=[Depends(auth)])
    def order_audit(client_order_id: str) -> dict[str, Any]:
        trail = reconstruct(ctx.store, client_order_id)
        if trail is None:
            raise HTTPException(404, "unknown order")
        return _plain(trail)

    @app.get("/executions", dependencies=[Depends(auth)])
    def executions(limit: int = Query(default=100, ge=1, le=1000)) -> list[dict[str, Any]]:
        return _plain(ctx.store.execution_records.recent(limit))

    @app.get("/pnl", dependencies=[Depends(auth)])
    def pnl(limit: int = Query(default=500, ge=1, le=5000)) -> list[dict[str, Any]]:
        return _plain(list(reversed(ctx.store.pnl.recent(limit))))

    @app.get("/strategy-decisions", dependencies=[Depends(auth)])
    def strategy_decisions(limit: int = Query(default=100, ge=1, le=1000)) -> list[dict[str, Any]]:
        return _plain(ctx.store.strategy_decisions.recent(limit))

    @app.get("/news", dependencies=[Depends(auth)])
    def news(limit: int = Query(default=100, ge=1, le=1000)) -> list[dict[str, Any]]:
        return _plain(ctx.store.news.recent_events(limit))

    @app.get("/ai-analyses", dependencies=[Depends(auth)])
    def ai_analyses(limit: int = Query(default=100, ge=1, le=1000)) -> list[dict[str, Any]]:
        return _plain(ctx.store.news.recent_analyses(limit))

    @app.get("/risk", dependencies=[Depends(auth)])
    def risk(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        p = ctx.primary.portfolio
        return _plain({
            "trading_mode": ctx.mode,
            "limits": {k: getattr(ctx.settings.risk, k) for k in ctx.settings.risk.__slots__},
            "disabled_controls": ctx.primary.disabled_controls,
            "current": {"drawdown": p.drawdown, "daily_pnl": p.daily_pnl, "equity": p.equity,
                        "gross_exposure": p.gross_exposure},
            "recent_decisions": ctx.store.risk_decisions.recent(limit)})

    @app.get("/audit", dependencies=[Depends(auth)])
    def audit(limit: int = Query(default=200, ge=1, le=2000)) -> dict[str, Any]:
        entries = ctx.store.audit.entries()
        problems = ctx.store.audit.verify_chain()
        return _plain({"chain_intact": not problems, "problems": problems,
                       "entries": list(reversed(entries[-limit:]))})

    @app.get("/system/events", dependencies=[Depends(auth)])
    def system_events(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        rows = ctx.store.system_events.recent(limit)
        for row in rows:
            try:
                row["payload"] = json.loads(row.get("payload") or "{}")
            except (TypeError, ValueError):
                row["payload"] = {"status": "INVALID_EVENT_PAYLOAD"}
        return _plain({"events": rows})

    @app.get("/recovery", dependencies=[Depends(auth)])
    def recovery_status() -> dict[str, Any]:
        return {"trading_mode": ctx.mode, "halted": bool(ctx.gate and ctx.gate.halted),
                "reasons": ctx.gate.reasons() if ctx.gate else {}}

    @app.post("/recovery/resume", dependencies=[Depends(auth)])
    def recovery_resume(body: ResumeBody) -> dict[str, Any]:
        if ctx.recovery is None:
            raise HTTPException(404, "recovery is not configured")
        try:
            report = ctx.recovery.resume(
                body.operator, body.note, body.acknowledged)
        except RecoveryError as exc:
            raise HTTPException(409, str(exc)) from exc
        return _plain({"halted": ctx.gate.halted, "discrepancies": report.discrepancies})

    @app.post("/recovery/reconcile", dependencies=[Depends(auth)])
    def recovery_reconcile() -> dict[str, Any]:
        if ctx.recovery is None:
            raise HTTPException(404, "recovery is not configured")
        report = ctx.recovery.reconcile()
        return _plain({
            "clean": report.clean,
            "checked_at": report.checked_at,
            "orders_restored": report.orders_restored,
            "discrepancies": report.discrepancies,
            "actions": report.actions,
        })

    @app.post("/paper/orders", dependencies=[Depends(auth)])
    def paper_order(body: OrderBody) -> dict[str, Any]:
        return submit(ctx.paper, body, "api:paper")

    @app.get("/kill-switch", dependencies=[Depends(auth)])
    def kill_switch_state() -> dict[str, Any]:
        ks = ctx.kill_switch
        if ks is None:
            raise HTTPException(404, "kill switch is not configured")
        return {"trading_mode": ctx.mode, "active": ks.active, "reasons": ctx.gate.reasons(),
                "breaching_conditions": [{"code": c, "detail": d} for c, d in (ctx.monitor.evaluate() if ctx.monitor else [])]}

    @app.post("/kill-switch/trigger", dependencies=[Depends(auth)])
    def kill_switch_trigger(body: KillTriggerBody) -> dict[str, Any]:
        if ctx.kill_switch is None:
            raise HTTPException(404, "kill switch is not configured")
        event = ctx.kill_switch.trigger("MANUAL", body.reason, source="manual", actor=f"api:{body.operator}",
                                        cancel_open_orders=body.cancel_open_orders)
        return _plain(event)

    @app.post("/kill-switch/reset", dependencies=[Depends(auth)])
    def kill_switch_reset(body: KillResetBody) -> dict[str, Any]:
        if ctx.kill_switch is None:
            raise HTTPException(404, "kill switch is not configured")
        if getattr(ctx.monitoring_capacity, "name", None) == "alpaca":
            if body.override or ctx.monitoring_capacity.entry_blocker():
                raise HTTPException(409, "US AI Watch reset requires verified feed and protection readiness")
        try:
            ctx.kill_switch.reset(body.operator, body.note,
                                  override=body.override)
        except KillSwitchError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"active": ctx.kill_switch.active}

    @app.get("/live/readiness", dependencies=[Depends(auth)])
    def live_readiness() -> dict[str, Any]:
        if ctx.readiness is None:
            raise HTTPException(404, "readiness checking is not configured")
        report = ctx.readiness.run()
        return _plain({"trading_mode": ctx.mode, "ready": report.ready, "checked_at": report.checked_at,
                       "checks": report.checks})

    def india_live_readiness(*, resuming: bool = False) -> dict[str, Any]:
        config = ctx.india_execution_settings or IndiaExecutionSettings()
        ledger = ctx.india_live_ledger
        controls = ledger.control() if ledger is not None else None
        reconciliation = ledger.reconciliation() if ledger is not None else None
        executor = ctx.india_live_executor
        blockers = list(config.readiness_blockers())
        if config.mode.value != "LIVE_MANUAL":
            blockers.append("India live-manual mode is disabled")
        if config.live_auto_enabled:
            blockers.append("automatic live execution must be disabled")
        if controls and controls["entries_paused"] and not resuming:
            blockers.append("persisted India live entries are paused")
        monitor = ctx.india_live_monitor.status() if ctx.india_live_monitor is not None else None
        if not monitor or not monitor["enabled"]:
            blockers.append("independent India position/protective-order monitor is not running")
        if ctx.trade_proposals is None:
            blockers.append("candidate-to-strategy-to-manual-approval pipeline is not configured")
        if executor is None:
            blockers.append("no India execution adapter is configured")
        else:
            if executor.execution_environment != "PRODUCTION":
                blockers.append("a production execution adapter is required for live readiness")
            cutoff_check = getattr(executor.broker, "cutoff_manifest_covers", None)
            if not callable(cutoff_check) or not cutoff_check(executor.clock()):
                blockers.append("reviewed security-specific NSE cutoff manifest does not cover today")
            if not executor.broker.is_connected:
                blockers.append("Kite account authentication has not succeeded")
            stream_report = getattr(executor.broker, "stream_health", lambda: {})()
            if not stream_report.get("healthy"):
                blockers.append("Kite stream has no fresh market-data evidence")
            if executor.entry_charge_estimator is None:
                blockers.append("India live entry charge estimator is not configured")
            if executor.use_settlement_charges and not executor.settlement_tariff_confirmed:
                blockers.append("Zerodha resident-retail tariff is unconfirmed")
            if executor.execution_environment == "PRODUCTION":
                try:
                    request_budget = executor.broker.request_budget_status()
                except (AttributeError, RuntimeError):
                    request_budget = {}
                if (request_budget.get("tracking_enabled") is not True
                        or request_budget.get("budget") != 50_000
                        or request_budget.get("nonessential_limit") != 40_000
                        or request_budget.get("reserve_percent") != 20):
                    blockers.append("the approved India REST budget is not verified in the running adapter")
            for check, description in (
                (executor.check_monitor_readiness, "protective monitoring"),
                (executor.check_reconciliation_readiness, "broker reconciliation"),
            ):
                if reason := check():
                    blockers.append(f"{description}: {reason}")
        if ledger is None:
            blockers.append("separate India live database is not configured for this mode")
        elif ledger.pilot_usage()["charges_pending_fills"]:
            blockers.append("managed fills still have pending charges")
        if not config.data_retention_permission_confirmed:
            blockers.append("Kite data retention permission is unconfirmed")
        if not config.external_ai_data_permission_confirmed:
            blockers.append("permission for external AI to receive Kite-derived data is unconfirmed")
        if not config.eod_exit_minutes or ctx.markets is None:
            blockers.append("same-day flattening requires a configured exit window and reviewed calendar")
        blockers.extend(INDIA_PRODUCTION_RELEASE_BLOCKERS)
        return {
            "market": "IN", "mode": config.mode.value,
            "live_trading_enabled": config.live_trading_enabled,
            "live_auto_enabled": config.live_auto_enabled,
            "entries_paused": controls["entries_paused"] if controls else config.entries_paused,
            "automated_enabled": controls["automated_enabled"] if controls else False,
            "ready": not blockers, "broker_adapter_wired": executor is not None,
            "broker_adapter_implemented": True,
            "execution_environment": executor.execution_environment if executor is not None else None,
            "approval_decision_routes_wired": ledger is not None,
            "approval_generation_wired": bool(executor is not None and ctx.trade_proposals is not None),
            "positions_reconciled": bool(reconciliation and reconciliation.get("status") == "MATCHED"),
            "reconciliation": reconciliation,
            "exit_policies": {
                "max_holding_minutes": config.max_holding_minutes,
                "eod_exit_minutes_before_reviewed_close": config.eod_exit_minutes,
            },
            "monitor": monitor,
            "blockers": blockers,
            "pilot_limits": {
                "capital_allocation_inr": config.pilot_limits.capital_allocation_inr,
                "max_position_value_inr": config.pilot_limits.max_position_value_inr,
                "max_concurrent_positions": config.pilot_limits.max_concurrent_positions,
                "max_trades_per_day": config.pilot_limits.max_trades_per_day,
                "daily_loss_limit_inr": config.pilot_limits.daily_loss_limit_inr,
                "max_simultaneous_exposure_inr": config.pilot_limits.max_simultaneous_exposure_inr,
                "minimum_capital_reserve_inr": config.pilot_limits.minimum_capital_reserve_inr,
                "cumulative_pilot_loss_limit_inr": config.pilot_limits.cumulative_loss_limit_inr,
                "leverage": config.pilot_limits.allow_leverage,
                "derivatives": config.pilot_limits.allow_derivatives,
                "short_selling": config.pilot_limits.allow_short_selling,
            },
        }

    @app.get("/india/live/readiness", dependencies=[Depends(auth)])
    def get_india_live_readiness() -> dict[str, Any]:
        return india_live_readiness()

    @app.post("/india/live/control/resume", dependencies=[Depends(auth)])
    def resume_india_live_entries(body: IndiaLiveApprovalDecisionBody) -> dict[str, Any]:
        ledger = ctx.india_live_ledger
        if ledger is None:
            raise HTTPException(503, "separate India live ledger is not configured")
        with ledger.entry_admission():
            report = india_live_readiness(resuming=True)
            if report["blockers"]:
                raise HTTPException(409, detail=report["blockers"])
            return ledger.resume_entries(actor=body.operator, note=body.note)

    @app.post("/india/live/candidates/shortlist", dependencies=[Depends(auth)])
    def refresh_india_shortlist() -> dict[str, Any]:
        if ctx.india_candidate_watch is None:
            raise HTTPException(503, "India shortlist and watch worker are not configured")
        try:
            return ctx.india_candidate_watch.refresh_shortlist()
        except (AutonomousResearchError, KeyError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/india/live/candidates/watches", dependencies=[Depends(auth)])
    def india_candidate_watches() -> dict[str, Any]:
        if ctx.india_candidate_watch is None:
            raise HTTPException(503, "India candidate watch worker is not configured")
        return {"watches": ctx.india_candidate_watch.rows()}

    @app.post("/india/live/candidates/watches/{run_id}/{instrument_id}",
              dependencies=[Depends(auth)])
    def register_india_watch(run_id: str, instrument_id: str,
                             body: IndiaCandidateWatchBody) -> dict[str, Any]:
        if ctx.india_candidate_watch is None:
            raise HTTPException(503, "India candidate watch worker is not configured")
        try:
            return ctx.india_candidate_watch.register_strategy_watch(
                run_id, instrument_id, expected_trigger=body.trigger_price)
        except KeyError as exc:
            raise HTTPException(404, "unknown research run or instrument") from exc
        except (ValueError, IndiaLiveLedgerError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/india/live/candidates/watches/{run_id}/{instrument_id}/reject",
              dependencies=[Depends(auth)])
    def reject_india_watch(run_id: str, instrument_id: str,
                           body: IndiaLiveApprovalDecisionBody) -> dict[str, Any]:
        if ctx.india_candidate_watch is None:
            raise HTTPException(503, "India candidate watch worker is not configured")
        try:
            return ctx.india_candidate_watch.reject(run_id, instrument_id, body.operator, body.note)
        except KeyError as exc:
            raise HTTPException(404, "unknown India candidate watch") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/india/live/approvals", dependencies=[Depends(auth)])
    def india_live_approvals(status: str | None = Query(default=None),
                             limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        if ctx.india_live_ledger is None:
            return {"configured": False, "approvals": []}
        try:
            rows = ctx.india_live_ledger.approvals(status=status, limit=limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"configured": True, "approvals": rows}

    @app.post("/india/live/approvals/from-research/{run_id}/{candidate_id}",
              dependencies=[Depends(auth)])
    def queue_india_live_approval(run_id: str, candidate_id: str,
                                  body: TradeProposalRiskBody) -> dict[str, Any]:
        """Reuse persisted AI research, deterministic strategy and risk before live pilot limits."""
        if ctx.india_execution_settings is None \
                or ctx.india_execution_settings.mode.value != "LIVE_MANUAL":
            raise HTTPException(403, "India approval queue is available only in LIVE_MANUAL mode")
        if ctx.india_live_executor is None or ctx.india_live_ledger is None:
            raise HTTPException(503, "India manual execution dependencies are not injected")
        if ctx.trade_proposals is None:
            raise HTTPException(503, "existing strategy and risk pipeline is not configured")
        try:
            evaluation = ctx.trade_proposals.evaluate(
                run_id, candidate_id, evaluation_as_of=body.evaluation_as_of)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        proposal = evaluation.get("trade_proposal")
        if evaluation.get("status") != "RISK_APPROVED" or not isinstance(proposal, Mapping):
            return {"evaluation": _plain(evaluation), "approval": None,
                    "status": evaluation.get("status", "REJECTED"),
                    "reason": evaluation.get("rejection_reason") or evaluation.get("reason")}
        try:
            approval = ctx.india_live_executor.queue_approved_strategy_proposal(
                run_id=run_id, candidate_id=candidate_id, proposal=proposal)
        except Exception as exc:
            return {"evaluation": _plain(evaluation), "approval": None,
                    "status": "LIVE_PILOT_REJECTED", "reason": str(exc)[:300]}
        return {"evaluation": _plain(evaluation), "approval": approval,
                "status": "PENDING_MANUAL_APPROVAL", "order_submission": "NOT_SUBMITTED"}

    @app.post("/india/live/charges/confirm", dependencies=[Depends(auth)])
    def confirm_india_live_charges(body: IndiaLiveConfirmedChargesBody) -> dict[str, Any]:
        if ctx.india_live_ledger is None:
            raise HTTPException(503, "separate India live ledger is not configured")
        try:
            return ctx.india_live_ledger.confirm_fill_charges(
                trade_id=body.trade_id, broker_order_id=body.broker_order_id,
                charges=body.charges, actor=body.operator, source_reference=body.source_reference)
        except KeyError as exc:
            raise HTTPException(404, "managed fill not found") from exc
        except IndiaLiveLedgerError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/india/live/execution-history", dependencies=[Depends(auth)])
    def india_live_execution_history(limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
        ledger = ctx.india_live_ledger
        if ledger is None:
            return {"configured": False, "orders": [], "fills": [], "summary": None}
        limits = ctx.india_execution_settings.pilot_limits \
            if ctx.india_execution_settings is not None else None
        read_snapshot = getattr(ledger.db, "read_snapshot", ledger.db.transaction)
        with read_snapshot():
            history = {"orders": ledger.orders(limit=limit), "fills": ledger.fills(limit=limit),
                       "episodes": ledger.episodes(limit=limit), "exit_orders": ledger.exit_orders(),
                       "exit_coordination": ledger.exit_coordinations(limit=limit),
                       "reconciliation": ledger.reconciliation(),
                       "monitor_events": ledger.monitor_events(limit=limit),
                       "prior_day_reviews": ledger.prior_day_reviews(limit=limit),
                       "summary": ledger.execution_summary(), "pilot_usage": ledger.pilot_usage()}
        return {"configured": True, **history,
                "pilot_limits": ({
                    "capital_allocation_inr": limits.capital_allocation_inr,
                    "max_position_value_inr": limits.max_position_value_inr,
                    "max_concurrent_positions": limits.max_concurrent_positions,
                    "max_trades_per_day": limits.max_trades_per_day,
                    "daily_loss_limit_inr": limits.daily_loss_limit_inr,
                    "max_simultaneous_exposure_inr": limits.max_simultaneous_exposure_inr,
                    "minimum_capital_reserve_inr": limits.minimum_capital_reserve_inr,
                    "cumulative_pilot_loss_limit_inr": limits.cumulative_loss_limit_inr,
                    "leverage": limits.allow_leverage,
                    "derivatives": limits.allow_derivatives,
                    "short_selling": limits.allow_short_selling,
                } if limits is not None else None),
                "monitor": (ctx.india_live_monitor.status()
                            if ctx.india_live_monitor is not None else None),
                "execution_environment": (
                    ctx.india_live_executor.execution_environment
                    if ctx.india_live_executor is not None else "LEDGER_ONLY")}

    @app.post("/india/live/approvals/{approval_id}/approve", dependencies=[Depends(auth)])
    def approve_india_live_entry(approval_id: str,
                                 body: IndiaLiveApprovalDecisionBody) -> dict[str, Any]:
        if ctx.india_execution_settings is None \
                or ctx.india_execution_settings.mode.value != "LIVE_MANUAL":
            raise HTTPException(403, "manual India approval is available only in LIVE_MANUAL mode")
        if ctx.india_live_ledger is None:
            raise HTTPException(503, "separate India live approval ledger is not configured")
        try:
            approval = ctx.india_live_ledger.decide_approval(
                approval_id, approve=True, actor=body.operator, note=body.note)
        except KeyError as exc:
            raise HTTPException(404, "approval not found") from exc
        except IndiaLiveLedgerError as exc:
            raise HTTPException(409, str(exc)) from exc
        if ctx.india_live_executor is not None:
            try:
                execution = ctx.india_live_executor.submit_approved_entry(approval_id)
            except Exception as exc:
                raise HTTPException(409, str(exc)[:500]) from exc
            return {"approval": approval, "order_submission": execution}
        return {"approval": approval, "order_submission": "NOT_SUBMITTED",
                "reason": "LIVE_TRADING_ENABLED is false or the live execution path is not wired"}

    @app.post("/india/live/approvals/{approval_id}/reject", dependencies=[Depends(auth)])
    def reject_india_live_entry(approval_id: str,
                                body: IndiaLiveApprovalDecisionBody) -> dict[str, Any]:
        if ctx.india_execution_settings is None \
                or ctx.india_execution_settings.mode.value != "LIVE_MANUAL":
            raise HTTPException(403, "manual India approval is available only in LIVE_MANUAL mode")
        if ctx.india_live_ledger is None:
            raise HTTPException(503, "separate India live approval ledger is not configured")
        try:
            approval = ctx.india_live_ledger.decide_approval(
                approval_id, approve=False, actor=body.operator, note=body.note)
        except KeyError as exc:
            raise HTTPException(404, "approval not found") from exc
        except IndiaLiveLedgerError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"approval": approval, "order_submission": "NOT_SUBMITTED"}

    @app.post("/india/live/episodes/{episode_id}/review-prior-session", dependencies=[Depends(auth)])
    def review_india_prior_session_exposure(episode_id: str,
                                          body: IndiaPriorSessionExposureEvidenceBody) -> dict[str, Any]:
        ledger = ctx.india_live_ledger
        if ledger is None:
            raise HTTPException(503, "separate India live ledger is not configured")
        try:
            ledger.review_prior_session_exposure(episode_id, body.model_dump(exclude_none=True))
        except KeyError as exc:
            raise HTTPException(404, "India episode not found") from exc
        except IndiaLiveLedgerError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "OPERATOR_RECOVERY_REQUIRED", "entries_paused": True}

    @app.post("/india/live/episodes/{episode_id}/restore-prior-session-protection", dependencies=[Depends(auth)])
    def restore_india_prior_session_protection(episode_id: str,
                                             body: IndiaLiveApprovalDecisionBody) -> dict[str, Any]:
        if ctx.india_live_executor is None:
            raise HTTPException(503, "India execution service is not configured")
        try:
            return ctx.india_live_executor.restore_prior_session_protection(episode_id, actor=body.operator,
                                                                            note=body.note)
        except KeyError as exc:
            raise HTTPException(404, "India episode not found") from exc
        except Exception as exc:
            raise HTTPException(409, str(exc)[:300]) from exc

    @app.post("/india/live/orders/{client_order_id}/reconcile-prior-day", dependencies=[Depends(auth)])
    def reconcile_india_prior_day_entry(client_order_id: str,
                                        body: IndiaPriorDayEntryEvidenceBody) -> dict[str, Any]:
        if ctx.india_live_ledger is None:
            raise HTTPException(503, "separate India live ledger is not configured")
        try:
            order = ctx.india_live_ledger.reconcile_prior_day_zero_fill(client_order_id, body.model_dump())
        except KeyError as exc:
            raise HTTPException(404, "India entry order not found") from exc
        except IndiaLiveLedgerError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"order": order, "entries_paused": True, "fresh_reconciliation_required": True}

    @app.post("/india/live/orders/reconcile-unknown", dependencies=[Depends(auth)])
    def reconcile_india_live_unknown_orders() -> dict[str, Any]:
        if ctx.india_live_executor is None:
            raise HTTPException(503, "India execution service is not injected")
        try:
            return ctx.india_live_executor.reconcile_unknown_submissions()
        except Exception as exc:
            raise HTTPException(409, str(exc)[:300]) from exc

    @app.post("/india/live/orders/{client_order_id}/refresh", dependencies=[Depends(auth)])
    def refresh_india_live_order(client_order_id: str) -> dict[str, Any]:
        if ctx.india_live_executor is None:
            raise HTTPException(503, "India execution service is not injected")
        try:
            return ctx.india_live_executor.refresh_order(client_order_id)
        except KeyError as exc:
            raise HTTPException(404, "India live order not found") from exc
        except Exception as exc:
            raise HTTPException(409, str(exc)[:300]) from exc

    @app.post("/india/live/exits/refresh", dependencies=[Depends(auth)])
    def refresh_india_live_exits() -> dict[str, Any]:
        if ctx.india_live_executor is None:
            raise HTTPException(503, "India execution service is not injected")
        try:
            return ctx.india_live_executor.refresh_protective_exits()
        except Exception as exc:
            raise HTTPException(409, str(exc)[:300]) from exc

    @app.post("/india/live/monitor/run-once", dependencies=[Depends(auth)])
    def india_live_monitor_once() -> dict[str, Any]:
        if ctx.india_live_monitor is None:
            raise HTTPException(503, "independent India monitor is not configured")
        try:
            return ctx.india_live_monitor.run_once()
        except Exception as exc:
            raise HTTPException(409, str(exc)[:300]) from exc

    @app.post("/india/live/reconciliation/run", dependencies=[Depends(auth)])
    def reconcile_india_live_account() -> dict[str, Any]:
        if ctx.india_live_executor is None:
            raise HTTPException(503, "India execution service is not injected")
        try:
            return ctx.india_live_executor.reconcile_account_state()
        except Exception as exc:
            raise HTTPException(409, str(exc)[:300]) from exc

    @app.post("/india/live/control/pause", dependencies=[Depends(auth)])
    def pause_india_live_entries(body: IndiaLiveApprovalDecisionBody) -> dict[str, Any]:
        if ctx.india_live_ledger is None:
            raise HTTPException(503, "separate India live control ledger is not configured")
        return ctx.india_live_ledger.pause_entries(actor=body.operator, note=body.note)

    @app.post("/india/live/control/automation/disable", dependencies=[Depends(auth)])
    def disable_india_automation(body: IndiaLiveApprovalDecisionBody) -> dict[str, Any]:
        if ctx.india_live_ledger is None:
            raise HTTPException(503, "separate India live control ledger is not configured")
        return ctx.india_live_ledger.disable_automation(actor=body.operator, note=body.note)

    @app.post("/india/live/control/cancel-pending-entries", dependencies=[Depends(auth)])
    def cancel_india_live_pending_entries() -> dict[str, Any]:
        if ctx.india_live_executor is None:
            raise HTTPException(503, "India execution service is not injected")
        try:
            return ctx.india_live_executor.cancel_pending_entry_orders()
        except Exception as exc:
            raise HTTPException(409, str(exc)[:300]) from exc

    @app.post("/india/live/control/emergency-exit", dependencies=[Depends(auth)])
    def emergency_india_live_exit(body: IndiaLiveApprovalDecisionBody) -> dict[str, Any]:
        if ctx.india_live_ledger is None or ctx.india_live_executor is None:
            raise HTTPException(503, "India live execution dependencies are not injected")
        try:
            ctx.india_live_ledger.pause_entries(actor=body.operator,
                note=body.note or "emergency exit requested")
            cancellations = ctx.india_live_executor.cancel_pending_entry_orders()
            exits = []
            for episode in ctx.india_live_ledger.episodes(status="OPEN"):
                try:
                    exits.append(ctx.india_live_executor.coordinate_exit(
                        episode["episode_id"], reason="EMERGENCY"))
                except Exception as exc:
                    exits.append({"episode_id": episode["episode_id"],
                                  "status": "ESCALATED", "blocker": str(exc)[:300]})
            return {"entries_paused": True, "entry_cancellations": cancellations,
                    "managed_position_exits": exits,
                    "unresolved_exposure": [item for item in exits
                        if item.get("status") != "COMPLETED"]}
        except Exception as exc:
            raise HTTPException(409, str(exc)[:300]) from exc

    @app.post("/live/orders", dependencies=[Depends(auth)])
    def live_order(body: OrderBody, service: TradingService = Depends(live_guard)) -> dict[str, Any]:
        return submit(service, body, "api:live")

    @app.post("/orders/{client_order_id}/cancel", dependencies=[Depends(auth)])
    def cancel(client_order_id: str) -> dict[str, Any]:
        for service in (ctx.paper, ctx.live):
            if service is None:
                continue
            try:
                service.order_manager.get(client_order_id)
            except UnknownOrder:
                continue
            try:
                order = service.cancel(
                    client_order_id, actor=f"api:{service.mode.value.lower()}")
            except InvalidOrderTransition as exc:
                raise HTTPException(409, str(exc)) from exc
            except OrderManagerError as exc:
                raise HTTPException(502, str(exc)) from exc
            except Exception as exc:  # broker-side failure; details stay in logs, not the response
                raise HTTPException(
                    502, f"cancel failed: {type(exc).__name__}") from exc
            return {"mode": service.mode.value, "order": _plain(order)}
        raise HTTPException(404, "unknown order")

    return app
