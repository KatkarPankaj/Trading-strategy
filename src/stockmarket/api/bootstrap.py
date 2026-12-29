"""Wires settings into the API; live broker dependencies are injection-only and gated."""

from __future__ import annotations

import json
from math import isfinite
import os
from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from fastapi import FastAPI

from ..core.brokers import MarketStatus, PaperBroker
from ..core.instrument_master import bootstrap_instruments
from ..core.personal_research import PersonalResearchService
from ..core.market_profiles import default_research_sessions
from ..core.executors import TradingMode
from ..core.models import AssetClass, Instrument, OrderSide, Signal, TradingStatus, TradeIntent
from ..core.india_charges import estimate_cnc_leg, paper_entry_economics, paper_round_trip, stress_cnc_leg
from ..core.us_paper_costs import US_PAPER_EXECUTION_SLIPPAGE_BPS, US_PAPER_FRICTION_BPS, us_paper_fee
from ..core.observability import CheckResult, ErrorCounter, HealthMonitor
from ..core.order_management import OrderManager
from ..core.market_session import MarketSession
from ..core.markets import SessionPhase
from ..core.ai import AIAnalyst
from ..core.ai.candidate_assessment import CandidateAssessmentService, synthetic_us_intraday_momentum
from ..core.autonomous_research import (
    AutonomousResearchService,
    parse_autonomous_research_settings,
)
from ..core.signal_generation import (
    SignalGenerationService,
    parse_signal_generation_settings,
)
from ..core.trade_proposals import TradeProposalService, TradeProposalSettings
from ..core.paper_lifecycle import (
    PaperLifecycleError,
    PaperPositionManager,
    PaperProposalExecutionService,
)
from ..core.autonomous_paper_trading import AutonomousPaperTradingService
from ..core.ai.openai_compatible import OpenAICompatibleProvider
from ..core.persistence import SchemaOutOfDate, SQLiteDatabase, Store, open_store, open_database
from ..core.persistence.repositories import to_json
from ..core.recovery import RecoveryManager, rebuild_portfolio, reconcile_positions
from ..core.risk import RiskEngine, RiskLimits
from ..core.learning import StrategyConfigRegistry, StrategyVersionInfo
from ..core.strategies.base import strategy_parameters_hash
from ..core.strategies import OrbVwapStrategy, Strategy
from ..core.strategies.orb_vwap import OrbVwapConfig
from ..core.strategies.india_intraday import INDIA_INTRADAY_SETUPS, US_INTRADAY_SETUPS, IndiaIntradayStrategy
from ..core.strategy_pipeline import StrategyResearchPipeline
from ..core.market_intelligence import MarketIntelligenceOrchestrator
from ..core.candidate_research import (
    CandidateResearchService,
    parse_candidate_research_settings,
)
from ..core.research import FundamentalEvidenceProducer, SectorEvidenceProducer
from ..core.kill_switch import AutoTriggerMonitor, AutoTriggerPolicy, KillSwitch
from ..core.observability import AlertManager, StructuredLogger
from ..core.live_readiness import LiveReadinessChecker
from ..core.markets import MarketRegistry, default_markets
from ..core.market_watch import MarketWatch
from ..core.data.factory import market_provider_env
from ..core.data import DataPolicy, ResilientProvider, create_market_data_provider, quote_source
from ..core.data.provider import MarketDataProvider
from ..core.data.kite_instruments import KiteInstrumentMasterCache
from ..core.data.kite_client import KiteConnectClient
from ..core.data.kite_broker import KiteBrokerAdapter
from ..core.data.nse_cutoffs import NseContinuousCutoffs
from ..core.data.kite_stream import KiteStreamingClient
from ..core.data.kite_usage import KiteUsageController, KiteUsagePolicy
from ..core.data.nifty50_universe import import_nifty50_csv, build_nifty50_universe
from ..core.data.routing import RoutedMarketDataProvider
from ..core.data.twelvedata import TwelveDataProvider
from ..core.data.twelvedata_budget import TwelveDataBudget
from ..core.data.twelvedata_monitoring import USMonitoringFeed, USMonitoringSettings
from ..core.data.twelvedata_quota import TwelveDataQuotaProvider
from ..core.scanner import (
    MarketScanner,
    RegistryUniverseProvider,
    StaticUniverseProvider,
    UniverseDefinition,
    parse_scanner_settings,
    parse_universe_definitions,
)
from ..core.sizing import BrokerConstraints, PaperCapitalAllocation, SizingLimits, size_position
from ..core.data.yahoo_fundamentals import YahooEarningsObservationProvider
from ..core.data.nse_sector_indices import NSESectorIndexObservationProvider
from ..news import FinnhubNewsProvider
from ..core.research import NewsEvidenceProducer
from ..core.trading_gate import TradingGate
from ..core.security import SecurityError, get_secret
from ..core.settings import (
    AppSettings, ConfigurationError, Environment, india_local_production_paths, load_settings,
)
from ..core.trading_service import OrderTicket, TradingService
from ..core.market_stats import MarketStatsProvider, MarketStatsSettings
from ..core.adaptive_discovery import AdaptiveDiscoverySettings, parse_discovery_settings
from ..core.paper_loop import PaperLoopSettings, PaperTradingLoop
from ..core.india_paper_shadow import IndiaPaperShadow, paper_session_facts
from ..core.india_paper_entry import IndiaPaperEntryCheck
from ..core.paper_worker import PaperWorkerLease
from ..core.india_readiness import IndiaPaperReadiness
from ..core.data.mock import MockProvider
from ..core.india_live import IndiaExecutionMode, IndiaExecutionSettings, IndiaPilotLimits
from ..core.india_live_ledger import IndiaLiveLedger
from ..core.india_live_execution import IndiaLiveExecutionService, estimate_india_pilot_leg
from ..core.india_live_monitor import IndiaLiveMonitor
from ..core.india_candidate_watch import IndiaCandidateWatch
from ..core.protective_monitor import ProtectiveMonitor, ProtectiveMonitorSettings
from ..core.outcome_feedback import OutcomeFeedbackService
from ..core.strategy_lab import StrategyLabService
from ..core.strategy_ranking import StrategyRankingService
from ..core.prospective_evidence import ProspectiveEvidenceService
from .app import ApiContext, create_app


def instrument_from_row(row: Mapping[str, Any]) -> Instrument:
    extra = json.loads(row["payload"])
    hours = extra.get("trading_hours")
    return Instrument(
        instrument_id=row["instrument_id"], symbol=row["symbol"], exchange=row["exchange"],
        market=row["market"], asset_class=AssetClass(row["asset_class"]), currency=row["currency"],
        timezone=row["timezone"], tick_size=row["tick_size"], lot_size=row["lot_size"],
        trading_hours=tuple(time.fromisoformat(h)
                            for h in hours) if hours else None,
        price_precision=extra.get("price_precision", 2),
        minimum_order_quantity=extra.get("minimum_order_quantity", 1),
        shortable=extra.get("shortable"), trading_status=TradingStatus(row["trading_status"]),
        name=extra.get("name"), country=extra.get("country"), sector=extra.get("sector"),
        industry=extra.get("industry"), isin=extra.get("isin"), figi=extra.get("figi"),
        cusip=extra.get("cusip"), mic=extra.get("mic"),
        exchange_symbol=extra.get("exchange_symbol"),
        provider_symbol=extra.get("provider_symbol"),
        active=extra.get("active", True), tradable=extra.get("tradable", True),
        market_cap=extra.get("market_cap"))


def _parse_time(value: str, name: str, errors: list[str]) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError:
        errors.append(f"{name} must be HH:MM, got {value!r}")
        return time(0, 0)


