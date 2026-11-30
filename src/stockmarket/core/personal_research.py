"""Personal recommendations: deterministic setups first, optional AI, never orders."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Callable, Mapping
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from .ai.candidate_assessment import CandidateAssessmentService, CandidateAssessmentError
from .candidate_research import CandidateResearchService
from .data.provider import DataProviderError, DataQualityError, expected_provider_name, interval_delta
from .data.quality import completed_intraday_bars, validate_bars, validate_quote
from .data.resilient import ResilientProvider
from .execution import PaperAction, estimate_paper_charges
from .india_live import IndiaPilotLimits
from .market_session import MarketSession
from .market_profiles import MarketProfileService
from .markets import MarketRegistry, SessionPhase
from .models import Instrument, Signal, SignalSide
from .persistence import Store, to_json
from .regime import MarketRegimeEvaluator, RegimeConfig, RegimeUnavailable
from .scanner import MarketScanner, ScanMode
from .strategies.base import Strategy, StrategyMetadata

logger = logging.getLogger(__name__)


def plain(value: Any) -> Any:
    return json.loads(to_json(value))


def data_status(issues: tuple[str, ...]) -> str:
    if any("STALE" in item for item in issues):
        return "STALE"
    if "NO_DATA" in issues:
        return "MISSING"
    return "INVALID"


class PersonalResearchService:
    """Composition over existing scanner, strategies, research and assessment services."""

    def __init__(
        self, store: Store, scanner: MarketScanner, data: ResilientProvider,
        instruments: Mapping[str, Instrument], markets: MarketRegistry,
        strategies: Mapping[str, Strategy], sessions: Mapping[str, MarketSession],
        research: CandidateResearchService, assessment: CandidateAssessmentService | None,
        *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        default_market: str | None = None,
    ) -> None:
        self.store, self.scanner, self.data = store, scanner, data
        self.instruments, self.markets = dict(instruments), markets
        self.strategies, self.sessions = dict(strategies), dict(sessions)
        self.research, self.assessment, self.clock = research, assessment, clock
        self._lock = RLock()
        preferred_market = default_market or (
            next(iter(self.instruments.values())).market if self.instruments else markets.codes()[0])
        self.market_profiles = MarketProfileService(
            markets, scanner, strategies, sessions, data_provider=data.name,
            default_market=preferred_market,
            clock=lambda: self.clock(),
        )

    def diagnostics(self, instrument_id: str, as_of: datetime | None = None) -> dict[str, Any]:
        instrument = self.instruments.get(instrument_id)
        if instrument is None:
            raise KeyError(f"unknown instrument {instrument_id!r}")
        timestamp = self._timestamp(as_of if as_of is not None else self.clock())
        market = self.markets.get(instrument.market)
        covered = market.is_exchange_covered(
            timestamp.astimezone(ZoneInfo(instrument.timezone)).date(), instrument.exchange)
        result: dict[str, Any] = {
            "instrument_id": instrument_id, "market": instrument.market,
            "currency": instrument.currency, "asset_class": instrument.asset_class.value,
            "as_of": timestamp.isoformat(), "provider": self.data.name,
            "research_only": True, "execution": "NOT_SUBMITTED",
            "active": instrument.active, "tradable": instrument.tradable,
            "calendar_covered": covered,
            "session": market.phase(timestamp, instrument.exchange).value
            if covered else "UNSUPPORTED_CALENDAR",
        }
        try:
            bars = self.data.get_ohlcv(
                instrument, "5m", timestamp - timedelta(days=5), timestamp)
            report = validate_bars(
                bars, "5m", timezone=instrument.timezone,
                now=timestamp, max_age=timedelta(minutes=15))
            result["ohlcv"] = {
                "status": "AVAILABLE" if report.ok else data_status(report.issues),
                "issues": report.issues, "bar_count": len(bars),
                "latest_bar": bars.index[-1].isoformat() if not bars.empty else None,
            }
        except DataQualityError as exc:
            result["ohlcv"] = {"status": data_status(exc.issues), "issues": exc.issues}
        except DataProviderError as exc:
            result["ohlcv"] = {
                "status": "MISSING", "reason": f"PROVIDER_UNAVAILABLE:{type(exc).__name__}"}
            logger.warning("personal research OHLCV unavailable", extra={"instrument_id": instrument_id})
        if timestamp < self.clock() - timedelta(minutes=5):
            result["quote"] = {"status": "UNSUPPORTED", "reason": "point-in-time quote is not supported"}
        else:
            try:
                quote = self.data.get_quote(instrument)
                report = validate_quote(quote, timestamp, timedelta(minutes=5))
                identity_ok = quote.instrument_id == instrument_id \
                    and quote.provider == expected_provider_name(self.data, instrument)
                issues = report.issues + (() if identity_ok else ("QUOTE_IDENTITY_MISMATCH",))
                result["quote"] = {
                    "status": "AVAILABLE" if not issues else data_status(issues),
                    "issues": issues, "timestamp": quote.timestamp.isoformat(),
                    "price": quote.price if not issues else None,
                }
            except DataQualityError as exc:
                result["quote"] = {"status": data_status(exc.issues), "issues": exc.issues}
            except DataProviderError as exc:
                result["quote"] = {
                    "status": "MISSING", "reason": f"PROVIDER_UNAVAILABLE:{type(exc).__name__}"}
                logger.warning("personal research quote unavailable", extra={"instrument_id": instrument_id})
        result["data_quality"] = (
            "PASS" if result["ohlcv"]["status"] == "AVAILABLE"
            and result["quote"]["status"] in {"AVAILABLE", "UNSUPPORTED"} else "FAIL")
        return result

    def run(
        self, universe_id: str | None, idempotency_key: str, *, as_of: datetime | None = None,
        strategy_name: str = "orb_vwap", top_n: int = 25,
        selected_market: str | None = None,
    ) -> dict[str, Any]:
        if strategy_name not in self.strategies:
            raise ValueError("choose a registered deterministic strategy")
        if not idempotency_key or len(idempotency_key) > 128 or any(
            not (ch.isascii() and (ch.isalnum() or ch in "_-")) for ch in idempotency_key
        ):
            raise ValueError("idempotency_key must be a safe identifier of at most 128 characters")
        if isinstance(top_n, bool) or not isinstance(top_n, int) or not 1 <= top_n <= 25:
            raise ValueError("top_n must be between 1 and 25")
        with self._lock:
            prior = self.store.personal_research.get_by_key(idempotency_key)
            timestamp = self._timestamp(
                as_of if as_of is not None else
                datetime.fromisoformat(prior["as_of"]) if prior else None)
            context = None
            if selected_market is not None:
                if not isinstance(selected_market, str):
                    raise ValueError("selected_market must be a market code or AUTO")
                saved_context = prior.get("market_context") if prior else None
                context = (
                    saved_context if saved_context and
                    saved_context["selected_market"] == selected_market.upper() else
                    self.market_profiles.status(selected_market, as_of=timestamp))
                universe_id = universe_id or context["default_universe_id"]
                if strategy_name not in context["supported_strategies"]:
                    raise ValueError("strategy does not support the selected market")
            if universe_id is None:
                raise ValueError("a universe or a market with a configured universe is required")
            request = {
                "universe_id": universe_id, "as_of": timestamp,
                "strategy": strategy_name, "top_n": top_n,
            }
            if context is not None:
                request["selected_market"] = context["selected_market"]
                request["resolved_market"] = context["resolved_market"]
            request_hash = hashlib.sha256(to_json(request).encode()).hexdigest()
            if prior:
                if prior["request_hash"] != request_hash:
                    raise ValueError("idempotency key belongs to a different request")
                if prior["status"] == "RUNNING":
                    raise ValueError("interrupted research run requires a new key; no execution occurred")
                return prior
            definition, _ = self.scanner.get_universe(universe_id)
            if context is not None and tuple(
                market.upper() for market in definition.markets
            ) != (context["resolved_market"],):
                raise ValueError("universe does not belong to the selected/resolved market; refresh market status")
            run_id = uuid5(NAMESPACE_URL, f"personal-research:{idempotency_key}").hex
            result: dict[str, Any] = {
                "run_id": run_id, "idempotency_key": idempotency_key,
                "request_hash": request_hash, "as_of": timestamp.isoformat(),
                "market": context["resolved_market"] if context is not None else None,
                "created_at": self.clock().isoformat(), "status": "RUNNING",
                "mode": "PERSONAL_RESEARCH", "execution": "NOT_SUBMITTED",
                "risk_status": "NOT_FINAL_EXECUTION_AUTHORITY",
                "label": "RECOMMENDATION ONLY", "universe_id": universe_id,
                "ai_status": "CONFIGURED" if self.assessment else "CONFIGURATION_MISSING",
                "ranking_method": "existing AI ranking for aligned actionable setups; rejected or AI-unavailable setups score zero",
                "recommendations": [],
            }
            if context is not None:
                result["market_context"] = {key: value for key, value in context.items() if key != "profiles"}
            self.store.personal_research.create(result)
            completed = False
            try:
                self._evaluate(result, timestamp, strategy_name, top_n)
                completed = True
            finally:
                if not completed:
                    result.update(status="FAILED", failure="RESEARCH_FAILED: inspect server log")
                    logger.error("personal research run failed", exc_info=True, extra={"run_id": run_id})
                self.store.personal_research.finish(result)
            return plain(result)

    def _evaluate(
        self, result: dict[str, Any], timestamp: datetime, strategy_name: str, top_n: int,
    ) -> None:
        _, universe = self.scanner.get_universe(result["universe_id"])
        seen: list[str] = []
        batch_outputs: list[dict[str, Any]] = []
        # Scan the registered universe once, then page the persisted ranked
        # candidates. Fallback batches must not refetch the same market bars.
        scan = self.scanner.scan(
            result["universe_id"], ScanMode.RESEARCH, as_of=timestamp,
            top_n=max(1, len(universe)), scan_id=f"{result['run_id']}-scan")
        eligible_count = scan.accepted_count
        if eligible_count == 0:
            batch: dict[str, Any] = {}
            self._evaluate_batch(batch, timestamp, strategy_name, top_n, scan, (),
                                 candidate_offset=0)
            batch_outputs.append(batch)
        # Bounded fallback: try one unseen AI-ranked batch when the first has no
        # aligned deterministic setup.
        for batch_index in range(len(batch_outputs), 2):
            candidate_offset = batch_index * top_n
            batch_limit = min(top_n, eligible_count - candidate_offset)
            if batch_limit <= 0:
                break
            candidate_batch = scan.candidates[candidate_offset:candidate_offset + batch_limit]
            batch: dict[str, Any] = {}
            self._evaluate_batch(
                batch, timestamp, strategy_name, batch_limit, scan, candidate_batch,
                candidate_offset=candidate_offset)
            batch_outputs.append(batch)
            new_ids = [item.instrument_id for item in candidate_batch if item.instrument_id not in seen]
            seen.extend(new_ids)
            if batch.get("actionable_count", 0) > 0 or not new_ids \
                    or scan.status.value != "COMPLETE" or self.assessment is None \
                    or (batch.get("ai_shortlist") or {}).get("status") != "RESEARCH_COMPLETE" \
                    or (batch.get("strategy_evaluated_count", 0) == 0
                        and (batch.get("ai_shortlist") or {}).get("candidates")) \
                    or len(seen) >= eligible_count:
                break

        all_rows = [row for batch in batch_outputs for row in batch.get("recommendations", [])]
        all_rows.sort(key=lambda row: (-row.get("score", 0), row["instrument_id"]))
        for rank, row in enumerate(all_rows, 1):
            row["rank"] = rank
            if row.get("market") == "IN":
                row["manual_execution_preview"] = self._india_manual_preview(row, timestamp)
        result["batches"] = [{
            "batch": index + 1,
            "scan_id": (batch.get("scan") or {}).get("scan_id"),
            "status": batch.get("status"),
            "candidate_count": batch.get("candidate_count", 0),
            "strategy_evaluated_count": batch.get("strategy_evaluated_count", 0),
            "actionable_count": batch.get("actionable_count", 0),
            "ai_shortlist": batch.get("ai_shortlist"),
        } for index, batch in enumerate(batch_outputs)]
        result["scan"] = batch_outputs[-1].get("scan") if batch_outputs else None
        diagnostics = [row for batch in batch_outputs for row in batch.get("diagnostics", [])]
        result["diagnostics"] = list({
            (row.get("scan_id"), row.get("instrument_id")): row for row in diagnostics
        }.values())
        result["recommendations"] = all_rows
        result["candidate_count"] = len(seen)
        result["actionable_count"] = sum(
            row["direction"] in {"BUY", "SHORT"} for row in all_rows)
        result["batches_run"] = len(batch_outputs)
        result["registered_universe_count"] = len(universe)
        result["remaining_candidate_count"] = max(0, eligible_count - len(seen))
        last = batch_outputs[-1] if batch_outputs else {}
        if last.get("status") == "FAILED":
            result["status"] = "FAILED"
            result["failure"] = last.get("failure", "SCANNER_FAILED")
        elif not seen:
            result["status"] = "NO_ELIGIBLE_CANDIDATES"
            result["completion_reason"] = "NO_ELIGIBLE_CANDIDATES"
        elif result["actionable_count"] == 0 and last.get("status") == "PARTIAL":
            result["status"] = "PARTIAL"
            result["completion_reason"] = "INCOMPLETE_RESEARCH_BATCH"
        elif result["actionable_count"] == 0:
            result["status"] = "NO_ACTIONABLE_SETUP"
            result["completion_reason"] = (
                "BATCH_LIMIT_REACHED" if result["remaining_candidate_count"] else
                "UNIVERSE_EXHAUSTED_WITHOUT_ACTIONABLE_SETUP")
        else:
            result["status"] = last.get("status", "COMPLETE")
        for key in ("research_run", "ai_shortlist"):
            if last.get(key) is not None:
                result[key] = last[key]

    @staticmethod
    def _india_manual_preview(row: Mapping[str, Any], as_of: datetime) -> dict[str, Any]:
        """Attach a non-order Indian recommendation ticket using current pilot limits.

        Costs use the application's paper accounting schedule and are indicative only;
        this preview is not an order and must not be treated as Zerodha's tariff.
        """
        signal = row.get("strategy_signal") or {}
        side = str(signal.get("side") or "HOLD").upper()
        entry = signal.get("entry_price")
        stop = signal.get("stop_loss")
        target = signal.get("take_profit")
        limits = IndiaPilotLimits.from_env(os.environ)
        timestamp = signal.get("timestamp") or row.get("latest_bar") or as_of.isoformat()
        try:
            signal_as_of = datetime.fromisoformat(str(timestamp))
            if signal_as_of.tzinfo is None or signal_as_of.utcoffset() is None:
                signal_as_of = as_of
        except ValueError:
            signal_as_of = as_of
        try:
            entry_value = float(entry)
            stop_value = float(stop)
            target_value = float(target)
            valid_prices = all(math.isfinite(value) and value > 0
                               for value in (entry_value, stop_value, target_value))
        except (TypeError, ValueError):
            valid_prices = False
            entry_value = stop_value = target_value = 0.0
        quantity = 0
        charges = None
        reward_risk = None
        if valid_prices and side == "BUY" and row.get("direction") == "BUY":
            budget = min(limits.max_position_value_inr, limits.max_simultaneous_exposure_inr,
                         limits.capital_allocation_inr - limits.minimum_capital_reserve_inr)
            quantity = max(0, int(budget // entry_value))
            if quantity:
                entry_cost = estimate_paper_charges(PaperAction.BUY, quantity * entry_value)
                exit_cost = estimate_paper_charges(PaperAction.SELL, quantity * target_value)
                charges = round(entry_cost + exit_cost, 2)
                risk = (entry_value - stop_value) * quantity + charges
                reward = (target_value - entry_value) * quantity - charges
                if risk > 0:
                    reward_risk = round(reward / risk, 3)
        if side == "SELL":
            status = "SHORT_RESEARCH_ONLY_DISABLED_FOR_INDIA_PILOT"
        elif side == "BUY" and row.get("direction") == "BUY" and quantity > 0:
            status = "MANUAL_REVIEW_ONLY_NO_ORDER_SUBMITTED"
        elif side == "HOLD":
            status = "HOLD_NO_ENTRY"
        else:
            status = "STRATEGY_OR_AI_DID_NOT_APPROVE_ENTRY"
        return {
            "status": status, "execution": "NOT_SUBMITTED",
            "direction": row.get("direction", "AVOID"),
            "strategy_decision": side, "entry_trigger_price": entry_value if valid_prices else None,
            "stop_loss": stop_value if valid_prices else None,
            "profit_target": target_value if valid_prices else None,
            "suggested_quantity": quantity,
            "position_notional_inr": round(quantity * entry_value, 2) if quantity else 0.0,
            "estimated_round_trip_charges_inr": charges,
            "charge_estimate_basis": "paper schedule; verify current Zerodha charges",
            "risk_reward_after_estimated_charges": reward_risk,
            "signal_as_of": signal_as_of.isoformat(),
            "signal_expires_at": (signal_as_of + timedelta(minutes=5)).isoformat(),
            "data_source": row.get("data_source", "UNKNOWN"),
            "quote_timestamp": None,
            "latest_bar_timestamp": row.get("latest_bar"),
            "reason": row.get("reason", ""),
            "research_only": True,
        }

    def _evaluate_batch(
        self, result: dict[str, Any], timestamp: datetime, strategy_name: str,
        top_n: int, scan: Any, candidates: Any, *, candidate_offset: int,
    ) -> None:
        result["scan"] = plain(scan)
        result["diagnostics"] = []
        for record in self.store.scanner_runs.candidates(scan.scan_id, limit=1000):
            payload = record["payload"]
            quality = record["quality_status"]
            instrument = self.instruments[record["instrument_id"]]
            market = self.markets.get(instrument.market)
            covered = market.is_exchange_covered(
                timestamp.astimezone(ZoneInfo(instrument.timezone)).date(), instrument.exchange)
            status = (
                "UNSUPPORTED" if not covered else
                {"VALID": "AVAILABLE", "STALE": "STALE", "INVALID": "INVALID",
                 "INCOMPLETE": "MISSING", "UNKNOWN": "MISSING"}[quality])
            result["diagnostics"].append({
                "instrument_id": instrument.instrument_id, "market": instrument.market,
                "currency": instrument.currency, "asset_class": instrument.asset_class.value,
                "active": instrument.active, "tradable": instrument.tradable,
                "accepted": bool(record["accepted"]), "selected": bool(record["selected"]),
                "ohlcv_status": status, "data_quality": quality,
                "provider_status": payload["provider_status"],
                "data_timestamp": record["data_timestamp"],
                "session": payload["market_status"], "calendar_covered": covered,
                "reasons": payload["rejection_reasons"],
                "scan_id": scan.scan_id,
            })
        strategy = self.strategies[strategy_name]
        metadata = getattr(strategy, "metadata", None)
        signals: dict[str, Signal] = {}
        rows: dict[str, dict[str, Any]] = {}
        for candidate in candidates:
            instrument = self.instruments[candidate.instrument_id]
            rows[instrument.instrument_id] = {
                "instrument_id": instrument.instrument_id, "market": instrument.market,
                "currency": instrument.currency, "direction": "AVOID", "score": 0.0,
                "strategy": strategy_name,
                "strategy_version": metadata.version if isinstance(metadata, StrategyMetadata) else None,
                "strategy_signal": None, "ai_assessment": None,
                "ai_status": "CONFIGURATION_MISSING" if self.assessment is None else "NOT_ASSESSED",
                "as_of": timestamp.isoformat(), "data_quality": "UNKNOWN",
                "execution": "NOT_SUBMITTED", "risk_flags": [],
                "data_source": self.data.name,
                "reason": "NO_SIGNAL", "evidence": None, "market_regime": None,
            }

        snapshots = ()
        selected_ids = (
            {candidate.instrument_id for candidate in scan.candidates}
            if self.assessment is None else set())
        if scan.candidates:
            run, snapshots = self.research.run_scan(
                scan.scan_id, as_of=timestamp, limit=top_n,
                candidate_offset=candidate_offset)
            result["research_run"] = plain(run)
            if self.assessment is not None and snapshots:
                market_code = str(result.get("market") or scan.markets[0])
                session_day = timestamp.astimezone(
                    ZoneInfo(self.markets.get(market_code).timezone)).date().isoformat()
                shortlist = self.assessment.shortlist(
                    [snapshot.snapshot_id for snapshot in snapshots],
                    market=market_code, session=session_day)
                result["ai_shortlist"] = plain(shortlist)
                selected_ids = {
                    item["instrument_id"] for item in shortlist.get("candidates", [])[:top_n]
                } if shortlist.get("status") == "RESEARCH_COMPLETE" else set()
            elif self.assessment is None:
                result["ai_shortlist"] = {
                    "status": "AI_UNAVAILABLE", "reason": "CONFIGURATION_MISSING",
                    "candidates": [], "execution": "NOT_SUBMITTED",
                }

        for snapshot in snapshots:
            row = rows[snapshot.instrument_id]
            row["snapshot_id"] = snapshot.snapshot_id
            row["evidence"] = plain(snapshot)
            missing = [item.component for item in snapshot.components if item.status.value != "AVAILABLE"]
            row["risk_flags"] = [f"EVIDENCE_UNAVAILABLE:{name}" for name in missing]

        for candidate in candidates:
            instrument = self.instruments[candidate.instrument_id]
            row = rows[instrument.instrument_id]
            if instrument.instrument_id not in selected_ids:
                row["reason"] = "NOT_SELECTED_BY_AI_SHORTLIST" if self.assessment else (
                    "AI_CONFIGURATION_MISSING")
                row["ai_status"] = "NOT_SELECTED" if self.assessment else "CONFIGURATION_MISSING"
                continue
            if not isinstance(metadata, StrategyMetadata):
                row["reason"] = "STRATEGY_METADATA_UNAVAILABLE"
                continue
            if (
                "*" not in metadata.supported_markets and instrument.market not in metadata.supported_markets
                or instrument.asset_class not in metadata.supported_asset_classes
            ):
                row["reason"] = "STRATEGY_UNSUPPORTED_INSTRUMENT"
                continue
            session = self.sessions.get(instrument.market)
            if session is None:
                row["reason"] = "RESEARCH_SESSION_NOT_CONFIGURED"
                continue
            market = self.markets.get(instrument.market)
            day = timestamp.astimezone(ZoneInfo(instrument.timezone)).date()
            if not market.is_exchange_covered(day, instrument.exchange) \
                    or market.phase(timestamp, instrument.exchange) is not SessionPhase.REGULAR:
                row["reason"] = "UNCOVERED_OR_CLOSED_MARKET"
                continue
            interval = getattr(getattr(strategy, "config", None), "interval", None)
            if not isinstance(interval, str):
                row["reason"] = "STRATEGY_INTERVAL_UNSUPPORTED"
                continue
            step = interval_delta(interval)
            try:
                bars = self.data.get_ohlcv(
                    instrument, interval, timestamp - timedelta(days=5), timestamp)
                # Validate the full response before removing the incomplete trailing bar.
                report = validate_bars(
                    bars, interval, timezone=instrument.timezone,
                    requested_start=timestamp - timedelta(days=5), requested_end=timestamp)
                if not report.ok:
                    raise DataQualityError(report.issues)
                bars = completed_intraday_bars(bars, interval, timestamp)
                report = validate_bars(
                    bars, interval, timezone=instrument.timezone,
                    now=timestamp, max_age=step * 2)
                if not report.ok:
                    raise DataQualityError(report.issues)
                signal = strategy.evaluate(instrument, bars, session, as_of=timestamp)
                if (signal.instrument_id != instrument.instrument_id or signal.symbol != instrument.symbol
                        or signal.strategy != strategy_name or signal.timestamp > timestamp):
                    raise ValueError("strategy returned invalid signal provenance")
                signals[instrument.instrument_id] = signal
                self.store.signals.save(signal)
                row.update(
                    strategy_signal=plain(signal), data_quality="PASS",
                    reason="; ".join(signal.reasons), latest_bar=bars.index[-1].isoformat())
                if isinstance(row.get("evidence"), dict):
                    row["evidence"].setdefault("evidence", []).append({
                        "evidence_id": f"strategy:{signal.instrument_id}:{signal.timestamp.isoformat()}",
                        "component": "strategy", "as_of": signal.timestamp.isoformat(),
                        "observed_at": bars.index[-1].isoformat(),
                        "source": strategy_name, "quality": "VALID",
                        "payload": {
                            "side": signal.side.value, "entry_price": signal.entry_price,
                            "stop_loss": signal.stop_loss, "take_profit": signal.take_profit,
                            "reasons": list(signal.reasons),
                        },
                        "provenance": {"strategy_version": row["strategy_version"]},
                    })
                regime = MarketRegimeEvaluator(RegimeConfig(
                    interval=interval, max_bar_age=step * 2)).evaluate(
                        instrument, bars, as_of=timestamp)
                row["market_regime"] = plain(regime)
            except DataQualityError as exc:
                row.update(data_quality=data_status(exc.issues), reason=",".join(exc.issues))
            except (DataProviderError, RegimeUnavailable) as exc:
                row.update(data_quality="MISSING", reason=f"DATA_UNAVAILABLE:{type(exc).__name__}")
                logger.warning("deterministic research data unavailable",
                               extra={"instrument_id": instrument.instrument_id})

        for snapshot in snapshots:
            row = rows[snapshot.instrument_id]
            signal = signals.get(snapshot.instrument_id)
            if signal is None or row["data_quality"] != "PASS":
                continue
            actionable = signal.side is not SignalSide.HOLD and all(
                price is not None and price > 0
                for price in (signal.entry_price, signal.stop_loss, signal.take_profit, signal.reward_risk))
            if actionable and not self.instruments[snapshot.instrument_id].tradable:
                row["reason"] = "INSTRUMENT_NOT_TRADABLE_FOR_PAPER"
                row["risk_flags"].append("INSTRUMENT_NOT_TRADABLE_FOR_PAPER")
                actionable = False
            if signal.side is not SignalSide.HOLD and not actionable:
                row["reason"] = "INCOMPLETE_STRATEGY_RISK_PRICES"
            if signal.side is SignalSide.SELL and self.instruments[snapshot.instrument_id].shortable is not True:
                actionable = False
                row["reason"] = "SHORT_NOT_SUPPORTED"
            technical_ok = {"technical", "regime"}.issubset({
                item.component for item in snapshot.components if item.status.value == "AVAILABLE"})
            if not technical_ok:
                actionable = False
                row["reason"] = "CRITICAL_RESEARCH_UNAVAILABLE"
            if self.assessment is not None:
                try:
                    opportunity = self.assessment.assess(
                        snapshot.snapshot_id, strategy_allowlist=(strategy_name,))
                    assessment = opportunity.assessment
                    row["ai_assessment"] = plain(assessment)
                    row["ai_status"] = assessment.status.value
                    row["risk_flags"].extend(assessment.risk_flags)
                    expected_bias = "BULLISH" if signal.side is SignalSide.BUY else "BEARISH"
                    aligned = (
                        opportunity.state.value == "STRATEGY_SELECTED"
                        and assessment.directional_bias.value == expected_bias
                        and assessment.recommended_strategy == strategy_name
                        and opportunity.ranking is not None)
                    actionable = actionable and aligned
                    if actionable and opportunity.ranking is not None:
                        row["score"] = opportunity.ranking.score
                        row["ranking"] = plain(opportunity.ranking)
                    elif not aligned:
                        row["reason"] += "; AI_REJECTED_OR_INCOMPATIBLE"
                except CandidateAssessmentError as exc:
                    row.update(ai_status="AI_INVALID", reason=f"AI_INVALID:{type(exc).__name__}")
                    actionable = False
                    logger.warning("personal AI context rejected", extra={"snapshot_id": snapshot.snapshot_id})
            elif actionable:
                row["reason"] += "; AI_CONFIGURATION_MISSING: final recommendation withheld"
                row["risk_flags"].append("AI_CONFIGURATION_MISSING")
                actionable = False
            if actionable:
                row["direction"] = "BUY" if signal.side is SignalSide.BUY else "SHORT"
        ordered = sorted(rows.values(), key=lambda row: (-row["score"], row["instrument_id"]))
        for index, row in enumerate(ordered, 1):
            row["rank"] = index
        result["recommendations"] = ordered
        result["candidate_count"] = len(candidates)
        result["strategy_evaluated_count"] = len(signals)
        actionable_count = sum(row["direction"] in {"BUY", "SHORT"} for row in ordered)
        result["actionable_count"] = actionable_count
        evaluated_rows = [row for row in ordered if row["ai_status"] != "NOT_SELECTED"]
        incomplete = not snapshots or any(
            row["data_quality"] != "PASS" or row["ai_status"] not in {"COMPLETE", "NOT_SELECTED"}
            or row["risk_flags"] for row in evaluated_rows)
        result["status"] = (
            "FAILED" if scan.status.value == "FAILED" else
            "NO_ELIGIBLE_CANDIDATES" if not scan.candidates else
            "PARTIAL" if incomplete else
            "NO_ACTIONABLE_SETUP" if actionable_count == 0 else "COMPLETE")
        if not scan.candidates:
            result["completion_reason"] = "NO_ELIGIBLE_CANDIDATES"
            if scan.status.value == "FAILED":
                result["failure"] = "SCANNER_FAILED: inspect scanner diagnostics"

    def _timestamp(self, value: datetime | None) -> datetime:
        now = self.clock()
        timestamp = value if value is not None else now.replace(
            minute=now.minute - now.minute % 5, second=0, microsecond=0)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        if timestamp > self.clock():
            raise ValueError("as_of cannot be in the future")
        return timestamp.astimezone(timezone.utc)
