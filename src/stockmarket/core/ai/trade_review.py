"""Read-only shadow trade review and point-in-time replay inputs."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from math import isclose
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from ..models import Instrument
from .analyst import AIAnalyst
from .schemas import StockShortlistSchema, TradeReviewSchema


def wait_deadline(decision_at: datetime) -> datetime:
    """A WAIT may survive only until the next fifteen-minute boundary or entry cutoff."""
    local = as_time(decision_at).astimezone(ZoneInfo("Asia/Kolkata"))
    boundary = local.replace(minute=(local.minute // 15) * 15, second=0, microsecond=0)
    cutoff = local.replace(hour=15, minute=0, second=0, microsecond=0)
    return min(boundary + timedelta(minutes=15), cutoff)


def wait_transition(
    review: Mapping[str, Any], *, at: datetime, bar_at: datetime | None = None,
    price: float | None = None, intent: str | None = None,
    target: float | None = None, stop: float | None = None,
) -> str:
    """Reassess only on a newer completed bar while the original setup stays in bounds."""
    at = as_time(at)
    if at >= as_time(review["expires_at"]):
        return "EXPIRED"
    if price is not None and stop is not None and target is not None and not min(stop, target) < price < max(stop, target):
        return "INVALIDATED_PRICE"
    if intent is not None and intent != review["setup"]["intent"]:
        return "INVALIDATED_DIRECTION"
    if bar_at is None or as_time(bar_at) <= as_time(review["bar_at"]):
        return "WAITING_FOR_NEW_BAR"
    if as_time(bar_at) + timedelta(minutes=5) > at:
        return "WAITING_FOR_BAR_CLOSE"
    if price is None or stop is None or target is None:
        return "WAITING_FOR_VALID_PRICE"
    return "REASSESS"


def as_time(value: Any) -> datetime:
    stamp = value if isinstance(value, datetime) else (
        datetime.fromisoformat(value) if isinstance(value, str) else None)
    if stamp is None or stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("an aware timestamp is required")
    return stamp


def available_evidence(records: Iterable[Mapping[str, Any]], cutoff: datetime) -> list[Mapping[str, Any]]:
    """Admit immutable archived versions known before the decision."""
    cutoff = as_time(cutoff)
    accepted = []
    for record in records:
        try:
            published = as_time(record.get("published_at"))
            observed = as_time(record.get("observed_at"))
            available = as_time(record.get("available_at"))
            revision = as_time(record.get("revision_available_at") or available)
        except ValueError:
            continue
        if max(published, observed, revision) <= available <= cutoff:
            accepted.append(record)
    return accepted


def discover_from_frozen_evidence(
    analyst: AIAnalyst, records: Sequence[Mapping[str, Any]], *, cutoff: datetime,
) -> dict[str, Any]:
    """Reconstruct a historical shortlist from approved archived excerpts without web tools."""
    cutoff = as_time(cutoff)
    session = cutoff.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
    snapshots = {}
    for row in available_evidence(records, cutoff):
        eid, iid, excerpt = row.get("evidence_id"), row.get("instrument_id"), row.get("excerpt")
        if row.get("ai_export_allowed") is True and all(isinstance(x, str) and x for x in (eid, iid, excerpt)):
            if eid in snapshots:
                raise ValueError("frozen evidence IDs must be unique")
            snapshots[eid] = {"evidence_id": eid, "instrument_id": iid, "excerpt": excerpt}
    metadata = {"cutoff": cutoff.isoformat(), "measurement": "HISTORICAL_RECONSTRUCTION"}
    if not snapshots:
        return {**metadata, "status": "NO_APPROVED_ARCHIVED_EVIDENCE", "candidates": []}
    response = analyst.analyze("stock_shortlist", json.dumps({
        "market": "IN", "session": session, "evidence": list(snapshots.values()),
    }, separators=(",", ":")))
    note = response.output
    if (not response.ok or not isinstance(note, StockShortlistSchema)
            or (note.market, note.session) != ("IN", session)
            or any(any(eid not in snapshots or snapshots[eid]["instrument_id"] != c.instrument_id
                       for eid in c.evidence_ids) for c in note.candidates)):
        return {**metadata, "status": "UNVERIFIED_SHORTLIST", "candidates": []}
    ranked = [c for c in note.candidates if c.directional_bias != "NEUTRAL"]
    return {**metadata, "status": "RECONSTRUCTED", "prompt_hash": response.prompt_hash,
            "available_at": datetime.now(timezone.utc).isoformat(),
            "candidates": [{**c.model_dump(mode="json"), "rank": i} for i, c in enumerate(ranked, 1)]}


def risk_screen(
    review: TradeReviewSchema, instrument: Instrument, risk: Mapping[str, Any],
    *, generation_id: str, decision_at: datetime,
) -> str:
    """Only recognize an unchanged bracket with timely deterministic proposal approval.

    A matched approval is advisory. Any future execution still needs fresh quote,
    position sizing, and final risk validation through the existing trading service.
    """
    if review.recommendation != "APPROVE":
        return "STAND_ASIDE"
    proposal = risk.get("trade_proposal") or {}
    decision = risk.get("decision") or {}
    if risk.get("status") != "RISK_APPROVED" or decision.get("status") != "APPROVED":
        return "DETERMINISTIC_RISK_BLOCKED"
    try:
        decision_at = as_time(decision_at)
        approved_at = as_time(decision.get("timestamp"))
        created_at = as_time(proposal.get("created_at"))
    except ValueError:
        return "DETERMINISTIC_RISK_UNAVAILABLE"
    if (proposal.get("generation_id") != generation_id
            or proposal.get("instrument_id") != instrument.instrument_id
            or not approved_at <= created_at <= decision_at):
        return "DETERMINISTIC_RISK_BLOCKED"
    levels = (review.entry, review.target, review.stop)
    if any(level is None or not instrument.is_valid_price(level) for level in levels):
        return "INVALID_PRICE_TICK"
    entry, target, stop = levels
    assert entry is not None and target is not None and stop is not None
    intent = proposal.get("intent")
    if not ((intent == "BUY" and stop < entry < target)
            or (intent == "SHORT_SELL" and target < entry < stop)):
        return "INVALID_BRACKET"
    approved = (proposal.get("entry_price"), proposal.get("target_price"), proposal.get("stop_price"))
    if any(not isinstance(price, (int, float)) or not isclose(level, price, rel_tol=0, abs_tol=1e-8)
           for level, price in zip((entry, target, stop), approved)):
        return "CHANGED_BRACKET_REQUIRES_NEW_RISK_EVALUATION"
    return "MATCHES_RISK_APPROVED_PROPOSAL"


def replay_arms(
    deterministic: Sequence[str], archived_rankings: Sequence[Mapping[str, Any]],
    reviews: Sequence[Mapping[str, Any]], *, cutoff: datetime, setup_ids: Mapping[str, str],
    max_review_age: timedelta = timedelta(minutes=15),
) -> dict[str, Any]:
    """Build matched candidate inputs, without performing or simulating execution.

    All arms must subsequently use the same deterministic strategy, pricing, fill,
    and portfolio-risk replay. Missing archives are distinct from a decision to abstain.
    """
    cutoff = as_time(cutoff)
    archive_by_id = {}
    for row in available_evidence(archived_rankings, cutoff):
        iid, rank = row.get("instrument_id"), row.get("rank")
        if (row.get("measurement") != "HISTORICAL_RECONSTRUCTION"
                and isinstance(iid, str) and type(rank) is int and 1 <= rank <= 25):
            archive_by_id.setdefault(iid, rank)
    ordered = sorted(archive_by_id, key=lambda iid: (archive_by_id[iid], iid))[:25]
    limit = min(len(ordered), len(set(deterministic)))
    if not limit:
        return {"status": "NO_MATCHED_ARCHIVE", "cutoff": cutoff.isoformat(), "deterministic": [], "ai_ranked": [],
                "ai_review_approved": [], "unreviewed": []}
    ai = ordered[:limit]
    needs_review = {iid: setup_ids[iid] for iid in ai if iid in setup_ids}
    eligible: dict[str, Mapping[str, Any]] = {}
    for row in reviews:
        try:
            evidence_at = as_time(row.get("decision_at"))
            available = as_time(row.get("review_available_at"))
        except ValueError:
            continue
        iid = row.get("instrument_id")
        if (iid in needs_review and row.get("generation_id") == needs_review[iid]
                and row.get("status") == "REVIEWED" and row.get("measurement") == "PROSPECTIVE_SHADOW"
                and cutoff - max_review_age <= evidence_at <= available <= cutoff):
            previous = eligible.get(iid)
            if previous is None or as_time(previous["review_available_at"]) < available:
                eligible[iid] = row
    return {
        "status": "MATCHED" if len(eligible) == len(needs_review) else "INCOMPLETE_TRADE_REVIEW_ARCHIVE",
        "cutoff": cutoff.isoformat(),
        "deterministic": list(dict.fromkeys(deterministic))[:limit],
        "ai_ranked": ai,
        "ai_review_approved": [
            {"instrument_id": iid, "generation_id": eligible[iid]["generation_id"]}
            for iid in ai if iid in eligible
            and eligible[iid].get("risk_screen") == "MATCHES_RISK_APPROVED_PROPOSAL"
            and (eligible[iid].get("recommendation") or {}).get("recommendation") == "APPROVE"
        ],
        "unreviewed": [iid for iid in needs_review if iid not in eligible],
    }


def compare_replay(
    decision_inputs: Sequence[Mapping[str, Any]], *,
    simulate: Callable[[Sequence[Mapping[str, Any]], Mapping[str, Any]], Mapping[str, Any]],
    execution_policy: Mapping[str, Any],
) -> dict[str, Any]:
    """Run all three arms through the same supplied portfolio simulator.

    Compare only common decision windows. Retain candidate IDs that have no setup
    on the ranking-only arms. The review arm may execute only approved setup IDs
    and must still run the simulator's normal strategy and risk admission.
    """
    matched = [row for row in decision_inputs if row.get("status") == "MATCHED"]
    arms = {}
    for name in ("deterministic", "ai_ranked", "ai_review_approved"):
        baskets = [{"cutoff": row["cutoff"], "candidates": row[name]} for row in matched]
        if baskets:
            arms[name] = dict(simulate(deepcopy(baskets), deepcopy(dict(execution_policy))))
    return {"matched_decisions": len(matched), "excluded_decisions": len(decision_inputs) - len(matched),
            "execution_policy": dict(execution_policy), "results": arms}