def _optional_int(env: Mapping[str, str], name: str, default: int | None) -> int | None:
    value = (env.get(name) or "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


def _research_from_env(
    env: Mapping[str, str],
    registry: MarketRegistry,
    configured_markets: tuple[str, ...],
    *,
    default_sessions: Mapping[str, MarketSession] | None = None,
) -> tuple[AIAnalyst | None, dict[str, MarketSession], list[str]]:
    errors: list[str] = []
    base_url = (env.get("AI_BASE_URL") or "").strip()
    model = (env.get("AI_MODEL") or "").strip()
    api_key_value = (env.get("AI_API_KEY") or "").strip()
    api_key_file = (env.get("AI_API_KEY_FILE") or "").strip()
    timeout_value = (env.get("AI_TIMEOUT_SECONDS") or "").strip()
    ai_configured = any((base_url, model, api_key_value, api_key_file, timeout_value))
    analyst: AIAnalyst | None = None

    if (env.get("PAPER_SHORTLIST_PROVIDER") or "").strip() == "codex_subscription":
        from ..core.ai.analyst import NullProvider

        analyst = AIAnalyst(NullProvider(), max_retries=0)
        ai_configured = True
    elif ai_configured:
        if not base_url or not model or not (api_key_value or api_key_file):
            errors.append(
                "AI_BASE_URL, AI_MODEL, and AI_API_KEY or AI_API_KEY_FILE must be configured together")
        else:
            try:
                key = get_secret("AI_API_KEY", env)
                if key is None:
                    raise SecurityError("AI_API_KEY is required")
                timeout = float(timeout_value or "20")
                max_retries = _optional_int(env, "AI_MAX_RETRIES", 0)
                token_budget = _optional_int(env, "AI_TOKEN_BUDGET", None)
                max_output_tokens = _optional_int(env, "AI_MAX_OUTPUT_TOKENS", None)
                context_window_tokens = _optional_int(env, "AI_CONTEXT_WINDOW_TOKENS", 32768)
                if context_window_tokens is None:
                    raise ValueError("AI_CONTEXT_WINDOW_TOKENS is required")
                max_input_chars = _optional_int(env, "AI_MAX_INPUT_CHARS", 6000)
                if max_input_chars is None or not 1000 <= max_input_chars <= 64000:
                    raise ValueError("AI_MAX_INPUT_CHARS must be between 1000 and 64000")
                provider = OpenAICompatibleProvider(
                    base_url, model, key, timeout=timeout,
                    max_output_tokens=max_output_tokens, context_window_tokens=context_window_tokens)
                analyst = AIAnalyst(
                    provider, max_retries=max_retries, token_budget=token_budget,
                    max_input_chars=max_input_chars)
            except (SecurityError, TypeError, ValueError) as exc:
                errors.append(f"invalid AI provider configuration: {exc}")

    sessions: dict[str, MarketSession] = dict(default_sessions or {})
    session_data = (env.get("RESEARCH_SESSIONS") or "").strip()
    if session_data:
        try:
            parsed = json.loads(session_data)
        except json.JSONDecodeError:
            errors.append("RESEARCH_SESSIONS must be valid JSON")
            parsed = None
        if parsed is not None:
            if not isinstance(parsed, dict):
                errors.append("RESEARCH_SESSIONS must be an object keyed by market code")
            else:
                for market_code, settings in parsed.items():
                    if not isinstance(market_code, str) or not isinstance(settings, dict):
                        errors.append("RESEARCH_SESSIONS entries must map market codes to objects")
                        continue
                    code = market_code.upper()
                    if code not in configured_markets:
                        errors.append(
                            f"RESEARCH_SESSIONS market {code!r} must be listed in MARKETS")
                        continue
                    if not set(settings).issubset({
                            "opening_range_minutes", "entry_start", "entry_cutoff",
                            "square_off", "late_entry_start"}):
                        errors.append(
                            f"RESEARCH_SESSIONS for {code} contains unsupported fields")
                        continue
                    required = {
                        "opening_range_minutes", "entry_cutoff",
                        "square_off", "late_entry_start",
                    }
                    if not required.issubset(settings):
                        errors.append(
                            f"RESEARCH_SESSIONS for {code} requires "
                            "opening_range_minutes, entry_cutoff, square_off, and late_entry_start")
                        continue
                    definition = registry.get(code)
                    try:
                        minutes = settings["opening_range_minutes"]
                        if isinstance(minutes, bool) or not isinstance(minutes, int) \
                                or not 1 <= minutes <= 240:
                            raise ValueError("opening_range_minutes must be between 1 and 240")
                        open_at = definition.calendar.open_time
                        close_at = definition.calendar.close_time
                        opening_end = (datetime.combine(
                            date.min, open_at) + timedelta(minutes=minutes)).time()
                        session = MarketSession(
                            timezone=definition.timezone,
                            market_open=open_at,
                            opening_range_end=opening_end,
                            entry_cutoff=time.fromisoformat(settings["entry_cutoff"]),
                            square_off=time.fromisoformat(settings["square_off"]),
                            market_close=close_at,
                            entry_start=time.fromisoformat(settings["entry_start"])
                            if "entry_start" in settings else None,
                            late_entry_start=time.fromisoformat(
                                settings["late_entry_start"]),
                        )
                    except (TypeError, ValueError) as exc:
                        errors.append(f"invalid RESEARCH_SESSIONS for {code}: {exc}")
                        continue
                    sessions[code] = session
    elif ai_configured and analyst is not None and default_sessions is None:
        errors.append(
            "RESEARCH_SESSIONS is required when an AI provider is configured")

    return analyst, sessions, errors


def create_candidate_assessment_service(
    store: Store,
    instruments: Mapping[str, Instrument],
    registry: MarketRegistry,
    *,
    env: Mapping[str, str] | None = None,
    research_analyst: AIAnalyst | None = None,
    research_strategies: Mapping[str, Strategy] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> CandidateAssessmentService | None:
    """Create the snapshot-only AI service without starting data or execution services."""
    env = os.environ if env is None else env
    if research_analyst is None:
        research_analyst, _, errors = _research_from_env(
            env, registry, tuple(sorted({i.market for i in instruments.values()})))
        if errors:
            raise ConfigurationError("; ".join(errors))
    if research_analyst is None:
        return None
    return CandidateAssessmentService(
        research_analyst,
        store.research_runs,
        instruments,
        registry,
        research_strategies or {"orb_vwap": OrbVwapStrategy()},
        model_version=(env.get("AI_MODEL") or "unspecified").strip(),
        clock=clock,
        outcome_feedback=OutcomeFeedbackService(
            store, clock=clock or (lambda: datetime.now(timezone.utc))
        ).research_evidence,
    )


def build_context(
    settings: AppSettings,
    env: Mapping[str, str] | None = None,
    *,
    store: Store | None = None,
    market_stats: Callable[[str], Mapping[str, Any]] | None = None,
    sector_of: Callable[[str], str | None] | None = None,
    research_analyst: AIAnalyst | None = None,
    research_strategies: Mapping[str, Strategy] | None = None,
    research_sessions: Mapping[str, MarketSession] | None = None,
    clock: Callable[[], datetime] | None = None,
    market_data_provider: MarketDataProvider | None = None,
    india_live_broker: Any = None,
) -> ApiContext:
    leases: list[PaperWorkerLease] = []
    complete = False
    try:
        context = _build_context(
            settings, env, store=store, market_stats=market_stats, sector_of=sector_of,
            research_analyst=research_analyst, research_strategies=research_strategies,
            research_sessions=research_sessions, clock=clock,
            market_data_provider=market_data_provider,
            india_live_broker=india_live_broker, worker_leases=leases)
        context.worker_lease = leases[0] if leases else None
        if not context.personal_research_mode and context.store.audit.latest(("PAPER_WORKER_BOUND",)) is None:
            source = os.environ if env is None else env
            scope = {"data_scope": "US_SYNTHETIC"} if _env_bool(source, "US_SYNTHETIC_PAPER", False) else {}
            if _env_bool(source, "US_REAL_MARKET_PAPER", False):
                scope = {"data_scope": ("US_REAL_MARKET_ALPACA_IEX_WATCH"
                         if _env_bool(source, "US_AI_WATCH", False) else "US_REAL_MARKET_TWELVEDATA")}
            if _env_bool(source, "INDIA_REAL_MARKET_PAPER", False):
                scope = {"data_scope": "IN_REAL_MARKET_UPSTOX"}
            if _env_bool(source, "AI_LED_PAPER", False):
                scope["data_scope"] += "_AI_LED"
            if _env_bool(source, "INDIA_DIRECT_PAPER_DECISIONS", False):
                scope["data_scope"] += "_DIRECT_EXPERIMENT"
            if _env_bool(source, "INDIA_CONDITIONAL_WATCH", False):
                scope["data_scope"] += "_WATCH_V2"
            context.store.audit.append(
                "system:startup", "PAPER_WORKER_BOUND", "paper-worker",
                context.india_readiness.execution_market,
                {"market": context.india_readiness.execution_market,
                 "base_currency": settings.base_currency,
                 "starting_cash": float(source.get("PAPER_STARTING_CASH") or 100000), **scope},
                timestamp=clock() if clock else datetime.now(timezone.utc))
        complete = True
        return context
    finally:
        if not complete:
            for lease in leases:
                lease.close()


def _build_context(
    settings: AppSettings,
    env: Mapping[str, str] | None = None,
    *,
    store: Store | None = None,
    market_stats: Callable[[str], Mapping[str, Any]] | None = None,
    sector_of: Callable[[str], str | None] | None = None,
    research_analyst: AIAnalyst | None = None,
    research_strategies: Mapping[str, Strategy] | None = None,
    research_sessions: Mapping[str, MarketSession] | None = None,
    clock: Callable[[], datetime] | None = None,
    market_data_provider: MarketDataProvider | None = None,
    india_live_broker: Any = None,
    worker_leases: list[PaperWorkerLease],
) -> ApiContext:
    """`market_stats` supplies liquidity, slippage and correlation per instrument; without it, entries are rejected (fail closed).

    `clock` and `market_data_provider` exist for deterministic integration tests; production
    callers leave them unset so the wall clock and the configured DATA_PROVIDER are used.
    An injected provider must still be research-only unless a live feed is separately approved.
    """
    env = os.environ if env is None else env
    now = clock or (lambda: datetime.now(timezone.utc))
    errors: list[str] = []
    personal_value = (env.get("PERSONAL_RESEARCH") or "false").lower()
    if personal_value not in {"true", "false"}:
        errors.append("PERSONAL_RESEARCH must be true or false")
    personal_research_mode = personal_value == "true"
    if personal_research_mode and settings.execution.mode is not TradingMode.PAPER:
        errors.append("PERSONAL_RESEARCH requires PAPER mode")
    real_market_india = _env_bool(env, "INDIA_REAL_MARKET_PAPER", False)
    india_research_assistant = _env_bool(env, "INDIA_RESEARCH_ASSISTANT", False)
    india_direct_decisions = _env_bool(env, "INDIA_DIRECT_PAPER_DECISIONS", False)
    india_conditional_watch = _env_bool(env, "INDIA_CONDITIONAL_WATCH", False)
    if india_conditional_watch and not india_direct_decisions:
        raise ConfigurationError("Conditional watch requires the isolated direct India profile")
    if india_direct_decisions and not india_research_assistant:
        raise ConfigurationError("Direct AI decisions require the isolated India assistant")
    synthetic_india = _env_bool(env, "INDIA_SYNTHETIC_PAPER", False)
    india_paper = real_market_india or synthetic_india
    dynamic_allocation = india_paper and not personal_research_mode
    required_risk = ["ENTRY_WINDOW_START", "ENTRY_WINDOW_END", "MAX_POSITION_QUANTITY"]
    if not dynamic_allocation:
        required_risk.append("MAX_ORDER_NOTIONAL")
    needed = {n: (env.get(n) or "").strip() for n in required_risk}
    errors += [f"{n} is required" for n, v in needed.items() if not v]
    calendar_directory = (env.get("MARKET_CALENDAR_DIRECTORY") or "").strip()
    registry = default_markets(Path(calendar_directory) if calendar_directory else None)
    if india_paper:
        india = registry.get("IN")
        nse = india.calendar_for("XNSE")
        registry = MarketRegistry()
        registry.register(replace(india, mics=("XNSE",), calendar=nse,
                                  exchange_calendars={"XNSE": nse}))
    research_markets = registry.codes() if personal_research_mode else settings.markets
    errors += [f"MARKETS lists unknown market {m!r}; known: {list(registry.codes())}"
               for m in settings.markets if m not in registry.codes()]
    execution_market = (env.get("PAPER_EXECUTION_MARKET") or env.get("PAPER_AUTO_LOOP_MARKET")
                        or settings.markets[0]).strip().upper()
    if execution_market not in settings.markets:
        errors.append("PAPER_EXECUTION_MARKET must be one of MARKETS")
    if env.get("PAPER_AUTO_LOOP_MARKET") and env["PAPER_AUTO_LOOP_MARKET"].strip().upper() != execution_market:
        errors.append("PAPER_AUTO_LOOP_MARKET conflicts with PAPER_EXECUTION_MARKET")
    if execution_market == "IN" and not personal_research_mode:
        if settings.base_currency != "INR" or not (env.get("PAPER_STARTING_CASH") or "").strip():
            errors.append("India worker requires BASE_CURRENCY=INR and explicit PAPER_STARTING_CASH")
        if (env.get("FX_RATES") or "").strip():
            errors.append("India cross-currency funding is unsupported; FX_RATES must be empty")
    env_analyst, env_sessions, research_errors = _research_from_env(
        env, registry, research_markets,
        default_sessions=default_research_sessions(registry) if personal_research_mode else None)
    errors.extend(research_errors)
    if research_analyst is None:
        research_analyst = env_analyst
    if research_sessions is None:
        research_sessions = env_sessions
    elif personal_research_mode:
        research_sessions = {**env_sessions, **research_sessions}
    fundamental_provider_name = (env.get("FUNDAMENTAL_PROVIDER") or "").strip().lower()
    if fundamental_provider_name not in ("", "yahoo"):
        errors.append("FUNDAMENTAL_PROVIDER must be 'yahoo' when set")
    if fundamental_provider_name and research_analyst is None:
        errors.append("FUNDAMENTAL_PROVIDER requires a configured AI research provider")
    sector_provider_name = (env.get("SECTOR_PROVIDER") or "").strip().lower()
    if sector_provider_name not in ("", "nse"):
        errors.append("SECTOR_PROVIDER must be 'nse' when set")
    sector_map: dict[str, str] = {}
    sector_map_value = (env.get("NSE_SECTOR_INDEX_MAP") or "").strip()
    if sector_map_value:
        try:
            raw_sector_map = json.loads(sector_map_value)
        except json.JSONDecodeError:
            errors.append("NSE_SECTOR_INDEX_MAP must be valid JSON")
        else:
            if not isinstance(raw_sector_map, dict):
                errors.append("NSE_SECTOR_INDEX_MAP must be a JSON object")
            else:
                for symbol, index_name in raw_sector_map.items():
                    if not isinstance(symbol, str) or not symbol.strip() \
                            or not isinstance(index_name, str) or not index_name.strip():
                        errors.append(
                            "NSE_SECTOR_INDEX_MAP must map non-empty symbols to index names")
                        break
                    if not index_name.strip().upper().startswith("NIFTY "):
                        errors.append(
                            "NSE_SECTOR_INDEX_MAP values must be NSE NIFTY index names")
                        break
                    normalized_symbol = symbol.strip().upper()
                    if normalized_symbol in sector_map:
                        errors.append(
                            f"NSE_SECTOR_INDEX_MAP contains duplicate symbol "
                            f"{normalized_symbol!r}")
                        break
                    sector_map[normalized_symbol] = " ".join(index_name.split())
    if sector_provider_name == "nse" and not sector_map:
        errors.append(
            "NSE_SECTOR_INDEX_MAP is required when SECTOR_PROVIDER=nse")
    if sector_provider_name == "nse" and "IN" not in research_markets:
        errors.append("MARKETS must include IN when SECTOR_PROVIDER=nse")
    if sector_map and sector_provider_name != "nse":
        errors.append("NSE_SECTOR_INDEX_MAP requires SECTOR_PROVIDER=nse")
    if sector_provider_name and research_analyst is None:
        errors.append("SECTOR_PROVIDER requires a configured AI research provider")
    news_provider_name = (env.get("NEWS_PROVIDER") or "").strip().lower()
    if news_provider_name not in ("", "finnhub"):
        errors.append("NEWS_PROVIDER must be 'finnhub' when set")
    finnhub_symbol_map: dict[str, str] = {}
    finnhub_symbol_map_value = (env.get("FINNHUB_SYMBOL_MAP") or "").strip()
    if finnhub_symbol_map_value:
        try:
            raw_finnhub_symbol_map = json.loads(finnhub_symbol_map_value)
        except json.JSONDecodeError:
            errors.append("FINNHUB_SYMBOL_MAP must be valid JSON")
        else:
            if not isinstance(raw_finnhub_symbol_map, dict):
                errors.append("FINNHUB_SYMBOL_MAP must be a JSON object")
            else:
                for key, provider_symbol in raw_finnhub_symbol_map.items():
                    if not isinstance(key, str) or ":" not in key \
                            or not isinstance(provider_symbol, str) \
                            or not provider_symbol.strip():
                        errors.append(
                            "FINNHUB_SYMBOL_MAP must map MARKET:SYMBOL to provider symbols")
                        break
                    market_code, symbol = key.split(":", 1)
                    market_code = market_code.strip().upper()
                    normalized_key = f"{market_code}:{symbol.strip().upper()}"
                    if not symbol.strip() or market_code not in registry.codes():
                        errors.append(
                            f"FINNHUB_SYMBOL_MAP contains invalid key {key!r}")
                        break
                    if market_code not in research_markets:
                        errors.append(
                            f"FINNHUB_SYMBOL_MAP market {market_code!r} "
                            "must be included in MARKETS")
                        break
                    if normalized_key in finnhub_symbol_map:
                        errors.append(
                            f"FINNHUB_SYMBOL_MAP contains duplicate key {normalized_key!r}")
                        break
                    finnhub_symbol_map[normalized_key] = provider_symbol.strip().upper()
    if news_provider_name == "finnhub":
        try:
            finnhub_api_key = get_secret("FINNHUB_API_KEY", env)
            if finnhub_api_key is None:
                errors.append(
                    "FINNHUB_API_KEY or FINNHUB_API_KEY_FILE is required "
                    "when NEWS_PROVIDER=finnhub")
        except SecurityError as exc:
            errors.append(str(exc))
            finnhub_api_key = None
        if research_analyst is None:
            errors.append(
                "NEWS_PROVIDER=finnhub requires a configured AI research provider")
    else:
        finnhub_api_key = None
        if finnhub_symbol_map:
            errors.append("FINNHUB_SYMBOL_MAP requires NEWS_PROVIDER=finnhub")
    token = None
    try:
        token = get_secret("API_TOKEN", env, required=settings.environment in (
            Environment.STAGING, Environment.PRODUCTION))
    except SecurityError as exc:
        errors.append(str(exc))
    if errors:
        raise ConfigurationError(errors)

    start = _parse_time(needed["ENTRY_WINDOW_START"],
                        "ENTRY_WINDOW_START", errors)
    end = _parse_time(needed["ENTRY_WINDOW_END"], "ENTRY_WINDOW_END", errors)
    try:
        allocation = None
        reserve_pct = None
        if dynamic_allocation:
            starting_cash = float(env.get("PAPER_STARTING_CASH") or 100000)
            if india_research_assistant:
                reserve_pct = float(env.get("INDIA_RESEARCH_ASSISTANT_RESERVE_PCT", "0.05"))
                if not 0 <= reserve_pct < 1:
                    raise ValueError("assistant cash reserve fraction must be in [0, 1)")
            allocation = PaperCapitalAllocation(
                starting_cash,
                starting_cash * reserve_pct if reserve_pct is not None else float(env.get("INDIA_PILOT_MIN_CAPITAL_RESERVE_INR")
                      or IndiaPilotLimits().minimum_capital_reserve_inr),
                settings.risk.max_open_positions,
            )
        max_qty = int(needed["MAX_POSITION_QUANTITY"])
        max_notional = allocation.per_trade if allocation else float(needed["MAX_ORDER_NOTIONAL"])
        limits = RiskLimits(
            max_position_quantity=max_qty, max_order_notional=max_notional,
            max_open_positions=settings.risk.max_open_positions,
            max_trades_per_day=settings.risk.max_trades_per_day, cash_requirement_rate=1.0,
            require_take_profit=True,
            entry_window=(start, end),
            max_market_data_age=timedelta(seconds=settings.max_market_data_age_seconds))
        sizing_limits = SizingLimits(
            risk_per_trade_pct=settings.risk.risk_per_trade_pct,
            max_order_notional=max_notional,
            max_position_notional_pct=settings.risk.max_position_notional_pct,
            max_total_notional_pct=settings.risk.max_total_notional_pct,
            max_sector_exposure_pct=settings.risk.max_sector_exposure_pct,
            allocation=allocation,
            equity_reserve_pct=reserve_pct,
            max_total_notional=allocation.budget if allocation else None,
            broker=BrokerConstraints(
                max_order_quantity=max_qty, max_order_notional=max_notional),
        )
    except (TypeError, ValueError) as exc:
        errors.append(f"invalid risk limit: {exc}")
    if errors:
        raise ConfigurationError(errors)

    # Staging/production never migrate implicitly; run `python -m stockmarket.ops migrate` first.
    auto_migrate = (env.get("AUTO_MIGRATE") or (
        "false" if settings.environment in (Environment.STAGING, Environment.PRODUCTION) else "true")).lower() == "true"
    local_india = _env_bool(env, "INDIA_LOCAL_PRODUCTION", False)
    synthetic_us = _env_bool(env, "US_SYNTHETIC_PAPER", False)
    real_market_us = _env_bool(env, "US_REAL_MARKET_PAPER", False)
    ai_led_paper = _env_bool(env, "AI_LED_PAPER", False)
    us_ai_watch = _env_bool(env, "US_AI_WATCH", False)
    if us_ai_watch and (not real_market_us or not ai_led_paper or settings.data_provider != "alpaca"
                        or settings.data_provider_routes or (env.get("ALPACA_DATA_FEED") or "iex") != "iex"
                        or _env_bool(env, "ENABLE_LIVE_TRADING", False)):
        raise ConfigurationError("US AI Watch requires isolated PAPER, Alpaca IEX and live trading disabled")
    us_friction = US_PAPER_EXECUTION_SLIPPAGE_BPS if us_ai_watch else US_PAPER_FRICTION_BPS
    us_min_rr = 1.0
    us_stop_stress = 40.0
    if india_research_assistant and not (ai_led_paper and real_market_india):
        raise ConfigurationError("The research assistant requires India actual-market AI-led paper mode")
    if ai_led_paper and (settings.execution.mode is not TradingMode.PAPER or personal_research_mode
                         or real_market_india == real_market_us or synthetic_india
                         or _env_bool(env, "US_SYNTHETIC_PAPER", False)
                         or env.get("PAPER_SHORTLIST_PROVIDER") != "codex_subscription"
                         or not _env_bool(env, "PAPER_AUTO_LOOP", False)
                         or not _exploratory_from_env(env)
                         or not float(env.get("PAPER_STARTING_CASH", "0")) == 100000):
        raise ConfigurationError("AI_LED_PAPER requires one isolated actual-market experimental PAPER worker")
    if real_market_india and (
            synthetic_india or settings.markets != ("IN",) or settings.base_currency != "INR"
            or settings.data_provider != "upstox" or settings.data_provider_routes
            or settings.execution.mode is not TradingMode.PAPER or personal_research_mode
            or _env_bool(env, "KITE_BROKER_ENABLED", False)):
        raise ConfigurationError("India actual-market paper requires an India-only INR paper account and Upstox")
    if real_market_us and (
            synthetic_us or settings.markets != ("US",) or settings.base_currency != "USD"
            or settings.data_provider != ("alpaca" if us_ai_watch else "twelvedata")
            or settings.execution.mode is not TradingMode.PAPER
            or _env_bool(env, "KITE_BROKER_ENABLED", False)):
        raise ConfigurationError("US real-market paper requires a US-only USD paper account and its approved profile feed")
    synthetic_india_shorts = _env_bool(env, "INDIA_SYNTHETIC_PAPER_SHORTS", False)
    if synthetic_us and (
            settings.markets != ("US",) or settings.base_currency != "USD"
            or settings.data_provider != "mock" or settings.execution.mode is not TradingMode.PAPER
            or _env_bool(env, "KITE_BROKER_ENABLED", False)):
        raise ConfigurationError("US synthetic paper requires a US-only USD paper account and mock feed")
    if _env_bool(env, "INDIA_SYNTHETIC_PAPER", False) and (
            settings.markets != ("IN",) or settings.data_provider != "mock"
            or settings.execution.mode is not TradingMode.PAPER
            or _env_bool(env, "KITE_BROKER_ENABLED", False)):
        raise ConfigurationError("India synthetic paper requires an India-only mock feed without Kite")
    if synthetic_india_shorts and (
            not _env_bool(env, "INDIA_SYNTHETIC_PAPER", False)
            or _env_bool(env, "ENABLE_LIVE_TRADING", False)
            or settings.risk.max_leverage > 1):
        raise ConfigurationError("India short entries require unleveraged, live-disabled synthetic paper")
    if local_india:
        if store is not None or auto_migrate or settings.environment is not Environment.PRODUCTION:
            raise ConfigurationError(["India local production requires managed storage and explicit migration"])
        india_local_production_paths(env, settings.database_url.reveal())
    try:
        store = store or open_store(
            settings.database_url.reveal(), migrate_schema=auto_migrate)
    except SchemaOutOfDate as exc:
        raise ConfigurationError([str(exc)]) from exc
    if not isinstance(store.db, SQLiteDatabase):
        raise ConfigurationError(["paper worker ownership/recovery is only validated for local SQLite"])
    worker_leases.append(store.db.claim_paper_worker(machine_wide=local_india))
    if local_india:
        store.db.require_durable_worker_storage()
    discovery = bootstrap_instruments(store, registry, research_markets, env)
    instruments = {r["instrument_id"]: instrument_from_row(
        r) for r in store.instruments.list()}
    nifty50_definition = _configured_nifty50_universe(
        env, registry, research_markets, store, instruments, discovery)
    if synthetic_india_shorts:
        if nifty50_definition is None:
            raise ConfigurationError("India synthetic shorts require the reviewed Nifty 50 universe")
        for identity in nifty50_definition.instrument_ids:
            instruments[identity] = replace(instruments[identity], shortable=True)
        sizing_limits = replace(
            sizing_limits,
            max_total_notional=min(allocation.budget, allocation.allocated_capital
                                   * settings.risk.max_total_notional_pct),
        )
    if not personal_research_mode:
        binding = {"market": execution_market, "base_currency": settings.base_currency,
                   "starting_cash": float(env.get("PAPER_STARTING_CASH") or 100000)}
        if synthetic_us:
            binding["data_scope"] = "US_SYNTHETIC"
        elif real_market_us:
            binding["data_scope"] = ("US_REAL_MARKET_ALPACA_IEX_WATCH"
                                     if us_ai_watch else "US_REAL_MARKET_TWELVEDATA")
        elif real_market_india:
            binding["data_scope"] = "IN_REAL_MARKET_UPSTOX"
        if ai_led_paper:
            binding["data_scope"] += "_AI_LED"
        if india_direct_decisions:
            binding["data_scope"] += "_DIRECT_EXPERIMENT"
        if india_conditional_watch:
            binding["data_scope"] += "_WATCH_V2"
        previous = store.audit.latest(("PAPER_WORKER_BOUND",))
        if previous is not None and json.loads(previous["payload"]) != binding:
            raise ConfigurationError(["persisted paper worker market/currency/funding conflicts with startup configuration"])
        foreign = store.db.query(
            "SELECT COUNT(*) AS n FROM orders o JOIN instruments i ON i.instrument_id=o.instrument_id "
            "WHERE i.market != ?", (execution_market,))[0]["n"]
        if foreign:
            raise ConfigurationError(["paper history belongs to another market; use an isolated database"])
        if previous is None:
            if (real_market_us or real_market_india) and store.db.query("SELECT COUNT(*) AS n FROM orders")[0]["n"]:
                raise ConfigurationError("Real-market paper requires a fresh or already bound ledger")
            if synthetic_us or execution_market != "US" or settings.base_currency != "USD":
                if store.db.query("SELECT COUNT(*) AS n FROM fills")[0]["n"]:
                    raise ConfigurationError(["legacy non-USD funding identity is unverified; explicit account migration required"])
    if not personal_research_mode and any(
            (instrument.name or "").startswith("DEVELOPMENT") for instrument in instruments.values()):
        raise ConfigurationError([
            "development instrument metadata requires PERSONAL_RESEARCH=true; "
            "verify exchange metadata before using a separate paper-execution registry"])
    scanner_settings = parse_scanner_settings(
        (env.get("SCANNER_SETTINGS") or "").strip())
    configured_universes = (env.get("SCANNER_UNIVERSES") or "").strip()
    if configured_universes:
        definitions = parse_universe_definitions(configured_universes)
        for definition in definitions:
            if not set(market.upper() for market in definition.markets).issubset(
                    set(research_markets)):
                raise ValueError(
                    f"universe {definition.universe_id!r} contains a market not enabled in MARKETS")
        if nifty50_definition is not None:
            if any(item.universe_id.upper() == "IN_NIFTY50" for item in definitions):
                raise ConfigurationError(["IN_NIFTY50 is generated from verified local source files; remove its duplicate SCANNER_UNIVERSES entry"])
            definitions = (*definitions, nifty50_definition)
        universe_provider = StaticUniverseProvider(definitions, instruments)
    else:
        universe_provider = RegistryUniverseProvider(instruments, research_markets)
        if nifty50_definition is not None:
            universe_provider = StaticUniverseProvider(
                (*universe_provider.list_universes(), nifty50_definition), instruments)
        if discovery["development_only"]:
            universe_provider = StaticUniverseProvider(
                tuple(universe_provider.list_universes()) + tuple(
                    UniverseDefinition(
                        universe_id=f"{code}_LIQUID_DEVELOPMENT",
                        name=f"Bounded {code} development research universe (not an authoritative master)",
                        markets=(code,),
                        instrument_ids=tuple(
                            item.instrument_id for item in instruments.values() if item.market == code),
                    ) for code in research_markets
                ), instruments)
    fx_rates: dict[str, float] = {}
    for pair in (env.get("FX_RATES") or "").split(","):
        if "=" in pair:
            ccy, rate = pair.split("=", 1)
            fx_rates[ccy.strip().upper()] = float(rate)
    count_opening_trades = india_paper and _env_bool(env, "INDIA_PAPER_COUNT_OPENING_TRADES", False)
    portfolio = rebuild_portfolio(
        store, instruments, settings.base_currency, float(env.get("PAPER_STARTING_CASH") or 100_000),
        fx_rates, timezone="Asia/Kolkata" if india_paper else "UTC")
    if india_paper:
        portfolio.period_clock = now
    outcome_feedback = OutcomeFeedbackService(store, clock=now)
    outcome_feedback.process()
    def persist_paper_fill(fill: Any) -> None:
        with store.db.transaction():
            store.fills.save(fill)
            store.positions.replace_all(
                portfolio.positions().values(), fill.timestamp)
            snapshot_id = (
                f"fill:{fill.client_order_id}:{fill.fill_sequence}"
                if fill.client_order_id is not None and fill.fill_sequence is not None
                else None)
            store.pnl.snapshot(portfolio, fill.timestamp, snapshot_id=snapshot_id)
            outcome_feedback.process()

    portfolio.on_fill = persist_paper_fill
    india_cumulative_loss = None
    india_daily_loss = None
    india_daily_override = None
    india_min_net_rr = 0.0
    india_stop_stress = 0.0
    if india_paper:
        try:
            india_cumulative_loss = float(env.get("INDIA_SYNTHETIC_PAPER_CUMULATIVE_LOSS_INR") or 500)
            if not isfinite(india_cumulative_loss) or india_cumulative_loss <= 0:
                raise ValueError("cumulative cap must be finite and positive")
            daily_setting = env.get("INDIA_SYNTHETIC_PAPER_DAILY_LOSS_INR")
            india_daily_loss = float(daily_setting or 500)
            if not isfinite(india_daily_loss) or india_daily_loss <= 0:
                raise ValueError("daily cap must be finite and positive")
            india_min_net_rr = float(env.get("INDIA_SYNTHETIC_PAPER_MIN_NET_REWARD_RISK") or 0)
            india_stop_stress = float(env.get("INDIA_SYNTHETIC_PAPER_STOP_STRESS_BPS") or 40)
            if not isfinite(india_min_net_rr) or india_min_net_rr < 0 or not 0 <= india_stop_stress < 10_000:
                raise ValueError("net reward/risk and stop stress must be nonnegative finite values")
            if real_market_india:
                india_min_net_rr = max(.5, india_min_net_rr)
            if india_research_assistant:
                india_min_net_rr = max(2.0, india_min_net_rr)
            override_day = (env.get("INDIA_SYNTHETIC_PAPER_DAILY_OVERRIDE_DATE") or "").strip()
            if override_day or daily_setting:
                override_date = date.fromisoformat(override_day) if override_day else None
                india_zone = ZoneInfo("Asia/Kolkata")

                def india_daily_override(at: datetime) -> float | None:
                    if at.astimezone(india_zone).date() == override_date:
                        return india_cumulative_loss
                    return india_daily_loss if daily_setting else None
        except ValueError as exc:
            raise ConfigurationError(f"Invalid India synthetic paper loss setting: {exc}") from exc
    def synthetic_cnc_fee(quantity: int, price: float, side: OrderSide) -> float:
        return estimate_cnc_leg(quantity, price, sell=side is OrderSide.SELL, delivery=False,
                                conservative=False)

    def india_remaining_daily_loss(at: datetime) -> float:
        override = india_daily_override(at) if india_daily_override else None
        pnl = portfolio.daily_pnl
        if india_research_assistant:
            closing_cost = sum(
                estimate_cnc_leg(position.quantity, position.last_price,
                                 sell=position.market_value > 0, delivery=False, conservative=False)
                for position in portfolio.positions().values()
            )
            pnl -= closing_cost
        opening_equity = portfolio.equity - pnl
        limit = (2000.0 if india_research_assistant else
                 min(500.0, opening_equity * settings.risk.max_daily_loss_pct)
                 if override is None else override)
        open_stop_risk = 0.0
        for position in portfolio.positions().values():
            try:
                stop = paper_position_manager._entry_proposal(position)["proposal"]["stop_price"]
            except (PaperLifecycleError, KeyError):
                return 0.0
            if stop is None:
                return 0.0
            buy = position.side.value == "LONG"
            stressed = stop * (1 - india_stop_stress / 10_000 * (1 if buy else -1))
            estimate = paper_round_trip(
                position.quantity, position.last_price, stressed, buy=buy,
                slippage=settings.risk.max_slippage_bps / 10_000,
                fee_estimator=lambda qty, price, sell: synthetic_cnc_fee(
                    qty, price, OrderSide.SELL if sell else OrderSide.BUY))
            open_stop_risk += max(0.0, -estimate["net_pnl"] - estimate["entry_fee"])
        return max(0.0, limit + min(0.0, pnl) - open_stop_risk)

    def modeled_us_fee(quantity: int, price: float, side: OrderSide) -> float:
        return us_paper_fee(quantity, price, side is OrderSide.SELL)

    modeled_fee = synthetic_cnc_fee if india_paper else modeled_us_fee if synthetic_us or real_market_us else None
    modeled_friction = (settings.risk.max_slippage_bps if india_paper
                        else us_friction if synthetic_us or real_market_us else 0.0)
    broker = PaperBroker(portfolio, instruments, clock=now,
        fee_estimator=modeled_fee,
        cumulative_loss_limit_inr=india_cumulative_loss,
        daily_loss_limit_inr=india_daily_loss,
        max_opening_trades_per_day=limits.max_trades_per_day if count_opening_trades else None,
        daily_loss_override=india_daily_override,
        max_entry_notional_inr=limits.max_order_notional if india_paper else None,
        max_entry_gross_exposure_inr=sizing_limits.max_total_notional,
        entry_cash_reserve_inr=allocation.cash_reserve if allocation else None,
        slippage_bps=modeled_friction,
        market_status_fn=lambda m: registry.is_regular_session(m, now()),
        execution_repository=store.paper_execution,
        fills_repository=store.fills,
        max_quote_age=timedelta(seconds=settings.max_market_data_age_seconds))
    gate = TradingGate(clock=now)
    order_manager = OrderManager(
        broker, clock=now, reconcile_paper_entry_cancellations=india_paper,
        paper_entry_cancellation_ids=frozenset(instruments) if us_ai_watch else frozenset())
    strategies = StrategyConfigRegistry(store.strategy_configs, clock=now)
    risk_engine = RiskEngine(limits, settings.risk.to_portfolio_limits(),
                             paper_daily_loss_override=india_daily_override)
    health = HealthMonitor(max_market_data_age=timedelta(seconds=settings.max_market_data_age_seconds),
                           errors=ErrorCounter(), clock=now)
    health.register_check("database", store.db.healthy)
    health.register_check("broker", lambda: broker.is_connected)
    health.register_check("trading_gate", lambda: CheckResult(
        not gate.halted, gate.blocked_reason() or "open"))
    if research_analyst is not None:
        health.register_check("ai_inference", lambda: CheckResult(*research_analyst.health_check()))
    logger = StructuredLogger("platform", errors=health.errors)
    raw_market_data = market_data_provider or create_market_data_provider(
        settings.data_provider, instruments, markets=registry, env=env,
        routes=dict(settings.data_provider_routes))
    if real_market_india:
        from ..core.data.upstox import UpstoxProvider
        from hashlib import sha256

        if not isinstance(raw_market_data, UpstoxProvider) or len(instruments) != 50:
            raise ConfigurationError("India actual-market paper requires 50 mapped equities and Upstox quotes")
        master = Path(env.get("INSTRUMENT_MASTER_FILE", ""))
        manifest = master.read_bytes()
        if sha256(manifest).hexdigest() != env.get("INDIA_UPSTOX_MAPPING_SHA256"):
            raise ConfigurationError("Upstox market-paper mapping checksum mismatch")
        reviewed_keys = {f"XNSE:{row['symbol']}": row["provider_symbol"] for row in json.loads(manifest)}
        if reviewed_keys != {iid: instrument.provider_symbol for iid, instrument in instruments.items()}:
            raise ConfigurationError("Upstox market-paper registry differs from the reviewed mapping")
        broker.execution_book = raw_market_data.execution_book
    india_raw = (raw_market_data.provider_for("IN")
                 if isinstance(raw_market_data, RoutedMarketDataProvider) else raw_market_data)
    if execution_market == "IN" and isinstance(india_raw, TwelveDataProvider):
        try:
            baseline = int(env.get("TWELVEDATA_DAILY_USED_BASELINE_US") or "")
            evidence = datetime.fromisoformat(env.get("TWELVEDATA_QUOTA_EVIDENCE_AT_US") or "")
            if evidence.tzinfo is None or evidence.utcoffset() is None \
                    or evidence.astimezone(timezone.utc).date() != now().astimezone(timezone.utc).date():
                raise ValueError("fresh, timezone-aware shared quota evidence is required")
            minute_limit = int(env.get("TWELVEDATA_REQUESTS_PER_MINUTE") or "8")
            daily_limit = int(env.get("TWELVEDATA_DAILY_CREDITS_IN") or "")
            ledger_path = env.get("TWELVEDATA_CREDIT_LEDGER_US") or (
                "outputs/twelvedata_us_credits.db")
            budget = TwelveDataBudget(ledger_path, clock=now)
            quota_provider = TwelveDataQuotaProvider(
                india_raw, budget, minute_limit=minute_limit,
                daily_limit=daily_limit, daily_baseline=baseline)
            raw_market_data = (raw_market_data.with_route("IN", quota_provider)
                               if isinstance(raw_market_data, RoutedMarketDataProvider)
                               else quota_provider)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError([f"invalid shared Twelve Data quota setting: {exc}"]) from exc
    us_monitoring = None
    alpaca_watch_feed = None
    if us_ai_watch:
        from ..core.data.alpaca import AlpacaProvider

        if not isinstance(raw_market_data, AlpacaProvider) or raw_market_data.feed != "iex":
            raise ConfigurationError("US AI Watch requires the Alpaca IEX data adapter")
        alpaca_watch_feed = raw_market_data
        broker.execution_book = alpaca_watch_feed.execution_book
    us_raw = (raw_market_data.provider_for("US")
              if isinstance(raw_market_data, RoutedMarketDataProvider) else raw_market_data)
    if execution_market == "US" and not personal_research_mode \
            and (env.get("PAPER_AUTO_LOOP") or "false").strip().lower() == "true" \
            and isinstance(us_raw, TwelveDataProvider):
        try:
            scoped = market_provider_env(env, "US")
            us_monitoring = USMonitoringFeed(
                raw_market_data, instruments, markets=registry,
                settings=USMonitoringSettings.from_env(scoped),
                max_age=timedelta(seconds=settings.max_market_data_age_seconds),
                interval_seconds=_protective_monitor_settings(
                    env, int(env.get("PAPER_MONITOR_INTERVAL_SECONDS") or 30)).interval_seconds,
                clock=now,
                quota_refresh=lambda: us_raw.get_api_usage(timeout=2.0))
            raw_market_data = us_monitoring
        except (TypeError, ValueError) as exc:
            raise ConfigurationError([f"invalid US data-capacity setting: {exc}"]) from exc
    execution_quote_policy = None
    if (env.get("PAPER_AUTO_LOOP") or "false").strip().lower() == "true":
        try:
            protective_settings = _protective_monitor_settings(
                env, int(env.get("PAPER_MONITOR_INTERVAL_SECONDS") or 30))
        except (TypeError, ValueError) as exc:
            raise ConfigurationError([f"invalid protective monitoring setting: {exc}"]) from exc
        from ..core.resilience import RetryPolicy
        execution_quote_policy = DataPolicy(
            timeout_seconds=protective_settings.quote_timeout_seconds,
            max_quote_age=timedelta(seconds=settings.max_market_data_age_seconds),
            max_rate_limit_wait=0, retry=RetryPolicy(max_attempts=1))
    market_data = ResilientProvider(
        raw_market_data,
        policy=DataPolicy(max_quote_age=timedelta(
            seconds=settings.max_market_data_age_seconds)),
        health=health,
        logger=logger,
        clock=now,
        execution_quote_policy=execution_quote_policy,
    )
    fundamental_observation_provider = (
        YahooEarningsObservationProvider()
        if fundamental_provider_name == "yahoo" else None)
    if market_stats is None:
        try:
            stats_settings = MarketStatsSettings(
                lookback_days=int(env.get("MARKET_STATS_LOOKBACK_DAYS") or 20),
                reference_order_notional=max_notional)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError([f"invalid MARKET_STATS_LOOKBACK_DAYS: {exc}"]) from exc
        market_stats = MarketStatsProvider(
            market_data=market_data, instruments=instruments, portfolio=portfolio,
            settings=stats_settings, clock=now)
    if sector_of is None:
        sector_of = lambda iid: (  # noqa: E731
            instruments[iid].sector if iid in instruments else None)
    sector_observation_provider = (
        NSESectorIndexObservationProvider(sector_map)
        if sector_provider_name == "nse" and sector_map else None)
    raw_news_provider = (
        FinnhubNewsProvider(finnhub_api_key.reveal(), symbol_map=finnhub_symbol_map)
        if news_provider_name == "finnhub" and finnhub_api_key is not None else None)
    scanner = MarketScanner(
        market_data, universe_provider, registry, repository=store.scanner_runs,
        settings=scanner_settings,
        clock=now,
    )
    candidate_research = CandidateResearchService(
        market_data,
        store.scanner_runs,
        store.research_runs,
        instruments,
        news_provider=raw_news_provider,
        fundamental_provider=fundamental_observation_provider,
        sector_provider=sector_observation_provider,
        settings=parse_candidate_research_settings(
            (env.get("CANDIDATE_RESEARCH_SETTINGS") or "").strip()),
        clock=now,
    )
    registered_research_strategies = (
        research_strategies or {"orb_vwap": OrbVwapStrategy(OrbVwapConfig(allow_short=synthetic_india_shorts))})
    registered_research_strategies = dict(registered_research_strategies)
    india_multi_strategy = india_paper and _env_bool(env, "INDIA_PAPER_MULTI_STRATEGY", False)
    us_multi_strategy = (synthetic_us or real_market_us) and _env_bool(env, "US_PAPER_MULTI_STRATEGY", False)
    additional_strategies = (INDIA_INTRADAY_SETUPS if india_multi_strategy else
                             US_INTRADAY_SETUPS if us_multi_strategy else ())
    if additional_strategies:
        orb = registered_research_strategies.get("orb_vwap")
        if not isinstance(orb, OrbVwapStrategy):
            raise ConfigurationError("Multi-strategy paper requires its configured ORB/VWAP baseline")
        registered_research_strategies.update(
            {name: IndiaIntradayStrategy(name, orb.config) for name in additional_strategies})
    if ai_led_paper:
        from ..core.strategies.ai_plan import AIPlanStrategy

        ai_plan = AIPlanStrategy(
            us_friction if real_market_us else settings.risk.max_slippage_bps,
            require_profit_exit=india_direct_decisions or real_market_us,
            fallback_reward_risk=float(env.get(
                "US_PAPER_FALLBACK_TARGET_R" if real_market_us else "INDIA_PAPER_FALLBACK_TARGET_R") or 2.5))
        registered_research_strategies = {
            **(registered_research_strategies if us_ai_watch else {}), "ai_plan": ai_plan}
    paper_version_registry = dict(registered_research_strategies)
    candidate_assessment = (
        create_candidate_assessment_service(
            store,
            instruments,
            registry,
            env=env,
            research_analyst=research_analyst,
            research_strategies=registered_research_strategies,
            clock=now,
        )
        if research_analyst is not None else None
    )
    if synthetic_us and candidate_assessment is not None:
        candidate_assessment.synthetic_intraday_momentum = lambda instrument, as_of: synthetic_us_intraday_momentum(
            market_data, registry, instrument, as_of)
    autonomous_research = None
    if candidate_assessment is not None:
        autonomous_settings = parse_autonomous_research_settings(
            (env.get("AUTONOMOUS_RESEARCH_SETTINGS") or "").strip(),
            default_markets=settings.markets,
            default_asset_classes=tuple(AssetClass),
            default_strategies=tuple(registered_research_strategies),
        )
        if ai_led_paper and not us_ai_watch:
            autonomous_settings = replace(autonomous_settings, strategy_allowlist=("ai_plan",))
        elif additional_strategies:
            autonomous_settings = replace(
                autonomous_settings, strategy_allowlist=tuple(dict.fromkeys(
                    (*autonomous_settings.strategy_allowlist, *additional_strategies))))
        autonomous_research = AutonomousResearchService(
            scanner, candidate_research, candidate_assessment,
            store.autonomous_research, registry, autonomous_settings,
            clock=now,
        )
        if (env.get("PAPER_SHORTLIST_PROVIDER") or "").strip() == "codex_subscription":
            from ..core.ai.codex_shortlist import CodexShortlist

            autonomous_research.codex_shortlist = CodexShortlist(
                timeout_seconds=int(env.get("PAPER_CODEX_TIMEOUT_SECONDS", "120")),
                use_paper_learning=not (real_market_us or real_market_india), plan_mode=ai_led_paper,
                shortable_symbols={item.symbol for item in instruments.values() if item.shortable is True}
                if ai_led_paper else None, assistant_mode=india_research_assistant,
                direct_mode=india_direct_decisions, conditional_mode=india_conditional_watch or us_ai_watch,
                allow_missing_target=real_market_us and ai_led_paper)
            if india_conditional_watch and real_market_india:
                from ..core.ai.india_watch_lessons import lesson_reader

                autonomous_research.codex_shortlist.india_watch_lessons = lesson_reader(store, outcome_feedback)
            if us_ai_watch:
                def us_paper_lessons(as_of):
                    return [{"strategy": row["strategy_id"], "sample_status": row["sample_status"],
                             "exit_reasons": sorted(row["exit_reasons"]),
                             "net_expectancy_sign": ("positive" if row["expectancy"] > 0 else
                                                     "negative" if row["expectancy"] < 0 else "flat")}
                            for row in outcome_feedback.performance(as_of, by_strategy=True)
                            if row["market"] == "US" and row["currency"] == "USD"
                            and row["strategy_id"] in registered_research_strategies]

                autonomous_research.codex_shortlist.paper_lessons = us_paper_lessons
            if india_research_assistant:
                from ..core.ai.relative_plan import direct_plan, relative_plan

                build_plan = direct_plan if india_direct_decisions else relative_plan
                autonomous_research.validate_relative_plan = lambda row, instrument_id: build_plan(
                    row, instruments[instrument_id], market_data, now,
                    slippage_bps=settings.risk.max_slippage_bps)
            if model := env.get("INDIA_AI_LED_OLLAMA_SHADOW_MODEL", "").strip():
                if india_research_assistant:
                    raise ConfigurationError("The public research assistant cannot use Ollama")
                if not (ai_led_paper and real_market_india):
                    raise ValueError("Ollama shadow is scoped to India actual-market AI-led paper")
                from ..core.ai.local_decision import HybridDecisionShadow, OllamaDecisionAgent

                autonomous_research.codex_shortlist = HybridDecisionShadow(
                    CodexShortlist(timeout_seconds=int(env.get("PAPER_CODEX_TIMEOUT_SECONDS", "120")),
                                   use_paper_learning=False, catalyst_only=True),
                    OllamaDecisionAgent(model), market_data, instruments, now,
                )
    def india_setup_economics(instrument: Instrument, signal: Signal) -> dict[str, float] | None:
        entry, stop, target = signal.entry_price, signal.stop_loss, signal.take_profit
        if entry is None or stop is None or target is None or entry <= 0:
            return None
        buy = signal.intent is TradeIntent.BUY
        slippage = (US_PAPER_FRICTION_BPS if us_multi_strategy else settings.risk.max_slippage_bps) / 10_000
        fill = entry * (1 + slippage if buy else 1 - slippage)
        if not (stop < fill < target if buy else target < fill < stop):
            return None
        quantity = min(max_qty, int(max_notional / fill))
        quantity -= quantity % instrument.lot_size
        if not instrument.is_valid_order_quantity(quantity):
            return None
        return paper_entry_economics(
            quantity, fill, target, stop, buy=buy, slippage=slippage,
            fee_estimator=(us_paper_fee if us_multi_strategy else
                           lambda qty, price, sell: synthetic_cnc_fee(
                               qty, price, OrderSide.SELL if sell else OrderSide.BUY)),
            stop_stress_bps=0 if us_multi_strategy else india_stop_stress)

    signal_generation = SignalGenerationService(
        market_data,
        store.autonomous_research,
        store.research_runs,
        store.research_runs,
        store.signal_generations,
        instruments,
        registry,
        registered_research_strategies,
        research_sessions,
        settings=parse_signal_generation_settings(
            env.get("SIGNAL_GENERATION_SETTINGS")),
        clock=now,
        india_setup_economics=india_setup_economics if additional_strategies else None,
    )
    if us_ai_watch:
        signal_generation.watch_book_provider = "alpaca"

    def us_remaining_daily_loss(at):
        pnl = portfolio.daily_pnl
        limit = max(0., portfolio.equity - pnl) * settings.risk.max_daily_loss_pct
        open_risk = 0.
        for position in portfolio.positions().values():
            try:
                stop = paper_position_manager._entry_proposal(position)["proposal"]["stop_price"]
            except (PaperLifecycleError, KeyError):
                return 0.
            if stop is None:
                return 0.
            buy = position.side.value == "LONG"
            stress_stop = stop * (1 - (1 if buy else -1) * us_stop_stress / 10_000)
            costs = paper_round_trip(position.quantity, position.last_price, stress_stop, buy=buy,
                                     slippage=us_friction / 10_000, fee_estimator=us_paper_fee)
            open_risk += max(0., -costs["net_pnl"] - costs["entry_fee"])
        return max(0., limit + min(0., pnl) - open_risk)

    trade_proposals = TradeProposalService(
        autonomous_repository=store.autonomous_research,
        research_repository=store.research_runs,
        opportunity_repository=store.research_runs,
        signal_generation_repository=store.signal_generations,
        signal_repository=store.signals,
        proposal_repository=store.trade_proposals,
        portfolio=portfolio,
        risk_engine=risk_engine,
        sizing_limits=sizing_limits,
        instruments=instruments,
        markets=registry,
        order_manager=order_manager,
        market_stats=market_stats,
        sector_of=sector_of,
        settings=TradeProposalSettings(
            max_opportunity_age=signal_generation.settings.max_opportunity_age,
            max_market_data_age=signal_generation.settings.max_market_data_age,
        ),
        clock=now,
        india_paper_charge_gate=india_paper or us_ai_watch,
        india_paper_same_session_estimate=india_paper and _exploratory_from_env(env),
        india_paper_slippage_bps=us_friction if us_ai_watch else settings.risk.max_slippage_bps,
        proposal_submission=store.proposal_submissions.get,
        minimum_net_reward_risk=us_min_rr if us_ai_watch else india_min_net_rr,
        use_stressed_reward_risk=real_market_india or us_ai_watch,
        execution_book=broker.execution_book if real_market_india or us_ai_watch else None,
        stop_stress_bps=us_stop_stress if us_ai_watch else india_stop_stress,
        remaining_daily_loss=us_remaining_daily_loss if us_ai_watch else india_remaining_daily_loss if allocation else None,
        us_book_check=alpaca_watch_feed.entry_book if us_ai_watch else None,
        count_opening_trades=count_opening_trades,
    )
    if autonomous_research is not None and autonomous_research.codex_shortlist is None \
            and synthetic_india and execution_market == "IN" and (
            env.get("AI_BASE_URL") or "").strip().rstrip("/") == "https://api.openai.com/v1":
        from ..core.ai.india_web_research import research_candidates
        from ..core.ai.market_audit_learning import audit_learning_receipt

        web_key = get_secret("AI_API_KEY", env)
        objective_raw = (env.get("INDIA_PAPER_DESIRED_DAILY_PROFIT_INR") or "").strip()
        objective = None
        if objective_raw:
            try:
                objective = float(objective_raw)
                if not isfinite(objective) or objective < 0:
                    raise ValueError
            except ValueError:
                raise ConfigurationError([
                    "INDIA_PAPER_DESIRED_DAILY_PROFIT_INR must be a finite nonnegative amount"
                ]) from None
        reference = next((instrument for instrument in instruments.values()
                          if instrument.market == "IN" and instrument.exchange == "XNSE"), None)
        if web_key is not None and reference is not None:
            def capital_context(as_of: datetime) -> dict[str, Any]:
                audit_receipt = audit_learning_receipt(as_of)
                account = trade_proposals._account_context(reference, as_of, include_market_stats=False)
                if isinstance(account, str):
                    raise RuntimeError("India research cash reservations could not be verified")
                maximum = min(sizing_limits.max_order_notional, limits.max_order_notional)
                available = account["available_cash"]
                indicative_notional = min(maximum, available)
                fees = None
                if indicative_notional > 0:
                    if trade_proposals.india_paper_same_session_estimate:
                        fees = sum(estimate_cnc_leg(1, indicative_notional, sell=sell,
                                                    delivery=False, conservative=False)
                                   for sell in (False, True))
                    else:
                        fees = sum(stress_cnc_leg(1, indicative_notional, sell=sell) for sell in (False, True))
                orb = signal_generation.strategies.get("orb_vwap")
                return {
                    **(allocation.as_mapping() if allocation else {
                        "allocated_investment_capital_inr": float(env["PAPER_STARTING_CASH"]),
                    }),
                    "available_cash_inr": round(available, 2),
                    "maximum_investment_per_trade_inr": maximum,
                    "desired_daily_profit_inr": objective,
                    "audit_learning_ids": audit_receipt["ids"] if audit_receipt else [],
                    "audit_learning_receipt": audit_receipt,
                    "slippage_bps_per_leg": settings.risk.max_slippage_bps,
                    "illustrative_notional_inr": round(indicative_notional, 2),
                    "illustrative_round_trip_charges_inr": round(fees, 2) if fees is not None else None,
                    "short_execution_enabled": bool(getattr(getattr(orb, "config", None), "allow_short", False)),
                    "synthetic_strategy_lessons": {
                        "evidence": "SYNTHETIC_PAPER_ONLY",
                        "use": "Execution and cost observations only. Market rankings require independent news and market evidence.",
                        "strategies": [
                            {"strategy": row["strategy_id"], "closed_trades": row["trade_count"],
                             "expectancy_inr": round(row["expectancy"], 2),
                             "win_rate": row["win_rate"], "profit_factor": row["profit_factor"],
                             "exit_reasons": row["exit_reasons"], "sample_status": row["sample_status"]}
                            for row in outcome_feedback.performance(as_of, by_strategy=True)
                            if row["market"] == "IN" and row["strategy_id"] in registered_research_strategies
                        ],
                    },
                    "recent_synthetic_paper_outcomes": [
                        {"symbol": row["instrument_id"], "side": row["side"],
                         "strategy": (row.get("attribution") or {}).get("strategy_id"),
                         "closed_at": row["closed_at"], "exit_reasons": row["exit_reasons"],
                         "booked_net_inr": round(row["net_pnl"], 2),
                         "expected_net_inr": row.get("expected_net_pnl"),
                         "recorded_slippage_inr": round(row["slippage"], 2)}
                        for row in store.paper_outcomes.recent(10)
                        if row.get("market") == "IN" and datetime.fromisoformat(row["closed_at"]) <= as_of
                        and datetime.fromisoformat(row["known_at"]) <= as_of
                    ],
                }

            autonomous_research.india_web_capital_context = capital_context
            autonomous_research.india_web_research = lambda symbols, as_of, **kwargs: research_candidates(
                symbols, as_of, api_key=web_key.reveal(),
                verify_evidence_time=_env_bool(env, "INDIA_PAPER_VERIFY_RESEARCH_TIMES", False), **kwargs)
    health.register_check("market_data_provider", lambda: CheckResult(
        market_data.breaker_state != "OPEN",
        f"{market_data.name} circuit {market_data.breaker_state.lower()}"))
    if execution_quote_policy is not None:
        health.register_check("execution_quote_provider", lambda: CheckResult(
            market_data.quote_breaker_state.lower() != "open",
            f"{market_data.name} quote circuit {market_data.quote_breaker_state.lower()}"))
    quotes = quote_source(market_data, instruments, logger=logger)
    def paper_version_info(name: str) -> StrategyVersionInfo | None:
        strategy = paper_version_registry.get(name)
        if strategy is None:
            return None
        digest = strategy_parameters_hash(strategy)
        version = getattr(strategy, "version", None)
        if digest is None or not isinstance(version, str):
            return None
        return StrategyVersionInfo(
            version, 0, digest,
            getattr(getattr(strategy, "config", None), "interval", None))

    def paper_strategy_gate(ticket: OrderTicket) -> str | None:
        if ticket.signal_id is not None:
            generation = store.signal_generations.get_by_signal(str(ticket.signal_id))
            if generation is not None and generation["payload"].get("research_only"):
                return "RESEARCH_ONLY_SIGNAL_NOT_ORDER_ELIGIBLE"
            shortlist = generation["payload"].get("ai_shortlist") if generation is not None else None
            if shortlist and ticket.signal is not None and (
                    shortlist.get("directional_bias"), ticket.signal.side.value) not in {
                        ("BULLISH", "BUY"), ("BEARISH", "SELL")}:
                return "AI_BIAS_AND_STRATEGY_DIRECTION_MISMATCH"
        if not personal_research_mode:
            problem = india_readiness.blocker(ticket.instrument_id)
            if problem:
                return problem
        if not ticket.strategy.startswith("lab_"):
            return None
        proposal_id = ticket.strategy[4:]
        proposal = store.strategy_lab.get(proposal_id)
        if proposal is None or store.strategy_lab.state(proposal_id)["state"] != "ACTIVE_FOR_PAPER":
            return "PAPER_STRATEGY_NOT_ACTIVE"
        if proposal["instrument_id"] != ticket.instrument_id:
            return "PAPER_STRATEGY_INSTRUMENT_MISMATCH"
        if strategy_lab is None or not strategy_lab.eligibility(proposal_id)["eligible_for_review"]:
            return "PAPER_STRATEGY_ELIGIBILITY_CHANGED"
        generation = store.signal_generations.get_by_signal(str(ticket.signal_id))
        if ticket.signal is None or generation is None \
                or generation.get("strategy_name") != ticket.strategy \
                or generation.get("strategy_version") != proposal["strategy_version_id"]:
            return "PAPER_STRATEGY_REQUIRES_TRUSTED_VERSIONED_SIGNAL"
        trusted_signal = dict(generation["payload"]["signal"])
        if datetime.fromisoformat(trusted_signal["timestamp"]) != ticket.signal.timestamp:
            return "PAPER_STRATEGY_SIGNAL_TIMESTAMP_CHANGED"
        trusted_signal["timestamp"] = ticket.signal.timestamp
        if to_json(ticket.signal) != to_json(trusted_signal) \
                or ticket.stop_loss != ticket.signal.stop_loss \
                or ticket.take_profit != ticket.signal.take_profit:
            return "PAPER_STRATEGY_SIGNAL_OR_PROTECTION_CHANGED"
        if datetime.fromisoformat(generation["evaluation_as_of"]) < datetime.fromisoformat(
                store.strategy_lab.state(proposal_id)["updated_at"]):
            return "PAPER_STRATEGY_SIGNAL_PREDATES_ACTIVATION"
        return None

    paper = TradingService(
        mode=TradingMode.PAPER, risk_engine=risk_engine,
        order_manager=order_manager, portfolio=portfolio, instruments=instruments,
        quotes=quotes,
        market_stats=market_stats, sector_of=sector_of, store=store, gate=gate,
        strategy_approval=strategies.check_live, provenance_source=paper_version_info,
        sizing_limits=sizing_limits, clock=now, paper_strategy_gate=paper_strategy_gate,
        allocation_account=trade_proposals._account_context if allocation else None,
        count_opening_trades=count_opening_trades)
    max_execution_data_age = timedelta(
        seconds=settings.max_market_data_age_seconds)
    paper_proposal_execution = PaperProposalExecutionService(
        store=store,
        trading=paper,
        instruments=instruments,
        markets=registry,
        quotes=quotes,
        update_price=broker.update_price,
        strategies=registered_research_strategies,
        max_age=max_execution_data_age,
        clock=now,
        quote_provider=market_data.name,
        validate_india_bracket=india_paper,
    )
    paper_position_manager = PaperPositionManager(
        store=store,
        trading=paper,
        instruments=instruments,
        markets=registry,
        quotes=quotes,
        update_price=broker.update_price,
        max_age=max_execution_data_age,
        evaluation_repository=store.position_exit_evaluations,
        clock=now,
    )
    if india_direct_decisions:
        paper_position_manager.india_profit_slippage = settings.risk.max_slippage_bps / 10_000
        fraction = float(env.get("INDIA_PAPER_PARTIAL_PROFIT_FRACTION") or 0)
        if not 0 <= fraction < 1:
            raise ConfigurationError("INDIA_PAPER_PARTIAL_PROFIT_FRACTION must be in [0, 1)")
        paper_position_manager.india_partial_profit_fraction = fraction
    if real_market_us:
        paper_position_manager.us_profit_slippage = us_friction / 10_000
        if us_ai_watch:
            paper_position_manager.exit_book = broker.execution_book
        fraction = float(env.get("US_PAPER_PARTIAL_PROFIT_FRACTION") or 0)
        if not 0 <= fraction < 1:
            raise ConfigurationError("US_PAPER_PARTIAL_PROFIT_FRACTION must be in [0, 1)")
        paper_position_manager.us_partial_profit_fraction = fraction
    paper_cycle_limits = tuple(
        limit for limit in (
            autonomous_research.settings.max_candidates,
            candidate_research.settings.max_candidates,
        ) if limit is not None
    ) if autonomous_research is not None else ()
    autonomous_paper_trading = (
        AutonomousPaperTradingService(
            repository=store.autonomous_paper_cycles,
            research=autonomous_research,
            signals=signal_generation,
            proposals=trade_proposals,
            execution=paper_proposal_execution,
            positions=paper_position_manager,
            gate=gate,
            max_candidates=min(paper_cycle_limits) if paper_cycle_limits else None,
            clock=now,
            discovery=_discovery_from_env(env),
            exploratory=_exploratory_from_env(env),
        )
        if autonomous_research is not None and not personal_research_mode else None
    )
    research_pipeline = None
    market_intelligence = None
    if research_analyst is not None:
        research_evidence_producers = []
        if fundamental_observation_provider is not None:
            research_evidence_producers.append(FundamentalEvidenceProducer(
                fundamental_observation_provider))
        if sector_observation_provider is not None:
            research_evidence_producers.append(SectorEvidenceProducer(
                sector_observation_provider))
        news_evidence_producer = None
        if raw_news_provider is not None:
            news_evidence_producer = NewsEvidenceProducer(
                raw_news_provider,
                research_analyst,
                limit=5,
                repository=store.news,
            )
        research_pipeline = StrategyResearchPipeline(
            market_data,
            research_analyst,
            registered_research_strategies,
            trading_service=paper,
            news_evidence_producer=news_evidence_producer,
            research_evidence_producers=tuple(research_evidence_producers),
        )
        if news_evidence_producer is not None:
            market_intelligence = MarketIntelligenceOrchestrator(research_pipeline)
    recovery = RecoveryManager(store=store, order_manager=order_manager, portfolio=portfolio,
                               broker=broker, gate=gate, clock=now,
                               execution_boundary=paper.paper_monitoring)
    # connects the broker, restores orders, and halts entries on any discrepancy
    recovery.recover()
    if india_paper and broker.durable_execution:
        paper_position_manager.reconcile_execution = recovery.reconcile_interrupted_paper_execution
    india_readiness = IndiaPaperReadiness(
        execution_market=execution_market, instruments=instruments, markets=registry,
        portfolio=portfolio, provider=market_data, recovery=recovery,
        starting_cash_explicit=bool((env.get("PAPER_STARTING_CASH") or "").strip()), clock=now,
        synthetic_paper_feed=synthetic_india and isinstance(raw_market_data, MockProvider)
        and raw_market_data.synthetic_india,
        synthetic_paper_ids=frozenset(nifty50_definition.instrument_ids if nifty50_definition else ()),
        upstox_paper_ids=frozenset(instruments) if real_market_india else frozenset(),
        upstox_quote_ready=(lambda iid: raw_market_data.execution_book(iid) is not None)
        if real_market_india else None)
    logger.info("paper worker scope configured", execution_market=execution_market,
                base_currency=settings.base_currency, scheduling_scope="SINGLE_MARKET",
                paper_auto_loop=env.get("PAPER_AUTO_LOOP", "false"))
    if personal_research_mode:
        gate.halt("PERSONAL_RESEARCH", "recommendations only; execution is disabled")
    personal_research = PersonalResearchService(
        store, scanner, market_data,
        {key: instrument for key, instrument in instruments.items() if instrument.market in research_markets},
        registry,
        registered_research_strategies, research_sessions or {},
        candidate_research, candidate_assessment,
        default_market=settings.markets[0],
        clock=now,
    )

    live_strategies = tuple(s.strip() for s in (
        env.get("LIVE_STRATEGIES") or "").split(",") if s.strip())
    alerts = AlertManager(logger)
    kill_switch = KillSwitch(gate, services=lambda: [
                             paper], store=store, logger=logger, alerts=alerts, clock=now)
    kill_switch.restore()  # an engaged kill switch survives restarts
    continuity_instrument = None
    if us_monitoring is not None or us_ai_watch:
        continuity_universe = (
            env.get("PAPER_AUTO_LOOP_UNIVERSE") or f"{execution_market}_ALL").strip()
        continuity_instrument = _us_continuity_instrument(
            store, instruments, universe_provider, continuity_universe)
        if us_monitoring is not None:
            us_monitoring.continuity_instrument_id = continuity_instrument.instrument_id
    elif india_paper and execution_market == "IN":
        continuity_instrument = instruments.get("XNSE:RELIANCE")
    paper_loop = _paper_loop_from_env(
        env, personal_research_mode=personal_research_mode,
        cycles=autonomous_paper_trading, positions=paper_position_manager,
        gate=gate, markets=registry, settings=settings, clock=now,
        continuity_probe=(lambda: market_data.get_quote(continuity_instrument))
        if continuity_instrument is not None else None)
    if paper_loop is not None:
        if research_analyst is None:
            paper_loop.entry_readiness_check = lambda: "AI_RESEARCH_PROVIDER_NOT_CONFIGURED"
        else:
            def ai_entry_readiness() -> str | None:
                healthy, detail = research_analyst.health_check()
                return None if healthy else f"AI_MODEL_UNAVAILABLE: {detail}"

            paper_loop.entry_readiness_check = ai_entry_readiness
        autonomous_paper_trading.session_shortlists = True
        paper_loop.progressive_india_research = (
            execution_market == "IN" and india_paper
            and autonomous_paper_trading.exploratory
            and paper_loop.settings.universe_id == "IN_NIFTY50")
        if india_direct_decisions and not paper_loop.progressive_india_research:
            raise ConfigurationError("Direct decisions require the existing progressive Nifty 50 paper loop")
        if ai_led_paper and not us_ai_watch and not india_conditional_watch:
            paper_loop.research_offset_minutes = 5
        if (synthetic_us or real_market_us) and autonomous_paper_trading.exploratory:
            if synthetic_us and not isinstance(raw_market_data, MockProvider):
                raise ConfigurationError("US synthetic paper requires the mock provider")
            if real_market_us and us_monitoring is None and not us_ai_watch:
                raise ConfigurationError("US real-market paper requires an approved monitoring feed")
            universe = paper_loop.settings.universe_id
            _, members = universe_provider.get_universe(universe)
            paper_loop.settings = replace(
                paper_loop.settings, interval_minutes=15, monitor_interval_seconds=60,
                top_n=min(paper_loop.settings.top_n or 25, 25))
            paper_loop.progressive_us_universe_size = len(members)
            autonomous_paper_trading.progressive_us_universe = universe
            # Apply the 25-name ceiling to each research shortlist, while leaving
            # lower-scoring universe members eligible for the next batch.
            autonomous_research.settings = replace(autonomous_research.settings, max_candidates=None)
            candidate_research.settings = replace(candidate_research.settings, max_candidates=None)
            paper_loop.paper_execution_reconciled = lambda: recovery.execution_ready
            entry_check = IndiaPaperEntryCheck(
                store=store, signals=signal_generation, provider=market_data,
                instruments=instruments, markets=registry, clock=now, market="US",
                validity=timedelta(minutes=15), flatten_minutes=paper_loop.settings.eod_flatten_minutes,
                slippage_bps=us_friction, fee_estimator=us_paper_fee, risk_cutoff=end,
                minimum_net_reward_risk=us_min_rr if us_ai_watch else 0.,
                stop_stress_bps=us_stop_stress if us_ai_watch else 0.,
                remaining_daily_loss=(lambda at: min(
                    us_remaining_daily_loss(at), portfolio.equity * settings.risk.risk_per_trade_pct))
                if us_ai_watch else None,
                use_stressed_reward_risk=us_ai_watch,
                entry_book=alpaca_watch_feed.entry_book if us_ai_watch else None,
                entry_permission=paper_loop.pending_fill_blocker if us_ai_watch else None)
            broker.pending_entry_check = entry_check
            paper_position_manager.pending_entry_check = entry_check
            paper_position_manager.cancel_pending_entry = broker.cancel_order
            orb = registered_research_strategies.get("orb_vwap")
        if synthetic_us and autonomous_paper_trading.exploratory:
            paper_loop.india_shadow = IndiaPaperShadow(
                audit=store.audit, provider=market_data, analyst=research_analyst,
                instruments={item.instrument_id: item for item in members}, market="US",
                slippage_bps=US_PAPER_FRICTION_BPS, clock=now, max_notional=limits.max_order_notional,
                max_quantity=limits.max_position_quantity, fee_estimator=us_paper_fee,
                strategy_config=orb.config if orb is not None else None,
                session_facts=lambda day: paper_session_facts(
                    store, day, zone="America/New_York", universe=universe, currency="USD"))
            candidate_assessment.synthetic_shadow_history = paper_loop.india_shadow.prior_learning
        if paper_loop.progressive_india_research and (real_market_india or raw_market_data.name == "mock"):
            paper_loop.paper_execution_reconciled = lambda: recovery.execution_ready
            try:
                validity = int(env.get("INDIA_PAPER_PENDING_ENTRY_MINUTES", "15"))
                if not 1 <= validity <= 375:
                    raise ValueError
            except (ValueError, TypeError):
                raise ConfigurationError("INDIA_PAPER_PENDING_ENTRY_MINUTES must be from 1 to 375") from None
            entry_check = IndiaPaperEntryCheck(
                store=store, signals=signal_generation, provider=raw_market_data,
                instruments=instruments, markets=registry, clock=now,
                validity=timedelta(minutes=validity),
                flatten_minutes=paper_loop.settings.eod_flatten_minutes,
                slippage_bps=settings.risk.max_slippage_bps, risk_cutoff=end,
                minimum_net_reward_risk=india_min_net_rr, stop_stress_bps=india_stop_stress,
                remaining_daily_loss=india_remaining_daily_loss, use_stressed_reward_risk=real_market_india)
            broker.pending_entry_check = entry_check
            paper_position_manager.pending_entry_check = entry_check
            paper_position_manager.cancel_pending_entry = broker.cancel_order
        if paper_loop.progressive_india_research and synthetic_india and raw_market_data.name == "mock":
            paper_loop.india_shadow = IndiaPaperShadow(
                audit=store.audit, provider=raw_market_data, analyst=research_analyst,
                instruments={key: instrument for key, instrument in instruments.items()
                             if instrument.market == "IN" and instrument.exchange == "XNSE"},
                slippage_bps=settings.risk.max_slippage_bps, clock=now,
                session_facts=lambda day: paper_session_facts(store, day))
            candidate_assessment.synthetic_shadow_history = paper_loop.india_shadow.prior_learning
        if india_paper:
            paper_loop.entry_account_check = broker.cumulative_entry_blocker
        if india_research_assistant and not india_direct_decisions:
            from ..core.ai.trading_plan import TradingPlan

            def check_relative_watch(row):
                from ..core.data.provider import DataProviderError

                at = now()
                item = instruments[row["instrument_id"]]
                if at >= datetime.fromisoformat(row["expires_at"]):
                    return {"status": "EXPIRED", "reason": "AI_PLAN_EXPIRED"}
                if row["decision"] == "WAIT":
                    try:
                        quote = market_data.get_quote(item)
                        bars = market_data.get_ohlcv(item, "5m", at - timedelta(minutes=30), at)
                        closed = bars.loc[bars.index <= at - timedelta(minutes=5)]
                        if not closed.empty and timedelta() <= now() - quote.timestamp <= timedelta(seconds=30):
                            return {"status": "WAIT", "reason": "AI_LEVELS_UNSUPPORTED",
                                    "completed_close": float(closed.close.iloc[-1]),
                                    "completed_bar_at": closed.index[-1].isoformat()}
                    except DataProviderError:
                        pass
                    return {"status": "WAIT", "reason": "UPSTOX_EVIDENCE_UNAVAILABLE"}
                if row.get("plan"):
                    plan = TradingPlan.model_validate(row["plan"])
                    try:
                        quote = market_data.get_quote(item)
                    except DataProviderError:
                        return {"status": "WAIT", "reason": "UPSTOX_EVIDENCE_UNAVAILABLE"}
                    at = now()
                    buy = row["direction"] == "LONG"
                    slip = settings.risk.max_slippage_bps / 10_000
                    if not quote.bid or not quote.ask or not 0 < quote.bid <= quote.ask:
                        return {"status": "WAIT", "reason": "UPSTOX_BOOK_UNAVAILABLE_OR_STALE"}
                    fill = (quote.ask if buy else quote.bid) * (1 + slip if buy else 1 - slip)
                    local = at.astimezone(ZoneInfo(item.timezone))
                    blocker = plan.entry_blocker(
                        direction=row["direction"], now=at, cutoff=datetime.combine(local.date(), end, local.tzinfo),
                        quote_at=quote.timestamp, last=quote.price, executable=fill,
                        quote_limit=timedelta(seconds=30))
                    if blocker:
                        return {"status": "WAIT", "reason": blocker}
                    gross = portfolio.gross_exposure
                    sized = size_position(
                        item, OrderSide.BUY if buy else OrderSide.SELL, entry_price=fill, stop_price=plan.stop,
                        equity=portfolio.equity, available_cash=max(0, portfolio.cash_base - portfolio.equity * reserve_pct),
                        limits=sizing_limits, gross_exposure=gross)
                    if not sized.approved:
                        return {"status": "WAIT", "reason": sized.reason}
                    half_spread = (quote.ask - quote.bid) / (quote.ask + quote.bid)
                    factor = 1 - half_spread if buy else 1 + half_spread
                    costs = paper_entry_economics(
                        sized.quantity, fill, plan.target * factor, plan.stop * factor, buy=buy,
                        slippage=slip, stop_stress_bps=india_stop_stress,
                        fee_estimator=lambda qty, price, sell: synthetic_cnc_fee(
                            qty, price, OrderSide.SELL if sell else OrderSide.BUY))
                    reason = ("NET_PROFIT_NON_POSITIVE" if costs["net_pnl"] <= 0 else
                              "STRESSED_REWARD_RISK_BELOW_2" if costs["stressed_net_reward_risk"] < india_min_net_rr else
                              "STRESSED_LOSS_OVER_DAILY_BUDGET" if costs["stressed_net_stop_loss"] > india_remaining_daily_loss(at)
                              else "RESEARCH_ASSISTANT_ACCEPTANCE_PENDING")
                    return {"status": "WAIT", "reason": reason, "quantity": sized.quantity,
                            "plan": row["plan"], "economics": costs}
                plan, blocker = autonomous_research.validate_relative_plan(row, item.instrument_id)
                if plan is None:
                    return {"status": "WAIT", "reason": blocker}
                row["plan"] = plan.model_dump(mode="json")
                return check_relative_watch(row)

            paper_loop.relative_watch_check = check_relative_watch
            paper_loop.entry_account_check = lambda: (
                broker.cumulative_entry_blocker() or "RESEARCH_ASSISTANT_ACCEPTANCE_PENDING")
        if india_direct_decisions:
            trade_proposals.india_direct_decisions = True
            entry_check.direct_risk_budget = lambda: portfolio.equity * settings.risk.risk_per_trade_pct
            if not _env_bool(env, "INDIA_DIRECT_PAPER_ENTRIES", False):
                paper_loop.entry_account_check = lambda: "DIRECT_EXPERIMENT_ACCEPTANCE_PENDING"

            def direct_exit_decision(position, at):
                batches = store.db.query(
                    "SELECT payload FROM autonomous_research_runs WHERE status='COMPLETE' "
                    "AND as_of>=? ORDER BY as_of DESC LIMIT 1",
                    ((at - timedelta(minutes=15)).isoformat(),))
                if not batches:
                    return False
                rows = (json.loads(batches[0]["payload"]).get("shortlist") or {}).get("candidates", ())
                return any(
                    row.get("instrument_id") == position.instrument_id and row.get("decision") == "SELL"
                    and row.get("direction") == position.side.value
                    and position.opened_at < datetime.fromisoformat(row["research_at"]) <= at
                    < datetime.fromisoformat(row["expires_at"]) for row in rows
                )

            paper_position_manager.direct_exit_decision = direct_exit_decision
        if india_conditional_watch or us_ai_watch:
            if india_conditional_watch:
                paper_loop.single_batch_per_round = True
                paper_loop.background_research = True
                entry_check.preload_watch_candles = True
                trade_proposals.india_watch_immediate_buy = True
                autonomous_research.retry_india_watch_checkpoints = True
                signal_generation.india_watch_retry_economics = lambda generation_id: bool(store.db.query(
                    "SELECT 1 FROM risk_evaluations WHERE generation_id=? AND status='REJECTED' "
                    "AND reason='MIN_NET_REWARD_RISK_NOT_MET' AND NOT EXISTS "
                    "(SELECT 1 FROM trade_proposals WHERE signal_id=risk_evaluations.signal_id) LIMIT 1",
                    (generation_id,)))
                database_url = settings.database_url.reveal()
                if real_market_india and database_url.startswith("sqlite:///") and "IN" in (research_sessions or {}):
                    from scripts.actual_market_paper_close import india_watch_close, scheduled_close

                    close_handler = scheduled_close if _env_bool(env, "INDIA_SCHEDULED_CLOSE", False) else india_watch_close
                    paper_loop.india_learning_close = lambda close: close_handler(
                        store, Path(database_url.removeprefix("sqlite:///")), raw_market_data,
                        instruments, research_sessions["IN"], close,
                        flatten_minutes=paper_loop.settings.eod_flatten_minutes,
                        slippage=settings.risk.max_slippage_bps / 10_000,
                        reward_risk=india_min_net_rr, stress_bps=india_stop_stress, budget=max_notional,
                        fallback_rr=registered_research_strategies["ai_plan"].fallback_reward_risk)
            def current_watch(at):
                batches = store.db.query(
                    "SELECT run_id,payload FROM autonomous_research_runs "
                    "WHERE status IN ('COMPLETE','PARTIAL') AND as_of>=? ORDER BY as_of DESC LIMIT 8",
                    ((at - timedelta(minutes=60)).isoformat(),))
                found = {}
                seen = set()
                for batch in batches:
                    rows = (json.loads(batch["payload"]).get("shortlist") or {}).get("candidates", ())
                    for row in rows:
                        decision = row.get("decision")
                        identity = row["instrument_id"]
                        if identity in seen or decision not in {"WATCH", "SELL"}:
                            continue
                        seen.add(identity)
                        if decision == "WATCH" and at < datetime.fromisoformat(row["expires_at"]):
                            found[identity] = (batch["run_id"], row["research_at"])
                return dict(list(found.items())[:25]) if us_ai_watch else found

            paper_loop.conditional_watch_runs = lambda at: list(dict.fromkeys(
                run_id for run_id, _ in current_watch(at).values()))
            entry_check.direct_watch_current = lambda row, at: (
                current_watch(at).get(row["instrument_id"], (None, None))[1] == row["research_at"])
            autonomous_paper_trading.conditional_watch_current = lambda row, at: (
                entry_check.direct_watch_current(row, at)
                and not store.db.query(
                    "SELECT 1 FROM orders o JOIN generated_strategy_signals g ON g.signal_id=o.signal_id "
                    "WHERE o.instrument_id=? AND o.filled_quantity>0 "
                    "AND json_extract(g.payload,'$.ai_shortlist.research_at')=? "
                    "AND json_extract(g.payload,'$.ai_shortlist.original_decision')='WATCH' LIMIT 1",
                    (row["instrument_id"], row["research_at"])))
            if us_ai_watch:
                paper_loop.single_batch_per_round = True
                paper_loop.background_research = True
                autonomous_paper_trading.candidate_book_blocker = alpaca_watch_feed.watch_blocker
                alpaca_watch_feed.configure_paper_stream(
                    lambda: current_watch(now()), lambda: paper.monitoring_instrument_ids("US"),
                    continuity_instrument, paper_loop.protective_monitor.status)
                paper_loop.monitoring_capacity = alpaca_watch_feed
        autonomous_paper_trading.entry_permission = paper_loop.submission_blocker
        autonomous_paper_trading.operational_status = lambda: {
            "entry_pause_reason": paper_loop.submission_blocker(),
            "monitoring_capacity": paper_loop.monitoring_capacity.status()
            if paper_loop.monitoring_capacity is not None else None,
            "protective_monitor": (
                paper_loop.protective_monitor.status() if paper_loop.protective_monitor is not None else None),
        }
        definition, members = universe_provider.get_universe(paper_loop.settings.universe_id)
        if definition.markets != (execution_market,) or any(
                instrument.market != execution_market for instrument in members):
            raise ConfigurationError(["paper loop universe must contain only the execution market"])
        if us_monitoring is not None:
            us_monitoring.required = lambda: paper.monitoring_instrument_ids("US")
            us_monitoring.universe_size = lambda: len(
                universe_provider.get_universe(paper_loop.settings.universe_id)[1])
            us_monitoring.watched_size = lambda: sum(
                1 for row in store.watchlist.list()
                if row["instrument_id"] in instruments
                and instruments[row["instrument_id"]].market == "US")
            us_monitoring.max_positions = limits.max_open_positions
            us_monitoring.max_trades = limits.max_trades_per_day
            us_monitoring.candidate_limit = (
                min(25, paper_loop.settings.top_n or autonomous_paper_trading.max_candidates or 25))
            us_monitoring.session_shortlists = True
            us_monitoring.research_interval_minutes = paper_loop.settings.interval_minutes
            us_monitoring.alerts = alerts
            us_monitoring.monitor_status = paper_loop.protective_monitor.status
            paper_loop.monitoring_capacity = us_monitoring
    if paper_loop is not None:
        previous_control = store.audit.latest(("PAPER_LOOP_ENTRIES_PAUSED", "PAPER_LOOP_ENTRIES_RESUMED"))
        paper_loop.set_entries_enabled(
            previous_control is None or previous_control["action"] == "PAPER_LOOP_ENTRIES_RESUMED",
            operator="system:startup", reason="restore persisted automatic-entry control")

        def record_loop_control(enabled: bool, operator: str, reason: str) -> None:
            store.audit.append(
                operator, "PAPER_LOOP_ENTRIES_RESUMED" if enabled else "PAPER_LOOP_ENTRIES_PAUSED",
                "paper-loop", "automatic-entries",
                {"reason": reason, "at": now(), "exits_remain_enabled": True})

        paper_loop.record_control = record_loop_control

        def record_loop_failure(event: dict[str, Any]) -> None:
            store.system_events.record(
                "paper_loop", "ERROR",
                f"PAPER_LOOP_{event['phase']}_{event['reason_code']}",
                timestamp=datetime.fromisoformat(event["at"]),
                correlation_id=event.get("run_id"), payload=event)

        paper_loop.record_failure = record_loop_failure
        protective_monitor = paper_loop.protective_monitor
        if protective_monitor is not None:
            def protection_health() -> CheckResult:
                status = protective_monitor.status()
                state = status["state"]
                failed = status["enabled"] and (state in {"STALLED", "STALE", "STOPPED"}
                    or (state == "FAILED" and status["consecutive_failures"] >= 2))
                return CheckResult(not failed, state)

            health.register_check("protection", protection_health)

            def paper_entry_blocker() -> str | None:
                return paper_loop.submission_blocker()

            def paper_monitoring_check() -> dict[str, Any]:
                reason = paper_entry_blocker()
                if reason and paper_loop.monitoring_capacity is not None:
                    return {"incomplete": True, "positions": [
                        {"status": "MONITOR_FAILED", "error": reason}]}
                return protective_monitor.scan_check()

            paper.entry_admission = paper_entry_blocker
            autonomous_paper_trading.monitoring_check = paper_monitoring_check
    # A polling paper loop has no continuous feed between ticks, so the feed-staleness trigger would
    # always fire; per-order quote freshness is still enforced by quote validation and RiskEngine.
    monitor = AutoTriggerMonitor(
        kill_switch, portfolio=portfolio, health=health,
        policy=AutoTriggerPolicy(
            settings.risk.max_daily_loss_pct, settings.risk.max_drawdown_pct),
        data_expected=lambda: paper_loop is None and registry.is_regular_session(execution_market, now()),
        unexpected_positions=lambda: [
            d.subject for d in reconcile_positions(portfolio, broker)],
        cancel_open_orders=(env.get("KILL_SWITCH_CANCEL_ORDERS") or "").lower() == "true")
    auto_monitor_interval = (
        float(env.get("KILL_SWITCH_INTERVAL_SECONDS") or 5)
        if not personal_research_mode and (env.get("KILL_SWITCH_AUTO") or "").lower() == "true" else None)
    checker = LiveReadinessChecker(
        settings=settings, broker=broker, store=store, health=health, recovery=recovery, gate=gate,
        risk_engine=risk_engine, risk_limits=limits, registry=strategies, live_strategies=live_strategies,
        kill_switch_available=kill_switch.available, clock=now)
    strategy_lab = StrategyLabService(
        store, candidate_assessment, market_data, instruments, research_sessions,
        sizing_limits, clock=now,
        max_active_versions=20 - len(registered_research_strategies),
        flatten_minutes=paper_loop.settings.eod_flatten_minutes if paper_loop is not None else 10,
    ) if candidate_assessment is not None else None
    if strategy_lab is not None:
        prospective = ProspectiveEvidenceService(
            store, clock=now, strategies=lambda: registered_research_strategies,
            risk_assumptions={"limits": {
                key: value.total_seconds() if isinstance(value, timedelta) else value
                for key, value in asdict(limits).items()}, "limits_duration_unit": "seconds",
                              "sizing": sizing_limits,
                              "execution_mode": "PAPER", "research_is_risk_approval": False},
            provider=market_data.name)
        candidate_assessment.decision_snapshot = prospective.snapshot
        if paper_loop is not None:
            paper_loop.reconcile_advisory_evidence = (
                (lambda: prospective.reconcile(short_writes=True))
                if india_conditional_watch else prospective.reconcile)
        strategy_ranking = StrategyRankingService(store, outcome_feedback, clock=now)
        strategy_ranking.strategy_source = lambda: registered_research_strategies
        candidate_assessment.outcome_feedback = strategy_ranking.evidence
        candidate_assessment.strategy_ranker = strategy_ranking.rank
        base_catalog = dict(registered_research_strategies)
        base_allowlist = autonomous_research.settings.strategy_allowlist if autonomous_research else ()

        def refresh_paper_strategies() -> None:
            active = strategy_lab.paper_versions(active_only=True)
            if len(base_catalog) + len(active) > 20:
                raise ValueError("paper strategy catalog exceeds 20 entries")
            paper_version_registry.update(strategy_lab.paper_versions())
            registered_research_strategies.clear()
            registered_research_strategies.update({**base_catalog, **active})
            signal_generation.strategies = dict(registered_research_strategies)
            paper_proposal_execution.strategies = dict(registered_research_strategies)
            if autonomous_research is not None:
                autonomous_research.settings = replace(
                    autonomous_research.settings, strategy_allowlist=tuple(base_allowlist) + tuple(active))

        candidate_assessment.automatic_evidence_max_age = _evidence_max_age_from_env(env)

        def automatic_qualification(name: str, instrument_id: str) -> str | None:
            """Automatic selection needs an active, human-approved, evidence-qualified lab version."""
            if not name.startswith("lab_"):
                return "NOT_A_QUALIFIED_LAB_VERSION"
            evidence_max_age = candidate_assessment.automatic_evidence_max_age
            if evidence_max_age is None:
                return "AUTOMATIC_EVIDENCE_EXPIRY_UNSET"
            proposal_id = name[4:]
            proposal = store.strategy_lab.get(proposal_id)
            if proposal is None or store.strategy_lab.state(proposal_id)["state"] != "ACTIVE_FOR_PAPER":
                return "PAPER_STRATEGY_NOT_ACTIVE"
            if proposal["instrument_id"] != instrument_id:
                return "PAPER_STRATEGY_INSTRUMENT_MISMATCH"
            eligibility = strategy_lab.eligibility(proposal_id)
            if not eligibility["eligible_for_review"]:
                return "PAPER_STRATEGY_ELIGIBILITY_CHANGED"
            holdout = next((item for item in store.strategy_lab.evaluations(proposal_id)
                            if item["evaluation_id"] == eligibility["holdout_evaluation_id"]), None)
            if holdout is None:
                return "QUALIFIED_PREREGISTERED_HOLDOUT_REQUIRED"
            if now() - datetime.fromisoformat(holdout["end"]) > evidence_max_age:
                return "AUTOMATIC_EVIDENCE_EXPIRED"
            return None

        candidate_assessment.automatic_qualification = automatic_qualification
        strategy_lab.on_state_change = refresh_paper_strategies
        strategy_lab.open_entry_orders = lambda name: any(
            order.strategy == name and order.trade_intent in {TradeIntent.BUY, TradeIntent.SHORT_SELL}
            for order in paper.order_manager.open_orders())
        signal_generation.strategy_refresh = refresh_paper_strategies
        paper_proposal_execution.strategy_refresh = refresh_paper_strategies
        if autonomous_research is not None:
            autonomous_research.strategy_refresh = refresh_paper_strategies
        refresh_paper_strategies()
    watch_providers: dict[str, Any] = {}
    watch_ages: dict[str, timedelta] = {}
    from ..core.resilience import RetryPolicy
    try:
        for code in settings.markets:
            scoped = market_provider_env(env, code)
            provider_name = dict(settings.data_provider_routes).get(code, settings.data_provider)
            raw = ((alpaca_watch_feed or us_monitoring) if code == "US" and (alpaca_watch_feed or us_monitoring) else
                   market_data_provider or create_market_data_provider(
                       provider_name, instruments, markets=registry, env=scoped))
            watch_ages[code] = timedelta(seconds=int(
                env.get(f"MARKET_WATCH_MAX_AGE_SECONDS_{code}")
                or settings.max_market_data_age_seconds))
            if not 0 < watch_ages[code].total_seconds() <= settings.max_market_data_age_seconds:
                raise ValueError("watch freshness must be positive and no looser than execution freshness")
            watch_providers[code] = ResilientProvider(
                raw, policy=DataPolicy(
                    timeout_seconds=2, max_quote_age=timedelta(days=36500),
                    max_rate_limit_wait=0, retry=RetryPolicy(max_attempts=1)), clock=now)
    except (TypeError, ValueError):
        for provider in watch_providers.values():
            provider.close()
        raise
    market_watch = MarketWatch(instruments, registry, store.watchlist, watch_providers,
                               max_age=watch_ages, clock=now)
    india_execution_settings = IndiaExecutionSettings.from_env(env)
    india_live_ledger = None
    if india_execution_settings.mode.value != "PAPER":
        live_db_setting = india_execution_settings.live_database
        live_db_url = live_db_setting if "://" in live_db_setting else f"sqlite:///{live_db_setting}"
        india_live_db = open_database(live_db_url)
        try:
            if local_india:
                if not isinstance(india_live_db, SQLiteDatabase):
                    raise ConfigurationError(["India local production execution storage must be SQLite"])
                india_live_db.require_durable_worker_storage()
            india_live_ledger = IndiaLiveLedger(
                india_live_db, clock=now,
                data_retention_permitted=(
                    india_execution_settings.data_retention_permission_confirmed))
        except Exception:
            india_live_db.close()
            raise
    india_live_executor = None
    india_live_monitor = None
    if india_live_broker is None and _env_bool(env, "KITE_BROKER_ENABLED", False):
        if india_execution_settings.mode is not IndiaExecutionMode.LIVE_MANUAL:
            raise ConfigurationError("KITE_BROKER_ENABLED requires INDIA_EXECUTION_MODE=LIVE_MANUAL")
        if india_live_ledger is None:
            raise ConfigurationError("KITE_BROKER_ENABLED requires the isolated India live ledger")
        if "IN" not in settings.markets:
            raise ConfigurationError("KITE_BROKER_ENABLED requires IN in MARKETS")
        environment = env.get("KITE_ENVIRONMENT", "production").strip().lower()
        if environment == "sandbox" and not _env_bool(env, "KITE_SANDBOX_TESTING_ENABLED", False):
            raise ConfigurationError("KITE_ENVIRONMENT=sandbox requires KITE_SANDBOX_TESTING_ENABLED=true")
        if environment == "production" and not _env_bool(
                env, "KITE_LIVE_MARKET_DATA_PERMISSION_CONFIRMED", False):
            raise ConfigurationError(
                "Kite production streaming requires confirmed market-data permission")
        india_live_broker = _kite_broker_from_env(
            env, store, registry, instruments, india_execution_settings, clock=now)
    if india_live_broker is not None:
        if india_execution_settings.mode is not IndiaExecutionMode.LIVE_MANUAL:
            raise ConfigurationError("injected India broker is supported only in LIVE_MANUAL mode")
        if india_live_ledger is None:
            raise ConfigurationError("an injected India broker requires an isolated live ledger")
        try:
            monitor_interval = float(env.get("INDIA_LIVE_MONITOR_INTERVAL_SECONDS", "5"))
            entry_monitor_interval = float(env.get(
                "INDIA_LIVE_ENTRY_MONITOR_INTERVAL_SECONDS", "10"))
            reconciliation_interval = float(env.get(
                "INDIA_LIVE_RECONCILIATION_INTERVAL_SECONDS", "60"))
            monitor_backoff = float(env.get("INDIA_LIVE_MONITOR_MAX_BACKOFF_SECONDS", "900"))
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"invalid India live monitor settings: {exc}") from None
        india_live_executor = IndiaLiveExecutionService(
            settings=india_execution_settings, ledger=india_live_ledger,
            broker=india_live_broker, clock=now,
            max_monitor_age=timedelta(seconds=monitor_interval * 1.5),
            max_reconciliation_age=timedelta(
                seconds=max(90, reconciliation_interval * 1.5)),
            markets=registry, entry_charge_estimator=estimate_india_pilot_leg,
            use_settlement_charges=local_india,
            estimated_slippage_bps=settings.risk.max_slippage_bps if local_india else 0.0,
            settlement_tariff_confirmed=_env_bool(env, "KITE_RESIDENT_RETAIL_TARIFF_CONFIRMED", False)
            if local_india else False)
        try:
            india_live_monitor = IndiaLiveMonitor(
                india_live_executor, interval_seconds=monitor_interval,
                entry_interval_seconds=entry_monitor_interval,
                reconciliation_interval_seconds=reconciliation_interval,
                max_backoff_seconds=monitor_backoff, clock=now, machine_wide_lease=local_india)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"invalid India live monitor settings: {exc}") from None
    india_candidate_watch = None
    if (india_live_executor is not None and autonomous_research is not None
            and signal_generation is not None and trade_proposals is not None
            and callable(getattr(india_live_broker, "stream_quote", None))):
        trade_proposals.closed_india_proposal_ids = india_live_ledger.closed_proposal_ids
        try:
            research_interval = int(env.get("INDIA_RESEARCH_INTERVAL_SECONDS", "0"))
            if research_interval != 0 and not 900 <= research_interval <= 3600:
                raise ValueError("expected 0 or an interval from 900 to 3600 seconds")
        except (ValueError, TypeError) as exc:
            raise ConfigurationError(f"invalid India research cadence: {exc}") from None
        india_candidate_watch = IndiaCandidateWatch(
            india_live_executor, autonomous_research, signal_generation, trade_proposals,
            research_interval_seconds=research_interval,
            scheduled_instruments=nifty50_definition.instrument_ids if nifty50_definition else ())
    return ApiContext(settings=settings, paper=paper, live=None, store=store, health=health,
                      market_watch=market_watch,
                      api_token=token, gate=gate, recovery=recovery, markets=registry, readiness=checker,
                      prospective=prospective if strategy_lab is not None else None,
                      kill_switch=kill_switch, monitor=monitor, market_data=market_data,
                      instruments=instruments, research_pipeline=research_pipeline,
                      research_sessions=research_sessions or {},
                      market_intelligence=market_intelligence,
                      scanner=scanner,
                      candidate_research=candidate_research,
                      candidate_assessment=candidate_assessment,
                      autonomous_research=autonomous_research,
                      signal_generation=signal_generation,
                      trade_proposals=trade_proposals,
                      paper_proposal_execution=paper_proposal_execution,
                      paper_position_manager=paper_position_manager,
                      autonomous_paper_trading=None if personal_research_mode else autonomous_paper_trading,
                      personal_research=personal_research,
                      personal_research_mode=personal_research_mode,
                      instrument_discovery=discovery,
                      paper_loop=paper_loop,
                      monitoring_capacity=paper_loop.monitoring_capacity if paper_loop is not None else None,
                      india_readiness=india_readiness,
                      india_execution_settings=india_execution_settings,
                      india_live_ledger=india_live_ledger,
                      india_live_executor=india_live_executor,
                      india_live_monitor=india_live_monitor,
                      india_candidate_watch=india_candidate_watch,
                      auto_monitor_interval=auto_monitor_interval,
                      outcome_feedback=outcome_feedback,
                      strategy_ranking=strategy_ranking if strategy_lab is not None else None,
                      strategy_lab=strategy_lab)


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = str(env.get(name, str(default))).strip().lower()
    if value not in {"true", "false"}:
        raise ConfigurationError([f"{name} must be true or false"])
    return value == "true"


