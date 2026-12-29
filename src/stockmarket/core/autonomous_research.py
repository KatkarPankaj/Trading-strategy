"""Bounded, resumable PAPER-only opportunity discovery ending at strategy selection."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import sleep
from typing import Any, Callable, Mapping
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from .ai.candidate_assessment import (
    CandidateAssessmentError,
    CandidateAssessmentService,
    OpportunityState,
)
from .candidate_research import CandidateResearchService
from .markets import MarketRegistry, UnknownMarket
from .models import AssetClass
from .persistence.database import DatabaseError
from .scanner import MarketScanner, ScanMode

logger = logging.getLogger(__name__)

MAX_AUTONOMOUS_CONCURRENCY = 4


class AutonomousResearchError(ValueError):
    """The autonomous run cannot safely continue."""


class IdempotencyConflict(AutonomousResearchError):
    """An idempotency key was reused for a different request."""


@dataclass(frozen=True, slots=True)
class AutonomousResearchSettings:
    max_candidates: int | None = None
    max_concurrency: int = 4
    allowed_markets: tuple[str, ...] = ()
    allowed_asset_classes: tuple[AssetClass, ...] = ()
    strategy_allowlist: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.max_candidates is not None and (
                isinstance(self.max_candidates, bool)
                or not isinstance(self.max_candidates, int)
                or self.max_candidates < 1):
            raise ValueError("max_candidates must be a positive integer or null")
        if isinstance(self.max_concurrency, bool) or not isinstance(
                self.max_concurrency, int) or not 1 <= self.max_concurrency <= MAX_AUTONOMOUS_CONCURRENCY:
            raise ValueError("max_concurrency must be between 1 and 4")
        if not self.allowed_markets or any(
                not isinstance(item, str) or not item.strip()
                for item in self.allowed_markets) or len(
                    set(self.allowed_markets)) != len(self.allowed_markets):
            raise ValueError("allowed_markets must contain unique market codes")
        if not self.allowed_asset_classes or any(
                not isinstance(item, AssetClass) for item in self.allowed_asset_classes) \
                or len(set(self.allowed_asset_classes)) != len(self.allowed_asset_classes):
            raise ValueError("allowed_asset_classes must contain unique asset classes")
        if not self.strategy_allowlist or any(
                not isinstance(item, str) or not item.strip()
                for item in self.strategy_allowlist) or len(
                    set(self.strategy_allowlist)) != len(self.strategy_allowlist):
            raise ValueError("strategy_allowlist must contain registered strategy names")


def parse_autonomous_research_settings(
    raw: str | None,
    *,
    default_markets: tuple[str, ...],
    default_asset_classes: tuple[AssetClass, ...],
    default_strategies: tuple[str, ...],
) -> AutonomousResearchSettings:
    if raw is None or not raw.strip():
        return AutonomousResearchSettings(
            allowed_markets=default_markets,
            allowed_asset_classes=default_asset_classes,
            strategy_allowlist=default_strategies,
        )
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("AUTONOMOUS_RESEARCH_SETTINGS must be valid JSON") from exc
    allowed = {
        "max_candidates", "max_concurrency", "allowed_markets",
        "allowed_asset_classes", "strategy_allowlist",
    }
    if not isinstance(values, dict) or set(values).difference(allowed):
        raise ValueError("AUTONOMOUS_RESEARCH_SETTINGS contains unsupported fields")
    converted = dict(values)
    for key in ("allowed_markets", "allowed_asset_classes", "strategy_allowlist"):
        if key in converted and not isinstance(converted[key], list):
            raise ValueError(f"{key} must be a JSON array")
    if "allowed_asset_classes" in converted:
        try:
            converted["allowed_asset_classes"] = tuple(
                AssetClass(item) for item in converted["allowed_asset_classes"])
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "allowed_asset_classes must contain supported asset classes") from exc
    for key in ("allowed_markets", "allowed_asset_classes", "strategy_allowlist"):
        if key in converted:
            converted[key] = tuple(converted[key])
    converted.setdefault("allowed_markets", default_markets)
    converted.setdefault("allowed_asset_classes", default_asset_classes)
    converted.setdefault("strategy_allowlist", default_strategies)
    return AutonomousResearchSettings(**converted)


class AutonomousResearchService:
    """Compose scanner, persisted research, and AI ranking; never enter execution."""

    def __init__(
        self,
        scanner: MarketScanner,
        candidate_research: CandidateResearchService,
        candidate_assessment: CandidateAssessmentService,
        repository: Any,
        markets: MarketRegistry,
        settings: AutonomousResearchSettings,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        unknown = set(settings.strategy_allowlist).difference(
            candidate_assessment.strategies)
        if unknown:
            raise ValueError(
                f"strategy allowlist contains unregistered strategies: {sorted(unknown)}")
        if settings.max_concurrency > candidate_research.settings.max_concurrency:
            raise ValueError(
                "max_concurrency cannot exceed candidate-research concurrency")
        if settings.max_concurrency > scanner.max_concurrency:
            raise ValueError("max_concurrency cannot exceed scanner concurrency")
        if scanner.repository is None:
            raise ValueError("autonomous research requires a persistent scanner repository")
        self.scanner = scanner
        self.candidate_research = candidate_research
        self.candidate_assessment = candidate_assessment
        self.repository = repository
        self.markets = markets
        self.settings = settings
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.strategy_refresh: Callable[[], None] | None = None
        self.india_web_research: Callable[..., list[dict]] | None = None
        self.codex_shortlist: Callable[..., list[dict]] | None = None
        self.india_web_capital_context: Callable[[datetime], Mapping[str, Any]] | None = None
        self._session_lock = threading.Lock()
        self.retry_india_watch_checkpoints = False

    def _checkpoint_io(self, operation, *args, **kwargs):
        if self.retry_india_watch_checkpoints:
            for delay in (.1, .25):
                try:
                    return operation(*args, **kwargs)
                except DatabaseError as exc:
                    if str(exc) != "DATABASE_LOCK_TIMEOUT":
                        raise
                    sleep(delay)
        return operation(*args, **kwargs)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.repository.get_run(run_id)
        return None if row is None else self._response(row)

    def get_run_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        row = self._checkpoint_io(self.repository.get_by_key, key)
        return self._response(row) if row is not None else None

    def session_run(self, universe_id: str, market: str, *, validated_selection: bool) -> dict[str, Any]:
        """Run one market-local shortlist, with bounded retries for AI/provider failures."""
        with self._session_lock:
            now = self._now()
            definition, members = self.scanner.get_universe(universe_id)
            if definition.markets != (market,) or any(item.market != market for item in members):
                raise AutonomousResearchError("session shortlist requires an independent single-market universe")
            day = now.astimezone(ZoneInfo(self.markets.get(market).timezone)).date().isoformat()
            key = "session-" + hashlib.sha256(f"{universe_id}:{market}:{day}".encode()).hexdigest()
            expected_scope = "VALIDATED_AUTOMATIC" if validated_selection else "EXPERIMENTAL_RESEARCH"
            latest = None
            # The original attempt plus two bounded retries. Retries get unique
            # idempotency keys so a persisted AI outage cannot poison the session.
            for attempt in range(3):
                attempt_key = key if attempt == 0 else f"{key}-retry-{attempt}"
                existing = self.repository.get_by_key(attempt_key)
                if existing is None:
                    return self.run(
                        universe_id, idempotency_key=attempt_key,
                        validated_selection=validated_selection,
                        as_of=now, session_shortlist=True)
                latest = existing
                request = existing["payload"].get("request") or {}
                configuration_matches = (
                    request.get("selection_scope") == expected_scope
                    and request.get("scanner_fingerprint") == self.scanner.configuration_fingerprint
                    and request.get("research_fingerprint") == self.candidate_research.configuration_fingerprint
                    and request.get("assessment_fingerprint") == self.candidate_assessment.configuration_fingerprint
                )
                # Configuration changes start a fresh attempt immediately. AI
                # failures retry at most twice more, with spacing so bad provider
                # windows cannot repeatedly consume market-data quota.
                reason = (existing.get("payload") or {}).get("completion_reason")
                if not configuration_matches:
                    retryable = True
                elif reason in {"AI_UNAVAILABLE", "AI_INVALID"}:
                    created = datetime.fromisoformat(str(existing["created_at"]))
                    retryable = now - created >= timedelta(minutes=15)
                else:
                    retryable = False
                if not retryable or attempt == 2 or existing.get("status") in {"RUNNING", "RECOVERING"}:
                    return self._response(existing)
            return self._response(latest)

    def get_session_run(self, universe_id: str, market: str) -> dict[str, Any] | None:
        day = self._now().astimezone(ZoneInfo(self.markets.get(market).timezone)).date().isoformat()
        key = "session-" + hashlib.sha256(f"{universe_id}:{market}:{day}".encode()).hexdigest()
        for attempt in reversed(range(3)):
            attempt_key = key if attempt == 0 else f"{key}-retry-{attempt}"
            row = self.repository.get_by_key(attempt_key)
            if row is not None:
                return self._response(row)
        return None

    def run(
        self,
        universe_id: str,
        *,
        idempotency_key: str,
        mode: str = "PAPER",
        as_of: datetime | None = None,
        top_n: int | None = None,
        validated_selection: bool = False,
        deprioritized: tuple[str, ...] = (),
        session_shortlist: bool = False,
        shortlist_exclusions: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if mode != "PAPER":
            raise AutonomousResearchError("autonomous opportunity discovery is PAPER-only")
        if not isinstance(validated_selection, bool):
            raise ValueError("validated_selection must be a bool")
        if not isinstance(session_shortlist, bool):
            raise ValueError("session_shortlist must be a bool")
        if not isinstance(deprioritized, tuple) or len(deprioritized) > 500 or any(
                not isinstance(item, str) or not item.strip() for item in deprioritized):
            raise ValueError("deprioritized must be a tuple of at most 500 instrument ids")
        if self.strategy_refresh is not None:
            self.strategy_refresh()
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() \
                or len(idempotency_key) > 128 \
                or any(not (ch.isascii() and (ch.isalnum() or ch in "_-"))
                       for ch in idempotency_key):
            raise ValueError("idempotency_key must be a safe identifier of at most 128 characters")
        now = self._now()
        persisted = self.repository.get_by_key(idempotency_key)
        timestamp = (
            datetime.fromisoformat(str(persisted["as_of"]))
            if as_of is None and persisted is not None
            else now if as_of is None else as_of
        )
        self._aware(timestamp, "as_of")
        if timestamp > now:
            raise ValueError("as_of cannot be in the future")
        timestamp = timestamp.astimezone(timezone.utc)
        definition, universe_instruments = self.scanner.get_universe(universe_id)
        requested_markets = {item.upper() for item in self.settings.allowed_markets}
        universe_markets = {item.upper() for item in definition.markets}
        active_markets = requested_markets.intersection(universe_markets)
        if not active_markets:
            raise AutonomousResearchError(
                "universe does not contain a configured allowed market")
        definition_asset_classes = set(definition.asset_classes)
        active_asset_classes = tuple(
            item for item in self.settings.allowed_asset_classes
            if item in definition_asset_classes)
        if not active_asset_classes:
            raise AutonomousResearchError(
                "universe does not contain a configured allowed asset class")
        scoped_instrument_ids = sorted(
            (
                instrument.instrument_id,
                instrument.exchange,
                instrument.market,
                instrument.asset_class.value,
                instrument.currency,
                instrument.timezone,
                instrument.tick_size,
                instrument.lot_size,
                instrument.trading_status.value,
                instrument.active,
                instrument.tradable,
            )
            for instrument in universe_instruments
            if instrument.market.upper() in active_markets
            and instrument.asset_class in active_asset_classes)
        if not scoped_instrument_ids:
            raise AutonomousResearchError(
                "universe has no instruments in the configured market and asset-class scope")
        configured_limits = tuple(
            limit for limit in (
                self.settings.max_candidates,
                self.candidate_research.settings.max_candidates,
            ) if limit is not None)
        count = (
            min(len(scoped_instrument_ids), *configured_limits)
            if top_n is None and configured_limits
            else len(scoped_instrument_ids) if top_n is None else top_n
        )
        if isinstance(count, bool) or not isinstance(count, int) \
                or not 1 <= count <= len(scoped_instrument_ids):
            raise ValueError(
                f"top_n must be between 1 and the scoped universe size "
                f"({len(scoped_instrument_ids)})")
        if any(count > limit for limit in configured_limits):
            raise ValueError(
                "top_n exceeds a configured max_candidates ceiling")
        instrument_scope_fingerprint = hashlib.sha256(
            json.dumps(scoped_instrument_ids, separators=(",", ":")).encode()
        ).hexdigest()
        effective_allowlist = tuple(
            name for name in self.settings.strategy_allowlist
            if getattr(self.candidate_assessment.strategies[name], "available_from", timestamp) <= timestamp)
        strategy_catalog = [
            {
                "name": name,
                "implementation": type(
                    self.candidate_assessment.strategies[name]).__name__,
                "version": str(getattr(
                    self.candidate_assessment.strategies[name],
                    "version", "unspecified"))[:128],
            }
            for name in effective_allowlist
        ]
        scoped_by_market: dict[str, list[Any]] = {}
        scoped_ids = {item[0] for item in scoped_instrument_ids}
        for instrument in universe_instruments:
            if instrument.instrument_id not in scoped_ids:
                continue
            scoped_by_market.setdefault(instrument.market.upper(), []).append(instrument)
        for code in active_markets:
            try:
                market = self.markets.get(code)
            except UnknownMarket as exc:
                raise AutonomousResearchError(
                    f"market calendar is unavailable for {code}") from exc
            local_date = timestamp.astimezone(ZoneInfo(market.timezone)).date()
            scoped = scoped_by_market.get(code, [])
            if not scoped:
                raise AutonomousResearchError(f"no instruments are registered for {code}")
            exchange_covered = getattr(market, "is_exchange_covered", None)
            if not callable(exchange_covered):
                # Preserve compatibility with simple test/extension registries that
                # implement the older market-wide coverage contract only.
                exchange_covered = lambda day, _exchange: market.is_covered(day)
            uncovered = sorted({item.exchange for item in scoped
                                if not exchange_covered(local_date, item.exchange)})
            if uncovered:
                raise AutonomousResearchError(
                    f"market calendar does not cover {code} exchanges: {', '.join(uncovered)}")
            calendar_for = getattr(market, "calendar_for", None)
            if not callable(calendar_for):
                calendar_for = lambda _exchange: market.calendar
            closed = sorted({item.exchange for item in scoped
                             if not calendar_for(item.exchange).is_trading_day(local_date)})
            if len(closed) == len({item.exchange for item in scoped}):
                raise AutonomousResearchError(
                    f"as_of falls on a non-trading day for {code}: {', '.join(closed)}")

        request = {
            "universe_id": universe_id,
            "as_of": timestamp.isoformat(),
            "mode": mode,
            "top_n": count,
            "markets": sorted(active_markets),
            "asset_classes": sorted(item.value for item in active_asset_classes),
            "strategy_allowlist": list(effective_allowlist),
            "max_concurrency": self.settings.max_concurrency,
            "scanner_fingerprint": self.scanner.configuration_fingerprint,
            "research_fingerprint": self.candidate_research.configuration_fingerprint,
            "assessment_fingerprint": (
                self.candidate_assessment.configuration_fingerprint),
            "strategy_catalog": strategy_catalog,
            "selection_scope": "VALIDATED_AUTOMATIC" if validated_selection else "EXPERIMENTAL_RESEARCH",
            "instrument_scope_fingerprint": instrument_scope_fingerprint,
        }
        if session_shortlist:
            if len(active_markets) != 1:
                raise AutonomousResearchError("session shortlist must be scoped to one market")
            code = next(iter(active_markets))
            request["session_shortlist"] = {
                "market": code,
                "session": timestamp.astimezone(ZoneInfo(self.markets.get(code).timezone)).date().isoformat(),
                "limit": 25,
            }
            if universe_id == "IN_NIFTY50" and code == "IN" and not validated_selection \
                    and self.india_web_research is not None and "orb_vwap" in request["strategy_allowlist"]:
                request["session_shortlist"]["source"] = "openai_web_search"
            if self.codex_shortlist is not None and code in {"IN", "US"} and not validated_selection:
                request["session_shortlist"]["source"] = "codex_subscription"
            if shortlist_exclusions:
                if universe_id != "IN_NIFTY50" or validated_selection:
                    raise ValueError("shortlist exclusions require experimental Nifty 50 research")
                request["shortlist_exclusions"] = sorted(set(shortlist_exclusions))
        if deprioritized:
            # Ranking hint only: deprioritized instruments stay eligible and in the universe.
            request["deprioritized"] = sorted(set(deprioritized))
        request_hash = hashlib.sha256(
            json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if persisted is not None:
            if persisted["request_hash"] != request_hash:
                raise IdempotencyConflict(
                    "idempotency_key was already used for a different request")
            if persisted["status"] == "COMPLETE":
                return self._response(persisted)
            return self._resume(persisted, request)

        run_id = uuid5(NAMESPACE_URL, f"stockmarket:autonomous:{idempotency_key}").hex
        self.repository.create_run(
            run_id=run_id, idempotency_key=idempotency_key, request_hash=request_hash,
            as_of=timestamp, now=now, payload={"request": request})
        persisted = self.repository.get_run(run_id)
        if persisted is None:
            raise RuntimeError("autonomous research run was not persisted")
        return self._resume(persisted, request)

    def _resume(self, run: Mapping[str, Any], request: Mapping[str, Any]) -> dict[str, Any]:
        run_id = str(run["run_id"])
        scan_id = f"auto-{run_id[:28]}"
        research_id = f"auto-{run_id[:28]}"
        timestamp = datetime.fromisoformat(str(request["as_of"]))
        payload = dict(run["payload"])
        try:
            scan_repository = self.scanner.repository
            scan = scan_repository.get(scan_id) if scan_repository else None
            if scan is not None and scan["status"] == "FAILED":
                raise AutonomousResearchError(
                    "persisted research scan failed and cannot be resumed")
            if scan is None:
                self._save_checkpoint(run_id, "RUNNING", "SCANNING", payload)
                result = self.scanner.scan(
                    str(request["universe_id"]), ScanMode.RESEARCH,
                    top_n=int(request["top_n"]), as_of=timestamp, scan_id=scan_id,
                    allowed_markets=tuple(request["markets"]),
                    allowed_asset_classes=tuple(
                        AssetClass(item) for item in request["asset_classes"]),
                    max_concurrency=self.settings.max_concurrency,
                    **({"deprioritized": tuple(request["deprioritized"])}
                       if request.get("deprioritized") else {}),
                )
                if result.status.value == "FAILED":
                    raise AutonomousResearchError("research scanner failed")
                scan_status = result.status.value
            else:
                scan_status = str(scan["status"])
            payload["scan_id"] = scan_id
            payload["scan_status"] = scan_status
            self._save_checkpoint(run_id, "RUNNING", "SCAN_COMPLETE", payload)

            selected_candidates = []
            offset = 0
            while True:
                page = self.scanner.repository.candidates(
                    scan_id, selected_only=True, limit=1000, offset=offset)
                selected_candidates.extend(page)
                if len(page) < 1000:
                    break
                offset += len(page)
            if not selected_candidates:
                payload["candidates"] = []
                payload["completion_reason"] = "NO_ELIGIBLE_CANDIDATES"
                if request.get("session_shortlist"):
                    payload["shortlist"] = {
                        **request["session_shortlist"], "status": "RESEARCH_COMPLETE",
                        "reason": "NO_ELIGIBLE_CANDIDATES", "candidates": [],
                        "provider": self.candidate_assessment.analyst.provider_name,
                        "model": self.candidate_assessment.model_version,
                        "evaluated_at": self._now().isoformat(),
                        "execution": "NOT_SUBMITTED",
                    }
                return self._update(
                    run_id,
                    "PARTIAL" if scan_status == "PARTIAL" else "COMPLETE",
                    "STRATEGY_SELECTED",
                    payload,
                )

            research_run = self.candidate_research.research_runs.get_run(research_id)
            if research_run is None:
                self._save_checkpoint(run_id, "RUNNING", "RESEARCHING", payload)
                research, snapshots = self.candidate_research.run_scan(
                    scan_id, as_of=timestamp, limit=int(request["top_n"]),
                    run_id=research_id, max_concurrency=self.settings.max_concurrency,
                )
            else:
                saved_fingerprint = research_run["payload"].get(
                    "configuration_fingerprint")
                if saved_fingerprint != self.candidate_research.configuration_fingerprint:
                    raise AutonomousResearchError(
                        "candidate-research configuration changed since the run was persisted")
                research = research_run["payload"]
                snapshots = tuple()
            if isinstance(research, Mapping):
                snapshot_rows = self.candidate_research.research_runs.snapshots(research_id)
                snapshot_ids = [row["snapshot_id"] for row in snapshot_rows]
                research_failures = tuple(
                    research.get("failure_summary", ()))
            else:
                snapshot_ids = [item.snapshot_id for item in snapshots]
                research_failures = research.failure_summary
            payload["research_run_id"] = research_id
            payload["snapshot_ids"] = snapshot_ids
            payload["research_failure_summary"] = list(research_failures)
            self._save_checkpoint(run_id, "RUNNING", "ASSESSING", payload)

            ranking_by_id: dict[str, Mapping[str, Any]] = {}
            unranked_snapshots = []
            if request.get("session_shortlist"):
                scope = request["session_shortlist"]
                if "shortlist" not in payload:
                    # Checkpoint before dispatch: uncertain model calls are not automatically repeated.
                    payload["shortlist"] = {
                        **scope, "status": "AI_INVALID", "candidates": [],
                        "reason": "shortlist dispatch interrupted; explicit controlled refresh required"}
                    self._save_checkpoint(run_id, "RUNNING", "ASSESSING", payload)
                    excluded_ids = set(request.get("shortlist_exclusions", ()))
                    eligible_ids = snapshot_ids
                    if excluded_ids:
                        eligible_ids = [row["snapshot_id"]
                                        for row in self.candidate_research.research_runs.snapshots(research_id)
                                        if row["instrument_id"] not in excluded_ids]
                    if scope.get("source") == "codex_subscription":
                        payload["shortlist"] = self._codex_shortlist(
                            scope, eligible_ids, request["strategy_allowlist"])
                        if receipt := payload["shortlist"].get("learning_receipt"):
                            receipt["research_batch_id"] = run_id
                        if receipt := payload["shortlist"].get("historical_learning_receipt"):
                            receipt["research_batch_id"] = run_id
                    elif scope.get("source") == "openai_web_search":
                        payload["shortlist"] = self._india_web_shortlist(scope, eligible_ids)
                    else:
                        payload["shortlist"] = self.candidate_assessment.shortlist(
                            eligible_ids, market=scope["market"], session=scope["session"])
                    self._save_checkpoint(run_id, "RUNNING", "ASSESSING", payload)
                shortlist = payload["shortlist"]
                if shortlist["status"] != "RESEARCH_COMPLETE":
                    payload["completion_reason"] = shortlist["status"]
                    return self._update(run_id, "PARTIAL", "STRATEGY_SELECTED", payload)
                ranking_by_id = {item["instrument_id"]: item for item in shortlist["candidates"]}
                snapshot_rows = [
                    self.candidate_research.research_runs.get_snapshot(snapshot_id)
                    for snapshot_id in snapshot_ids]
                if any(row is None for row in snapshot_rows):
                    raise RuntimeError("session shortlist references a missing persisted snapshot")
                unranked_snapshots = [
                    row for row in snapshot_rows if row["instrument_id"] not in ranking_by_id]
                ranked_snapshots = sorted(
                    (row for row in snapshot_rows if row["instrument_id"] in ranking_by_id),
                    key=lambda row: ranking_by_id[row["instrument_id"]]["rank"])
                snapshot_ids = [row["snapshot_id"] for row in ranked_snapshots]
            candidate_outputs = []
            for snapshot_id in snapshot_ids:
                snapshot_row = self.candidate_research.research_runs.get_snapshot(snapshot_id)
                if snapshot_row is None:
                    raise RuntimeError(f"persisted snapshot {snapshot_id!r} is missing")
                instrument_id = str(snapshot_row["instrument_id"])
                existing = next(
                    (item for item in self.repository.candidates(run_id)
                     if item["instrument_id"] == instrument_id
                     and item["stage"] in ("STRATEGY_SELECTED", "REJECTED")),
                    None,
                )
                automatic = request.get("selection_scope") == "VALIDATED_AUTOMATIC"
                if existing is not None and (
                    not automatic or existing["payload"].get("opportunity", {}).get(
                        "assessment", {}).get("status") == "NO_VALIDATED_STRATEGY"
                ):
                    candidate_outputs.append(existing["payload"])
                    continue
                try:
                    stored_opportunity = (
                        self.candidate_assessment.repository.opportunity_for_snapshot(
                            snapshot_id))
                    web_scope = request.get("session_shortlist") or {}
                    if web_scope.get("source") in {"openai_web_search", "codex_subscription"}:
                        ranked = ranking_by_id[instrument_id]
                        if ranked.get("expires_at") and self._now() >= datetime.fromisoformat(ranked["expires_at"]):
                            raise CandidateAssessmentError("Codex shortlist recommendation expired")
                        result = self.candidate_assessment.web_ranked_opportunity(
                            snapshot_id, ranked, strategy=ranked.get("strategy", "orb_vwap"),
                            model=payload["shortlist"]["model"],
                            prompt_version=payload["shortlist"]["prompt_version"],
                        )
                        opportunity = json.loads(json.dumps(result, default=self._json_default))
                    elif stored_opportunity is not None and (
                        not automatic or stored_opportunity.get(
                            "assessment", {}).get("status") == "NO_VALIDATED_STRATEGY"
                    ) and self._assessment_matches_request(stored_opportunity, request):
                        opportunity = stored_opportunity
                    else:
                        assessor = (
                            self.candidate_assessment.assess_automatic
                            if automatic
                            else self.candidate_assessment.assess)
                        result = assessor(
                            snapshot_id,
                            strategy_allowlist=tuple(request["strategy_allowlist"]),
                        )
                        opportunity = json.loads(json.dumps(
                            result, default=self._json_default))
                    selected = (
                        opportunity.get("state") == OpportunityState.STRATEGY_SELECTED.value
                        and opportunity.get("assessment", {}).get("recommended_strategy")
                        in request["strategy_allowlist"]
                    )
                    stage = "STRATEGY_SELECTED" if selected else "REJECTED"
                    output = {
                        "instrument_id": instrument_id,
                        "snapshot_id": snapshot_id,
                        "stage": stage,
                        "opportunity": opportunity,
                        "execution": "NOT_SUBMITTED",
                        "risk_status": "NOT_EVALUATED",
                    }
                    if ranking_by_id:
                        output["ai_shortlist"] = dict(ranking_by_id[instrument_id])
                    self._checkpoint_io(self.repository.save_candidate,
                        run_id, instrument_id, stage=stage, now=self._now(),
                        snapshot_id=snapshot_id,
                        opportunity_id=opportunity.get("opportunity_id"),
                        payload=output,
                    )
                except Exception as exc:
                    logger.exception(
                        "autonomous candidate assessment failed",
                        extra={"run_id": run_id, "snapshot_id": snapshot_id})
                    output = {
                        "instrument_id": instrument_id,
                        "snapshot_id": snapshot_id,
                        "stage": "FAILED",
                        "error": f"{type(exc).__name__}: {exc}",
                        "execution": "NOT_SUBMITTED",
                        "risk_status": "NOT_EVALUATED",
                    }
                    if ranking_by_id:
                        output["ai_shortlist"] = dict(ranking_by_id[instrument_id])
                    self._checkpoint_io(self.repository.save_candidate,
                        run_id, instrument_id, stage="FAILED", now=self._now(),
                        snapshot_id=snapshot_id, error=output["error"], payload=output,
                    )
                candidate_outputs.append(output)

            for snapshot_row in unranked_snapshots:
                reason = next((
                    item["reason"] for item in payload["shortlist"].get("excluded", [])
                    if item["snapshot_id"] == snapshot_row["snapshot_id"]), "NOT_AI_SHORTLISTED")
                output = {
                    "instrument_id": snapshot_row["instrument_id"],
                    "snapshot_id": snapshot_row["snapshot_id"], "stage": "REJECTED",
                    "error": reason, "execution": "NOT_SUBMITTED", "risk_status": "NOT_EVALUATED"}
                self._checkpoint_io(self.repository.save_candidate,
                    run_id, snapshot_row["instrument_id"], stage="REJECTED", now=self._now(),
                    snapshot_id=snapshot_row["snapshot_id"], error=reason, payload=output)
                candidate_outputs.append(output)
            snapshot_instruments = {
                str(row["instrument_id"])
                for row in self.candidate_research.research_runs.snapshots(research_id)
            }
            for candidate in selected_candidates:
                instrument_id = str(candidate["instrument_id"])
                if instrument_id in snapshot_instruments:
                    continue
                reason = next(
                    (item.partition(":")[2] for item in research_failures
                     if item.startswith(f"{instrument_id}:")),
                    "RESEARCH_SNAPSHOT_NOT_CREATED",
                )
                output = {
                    "instrument_id": instrument_id,
                    "snapshot_id": None,
                    "stage": "FAILED",
                    "error": reason,
                    "execution": "NOT_SUBMITTED",
                    "risk_status": "NOT_EVALUATED",
                }
                self._checkpoint_io(self.repository.save_candidate,
                    run_id, instrument_id, stage="FAILED", now=self._now(),
                    error=reason, payload=output,
                )
                candidate_outputs.append(output)

            payload["candidates"] = candidate_outputs
            status = "PARTIAL" if any(
                item.get("stage") == "FAILED" for item in candidate_outputs) else "COMPLETE"
            return self._update(run_id, status, "STRATEGY_SELECTED", payload)
        except Exception as exc:
            logger.exception(
                "autonomous opportunity run failed",
                extra={"run_id": run_id, "stage": run.get("stage")})
            payload["failure"] = f"{type(exc).__name__}: {exc}"
            self._save_checkpoint(run_id, "INTERRUPTED", "INTERRUPTED", payload)
            raise

    def _codex_shortlist(self, scope: dict, snapshot_ids: list[str], strategies: list[str]) -> dict:
        record = {**scope, "model": "codex", "prompt_version": "public-shortlist-v2",
                  "provider": "codex_subscription", "status": "RESEARCH_COMPLETE",
                  "candidates": [], "execution": "NOT_SUBMITTED"}
        market = scope["market"]
        now = self._now().astimezone(ZoneInfo(self.markets.get(market).timezone))
        if now.date().isoformat() != scope["session"]:
            return {**record, "status": "AI_INVALID", "reason": "Research session expired"}
        symbols = {}
        for snapshot_id in snapshot_ids:
            try:
                context = self.candidate_assessment.snapshot_context(snapshot_id)
            except CandidateAssessmentError:
                continue
            instrument = self.candidate_assessment.instruments[context.instrument_id]
            if (instrument.market == market and instrument.active and instrument.tradable
                    and not self.candidate_assessment._has_missing_critical_evidence(context)):
                symbols[instrument.symbol] = instrument.instrument_id
        if not symbols:
            return {**record, "reason": "NO_ELIGIBLE_CANDIDATES", "candidate_count": 0,
                    "historical_learning_receipt": {"status": "NOT_SENT", "public_knowledge_version": None,
                                                    "public_finding_ids": [], "patterns": []}}
        record["researched_instrument_ids"] = list(symbols.values())
        started = self._now()
        diagnostics = {}
        try:
            ranked = self.codex_shortlist(
                set(symbols), now, market=market, strategies=strategies, diagnostics=diagnostics)
        except RuntimeError as exc:
            record.update(status="AI_UNAVAILABLE", reason=str(exc))
            ranked = []
        except ValueError:
            record.update(status="AI_INVALID", reason="INVALID_OR_EXPIRED_CODEX_RESPONSE")
            ranked = []
        completed = self._now()
        if validate_relative := getattr(self, "validate_relative_plan", None):
            for row in ranked:
                plan, reason = validate_relative(row, symbols[row["symbol"]])
                if plan is not None:
                    row["plan"] = plan.model_dump(mode="json")
                else:
                    row["relative_validation"] = reason
        record["evaluated_at"] = completed.isoformat()
        record["duration_seconds"] = (completed - started).total_seconds()
        record["candidate_count"] = len(ranked)
        record.update(diagnostics)
        if not ranked and not record.get("reason"):
            record["reason"] = "NO_VALIDATED_CANDIDATES"
        record["candidates"] = [
            {**row, "instrument_id": symbols[row["symbol"]], "rank": row["ranking"],
             "provider": "codex_subscription",
             "directional_bias": "BEARISH" if row["direction"] == "SHORT" else "BULLISH",
             "rationale": row["reasoning"]}
            for row in ranked
        ]
        return record

    def _india_web_shortlist(self, scope: dict, snapshot_ids: list[str]) -> dict:
        from .ai.india_web_research import WEB_RESEARCH_MODEL

        record = {**scope, "model": WEB_RESEARCH_MODEL, "prompt_version": (
                    "india-web-research-v2" if self.india_web_capital_context else "india-web-research-v1"),
                  "status": "RESEARCH_COMPLETE", "candidates": [], "excluded": [],
                  "execution": "NOT_SUBMITTED"}
        symbols: dict[str, str] = {}
        for snapshot_id in snapshot_ids:
            row = self.candidate_research.research_runs.get_snapshot(snapshot_id)
            if row is None:
                raise RuntimeError("India web research snapshot is missing")
            instrument = self.candidate_assessment.instruments[row["instrument_id"]]
            if instrument.market == "IN" and instrument.exchange == "XNSE" \
                    and instrument.active and instrument.tradable:
                symbols[instrument.symbol] = instrument.instrument_id
                if len(symbols) == scope["limit"]:
                    break
        record["researched_instrument_ids"] = list(symbols.values())
        if self.india_web_research is None:
            return {**record, "status": "AI_UNAVAILABLE", "reason": "Web research is unavailable"}
        try:
            now = self._now().astimezone(ZoneInfo(self.markets.get("IN").timezone))
            if now.date().isoformat() != scope["session"]:
                return {**record, "status": "AI_INVALID", "reason": "Web research session expired"}
            if self.india_web_capital_context is None:
                ranked = self.india_web_research(set(symbols), now)
            else:
                context = dict(self.india_web_capital_context(now))
                record["capital_context"] = context
                ranked = self.india_web_research(set(symbols), now, capital_context=context)
        except RuntimeError as exc:
            return {**record, "status": "AI_UNAVAILABLE", "reason": str(exc)}
        except ValueError as exc:
            return {**record, "status": "AI_INVALID", "reason": str(exc)}
        record["evaluated_at"] = self._now().isoformat()
        record["candidates"] = [
            {"instrument_id": symbols[row["symbol"]], "rank": row["ranking"],
             "direction": row.get("direction", "LONG"),
             "directional_bias": "BEARISH" if row.get("direction") == "SHORT" else "BULLISH",
             "market_conditions": row.get("market_conditions", "uncertain"),
             "rationale": row["reasoning"],
             "confidence": row["confidence"], "sources": row["sources"]}
            for row in ranked
        ]
        return record

    def _assessment_matches_request(
        self, opportunity: Mapping[str, Any], request: Mapping[str, Any],
    ) -> bool:
        assessment = opportunity.get("assessment", {})
        context = assessment.get("input_context", {})
        return (
            context.get("as_of") == request["as_of"]
            and context.get("registered_strategies") == request["strategy_catalog"]
            and context.get("ai_model_version")
            == self.candidate_assessment.model_version
            and context.get("ai_provider")
            == self.candidate_assessment.analyst.provider_name
        )

    @staticmethod
    def _json_default(value: Any) -> Any:
        if hasattr(value, "value"):
            return value.value
        if isinstance(value, datetime):
            return value.isoformat()
        if hasattr(value, "__dataclass_fields__"):
            return {
                name: getattr(value, name)
                for name in value.__dataclass_fields__
            }
        raise TypeError(f"cannot serialize {type(value).__name__}")

    def _save_checkpoint(
        self, run_id: str, status: str, stage: str, payload: Mapping[str, Any],
    ) -> None:
        self._checkpoint_io(self.repository.update_run,
            run_id, status=status, stage=stage, now=self._now(), payload=payload)

    def _update(
        self, run_id: str, status: str, stage: str, payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        self._save_checkpoint(run_id, status, stage, payload)
        persisted = self._checkpoint_io(self.repository.get_run, run_id)
        if persisted is None:
            raise RuntimeError("autonomous research run disappeared after checkpoint")
        return self._response(persisted)

    def _response(self, run: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "run_id": run["run_id"],
            "idempotency_key": run["idempotency_key"],
            "mode": "PAPER",
            "research_only": True,
            "selection_scope": run["payload"].get("request", {}).get(
                "selection_scope", "LEGACY_UNVERIFIED"),
            "status": run["status"],
            "stage": run["stage"],
            "as_of": run["as_of"],
            "created_at": run["created_at"],
            "updated_at": run["updated_at"],
            "payload": run["payload"],
            "candidates": [
                item["payload"]
                for item in self._checkpoint_io(self.repository.candidates, str(run["run_id"]))
            ],
            "execution": "NOT_SUBMITTED",
            "risk_status": "NOT_EVALUATED",
        }

    def _now(self) -> datetime:
        value = self.clock()
        self._aware(value, "clock")
        return value

    @staticmethod
    def _aware(value: datetime, name: str) -> None:
        if not isinstance(value, datetime) or value.tzinfo is None \
                or value.utcoffset() is None:
            raise ValueError(f"{name} must be timezone-aware")