def _kite_broker_from_env(env: Mapping[str, str], store: Store, registry: Any,
                          instruments: Mapping[str, Instrument],
                          india_settings: IndiaExecutionSettings, *, clock: Callable[[], datetime]) -> KiteBrokerAdapter:
    """Construct the broker graph without authenticating or making a network request."""
    master_path = (env.get("INDIA_KITE_INSTRUMENT_MASTER_FILE") or "").strip()
    expected_hash = (env.get("INDIA_KITE_INSTRUMENT_MASTER_SHA256") or "").strip().lower()
    expected_universe = (env.get("INDIA_NIFTY50_CONSTITUENTS_SHA256") or "").strip().lower()
    constituents_path = (env.get("INDIA_NIFTY50_CONSTITUENTS_FILE") or "").strip()
    if not master_path or not expected_hash or not constituents_path or not expected_universe:
        raise ConfigurationError(
            "Kite bootstrap requires the reviewed local Nifty 50 and Kite instrument CSVs with SHA-256 values")
    try:
        master_bytes = Path(master_path).read_bytes()
    except OSError:
        raise ConfigurationError("Kite instrument master file could not be read") from None
    import hashlib
    if hashlib.sha256(master_bytes).hexdigest() != expected_hash:
        raise ConfigurationError("Kite instrument master checksum changed after Nifty mapping validation")
    try:
        records = KiteInstrumentMasterCache._parse(master_bytes)
        mapping = {instrument_id: KiteInstrumentMasterCache.find(
            records, "NSE", instrument.symbol)
            for instrument_id, instrument in instruments.items()
            if instrument.market == "IN" and instrument.exchange == "XNSE"}
    except (ValueError, RuntimeError):
        raise ConfigurationError("Kite master could not be joined to reviewed Nifty instruments") from None
    if len(mapping) != 50:
        raise ConfigurationError("Kite broker requires exactly 50 reviewed Nifty 50 instruments")
    client = KiteConnectClient.from_env(
        env, KiteUsageController(store.kite_usage, KiteUsagePolicy.from_env(env), clock=clock))

    def market_status(code: str) -> MarketStatus:
        if code != "IN":
            raise ValueError("Kite broker only supports India")
        checked = clock()
        local = checked.astimezone(ZoneInfo("Asia/Kolkata"))
        market = registry.get("IN")
        if not market.is_exchange_covered(local.date(), "XNSE"):
            return MarketStatus("IN", False, checked, "CALENDAR_UNCOVERED")
        phase = market.phase(checked, "XNSE")
        return MarketStatus("IN", phase is SessionPhase.REGULAR, checked, phase.value)

    cutoffs = None
    cutoff_path = env.get("INDIA_NSE_CUTOFFS_FILE")
    if cutoff_path:
        try:
            cutoffs = NseContinuousCutoffs.load(
                Path(cutoff_path), env.get("INDIA_NSE_CUTOFFS_SHA256", ""),
                {record.trading_symbol for record in mapping.values()})
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ConfigurationError("Invalid reviewed NSE continuous cutoff manifest") from exc

    adapter_ref: dict[str, KiteBrokerAdapter] = {}
    stream = KiteStreamingClient(
        url_factory=lambda: client.websocket_url(
            user_id=adapter_ref["broker"].user_id),
        instrument_tokens={record.instrument_token for record in mapping.values()}, clock=clock)
    broker = KiteBrokerAdapter(
        client, mapping, market_status=market_status, clock=clock,
        max_position_value_inr=india_settings.pilot_limits.max_position_value_inr,
        stream=stream, streaming_required=True, continuous_cutoffs=cutoffs,
        personal_symbols=frozenset(
            symbol.strip() for symbol in env.get("INDIA_PERSONAL_NSE_HOLDINGS", "").split(",")
            if symbol.strip()))
    adapter_ref["broker"] = broker
    return broker


def _configured_nifty50_universe(
    env: Mapping[str, str], registry: Any, research_markets: tuple[str, ...],
    store: Store, instruments: dict[str, Instrument], discovery: dict[str, Any],
) -> UniverseDefinition | None:
    """Load only operator-reviewed local NSE constituents and Kite master snapshots."""
    constituents_path = (env.get("INDIA_NIFTY50_CONSTITUENTS_FILE") or "").strip()
    master_path = (env.get("INDIA_KITE_INSTRUMENT_MASTER_FILE") or "").strip()
    expected_constituents = (env.get("INDIA_NIFTY50_CONSTITUENTS_SHA256") or "").strip().lower()
    expected_master = (env.get("INDIA_KITE_INSTRUMENT_MASTER_SHA256") or "").strip().lower()
    configured = (constituents_path, master_path, expected_constituents, expected_master)
    if not any(configured):
        return None
    if not all(configured):
        raise ConfigurationError([
            "Nifty 50 setup requires both local CSV paths and their independently reviewed SHA-256 values"])
    if "IN" not in research_markets:
        raise ConfigurationError(["Nifty 50 files are configured, but IN is not enabled in MARKETS"])
    from hashlib import sha256
    try:
        constituent_bytes = Path(constituents_path).read_bytes()
        master_bytes = Path(master_path).read_bytes()
    except OSError as exc:
        raise ConfigurationError([f"could not read configured Nifty/Kite CSV file: {exc}"]) from exc
    if len(constituent_bytes) > 2_000_000 or len(master_bytes) > 64 * 1024 * 1024:
        raise ConfigurationError(["configured Nifty/Kite CSV file exceeds the supported size limit"])
    actual_constituents = sha256(constituent_bytes).hexdigest()
    actual_master = sha256(master_bytes).hexdigest()
    if actual_constituents != expected_constituents or actual_master != expected_master:
        raise ConfigurationError(["configured Nifty/Kite CSV SHA-256 does not match the reviewed value"])
    try:
        kite_rows = KiteInstrumentMasterCache._parse(master_bytes)
        imported = import_nifty50_csv(constituent_bytes, kite_rows)
        definition, selected = build_nifty50_universe(imported, registry.get("IN"))
    except (ValueError, RuntimeError) as exc:
        raise ConfigurationError([f"Nifty 50 import rejected: {exc}"]) from exc
    with store.db.transaction():
        for instrument in selected:
            existing = store.instruments.get(instrument.instrument_id)
            if existing is not None:
                saved = instrument_from_row(existing)
                if (saved.exchange, saved.market, saved.currency, saved.tick_size, saved.lot_size) != (
                        instrument.exchange, instrument.market, instrument.currency,
                        instrument.tick_size, instrument.lot_size):
                    raise ConfigurationError([
                        f"registered instrument mapping conflicts with reviewed Nifty source: {instrument.instrument_id}"])
                instrument = replace(instrument, sector=saved.sector)
            else:
                store.instruments.save(instrument)
            instruments[instrument.instrument_id] = instrument
    discovery["india_nifty50"] = {
        "status": "LOADED_REVIEWED_LOCAL_FILES", "members": len(selected),
        "constituents_sha256": actual_constituents,
        "kite_master_sha256": actual_master,
        "source": "operator-provided local NSE and Kite CSV snapshots",
    }
    return definition


def _protective_monitor_settings(env: Mapping[str, str], interval: int) -> ProtectiveMonitorSettings:
    return ProtectiveMonitorSettings(
        interval_seconds=interval,
        latency_budget_seconds=float(env.get("PAPER_MONITOR_LATENCY_BUDGET_SECONDS") or 10),
        lock_timeout_seconds=float(env.get("PAPER_MONITOR_LOCK_TIMEOUT_SECONDS") or 1),
        quote_timeout_seconds=float(env.get("PAPER_MONITOR_QUOTE_TIMEOUT_SECONDS") or 2),
        max_items=int(env.get("PAPER_MONITOR_MAX_ITEMS") or 100))


def _exploratory_from_env(env: Mapping[str, str]) -> bool:
    """PAPER_EXPLORATORY_AUTO_ENTRIES=true lets unvalidated strategies enter PAPER positions."""
    value = (env.get("PAPER_EXPLORATORY_AUTO_ENTRIES") or "false").strip().lower()
    if value not in {"true", "false"}:
        raise ConfigurationError(["PAPER_EXPLORATORY_AUTO_ENTRIES must be true or false"])
    return value == "true"


def _evidence_max_age_from_env(env: Mapping[str, str]) -> timedelta | None:
    """Operator-chosen evidence expiry; unset means automatic selection stays blocked."""
    raw = (env.get("AUTOMATIC_EVIDENCE_MAX_AGE_DAYS") or "").strip()
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError:
        days = 0
    if not 1 <= days <= 365:
        raise ConfigurationError(["AUTOMATIC_EVIDENCE_MAX_AGE_DAYS must be an integer between 1 and 365"])
    return timedelta(days=days)


def _discovery_from_env(env: Mapping[str, str]) -> AdaptiveDiscoverySettings | None:
    try:
        return parse_discovery_settings(env)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError([f"invalid adaptive discovery setting: {exc}"]) from exc


def _us_continuity_instrument(
    store: Store,
    instruments: Mapping[str, Instrument],
    universe_provider: Any,
    universe_id: str,
) -> Instrument:
    """Select a real learning-universe symbol for flat-account feed continuity checks."""
    _, members = universe_provider.get_universe(universe_id)
    by_id = {member.instrument_id: member for member in members
             if member.market == "US" and member.instrument_id in instruments}
    if "ARCX:SPY" in by_id:
        return by_id["ARCX:SPY"]
    for row in store.watchlist.list():
        instrument = by_id.get(row["instrument_id"])
        if instrument is not None:
            return instrument
    if by_id:
        return by_id[sorted(by_id)[0]]
    raise RuntimeError("US learning universe has no instrument for feed continuity")


def _paper_loop_from_env(
    env: Mapping[str, str],
    *,
    personal_research_mode: bool,
    cycles: Any,
    positions: Any,
    gate: Any,
    markets: MarketRegistry,
    settings: AppSettings,
    clock: Callable[[], datetime],
    continuity_probe: Callable[[], Any] | None = None,
) -> PaperTradingLoop | None:
    """PAPER_AUTO_LOOP=true builds (but does not start) the opt-in paper loop; anything unsafe is a config error."""
    enabled = (env.get("PAPER_AUTO_LOOP") or "false").strip().lower()
    if enabled not in {"true", "false"}:
        raise ConfigurationError(["PAPER_AUTO_LOOP must be true or false"])
    if enabled == "false":
        return None
    errors: list[str] = []
    if settings.execution.mode is not TradingMode.PAPER:
        errors.append("PAPER_AUTO_LOOP requires PAPER mode")
    if personal_research_mode:
        errors.append("PAPER_AUTO_LOOP cannot run with PERSONAL_RESEARCH=true")
    if cycles is None:
        errors.append("PAPER_AUTO_LOOP requires autonomous paper cycles (configure an AI research provider)")
    market = (env.get("PAPER_EXECUTION_MARKET") or env.get("PAPER_AUTO_LOOP_MARKET")
              or (settings.markets[0] if settings.markets else "")).strip().upper()
    if market not in settings.markets:
        errors.append(f"PAPER_AUTO_LOOP_MARKET {market!r} must be one of MARKETS")
    if errors:
        raise ConfigurationError(errors)
    try:
        raw_top_n = (env.get("PAPER_AUTO_LOOP_TOP_N") or "").strip()
        # Review up to the AI shortlist size by default. The configured service
        # ceiling and market-data capacity checks still apply; small universes
        # (such as the current India set) naturally yield fewer candidates.
        top_n = int(raw_top_n) if raw_top_n else min(
            25, cycles.max_candidates or 25)
        if top_n is not None and (
                top_n < 1 or cycles.max_candidates is not None
                and top_n > cycles.max_candidates):
            raise ValueError(
                "PAPER_AUTO_LOOP_TOP_N must be positive and cannot exceed "
                "configured max_candidates")
        loop_settings = PaperLoopSettings(
            universe_id=(env.get("PAPER_AUTO_LOOP_UNIVERSE") or f"{market}_ALL").strip(),
            market=market,
            interval_minutes=int(env.get("PAPER_AUTO_LOOP_INTERVAL_MINUTES") or 15),
            top_n=top_n,
            eod_flatten_minutes=int(env.get("PAPER_EOD_FLATTEN_MINUTES") or 10),
            monitor_interval_seconds=int(env.get("PAPER_MONITOR_INTERVAL_SECONDS") or 30),
        )
        monitor_settings = _protective_monitor_settings(env, loop_settings.monitor_interval_seconds)
        monitor = ProtectiveMonitor(
            positions=positions, markets=markets, market=market,
            flatten_minutes=loop_settings.eod_flatten_minutes,
            settings=monitor_settings, clock=clock,
            continuity_probe=continuity_probe)
        return PaperTradingLoop(cycles=cycles, positions=positions, gate=gate,
                                markets=markets, settings=loop_settings, clock=clock,
                                protective_monitor=monitor)
    except (TypeError, ValueError, KeyError) as exc:
        raise ConfigurationError([f"invalid paper loop setting: {exc}"]) from exc


def create_app_from_env() -> FastAPI:
    """uvicorn stockmarket.api.bootstrap:create_app_from_env --factory"""
    settings = load_settings()
    return create_app(build_context(settings))
