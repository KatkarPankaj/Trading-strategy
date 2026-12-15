"""Point-in-time, paired AI review attribution for the evaluation paper ledger."""

from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
import json
from math import isclose
from statistics import mean, median

from scripts.india_trade_review_shadow import candle_features, open_readonly
from stockmarket.api.bootstrap import instrument_from_row
from stockmarket.core.data import DataQualityError


def timestamp(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("Review and execution timestamps require an explicit offset")
    return at.astimezone(UTC)


def json_lines(path):
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    rows = []
    for index, line in enumerate(lines):
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            if index != len(lines) - 1:
                raise
    return rows


def setup_matches(review, entry):
    if (review.get("measurement") != "PROSPECTIVE_SHADOW"
            or review.get("status") != "REVIEWED"
            or review.get("generation_id") != entry.get("generation_id")
            or review.get("instrument_id") != entry["instrument_id"]):
        return False
    setup = review.get("setup") or {}
    if setup.get("strategy") != entry.get("strategy") or setup.get("intent") != entry.get("intent"):
        return False
    for reviewer, proposal in (("entry", "entry_price"), ("stop", "stop_price"), ("target", "target_price")):
        left, right = setup.get(reviewer), entry.get(proposal)
        if not isinstance(left, (float, int)) or not isinstance(right, (float, int)):
            return False
        if not isclose(left, right, rel_tol=0, abs_tol=1e-8):
            return False
    return True


def adjudicate(entry, reviews, transitions, until):
    at = timestamp(entry["entry_at"])
    eligible = []
    later = []
    for row in reviews:
        if not setup_matches(row, entry) or not row.get("review_available_at") or not row.get("expires_at"):
            continue
        label = (row.get("recommendation") or {}).get("recommendation")
        if label not in {"APPROVE", "WAIT", "REJECT"}:
            continue
        ready, expiry = timestamp(row["review_available_at"]), timestamp(row["expires_at"])
        if not timestamp(row["decision_at"]) <= ready < expiry or ready >= until:
            continue
        if ready <= at < expiry:
            eligible.append((ready, row))
        elif at < ready:
            later.append((ready, row))
    if not eligible:
        result = {"decision": "NO_TIMELY_REVIEW", "counterfactual": "WITHHELD_NO_REVIEW",
                  "late_exact_review": bool(later)}
        if later:
            ready, matched = min(later, key=lambda value: value[0])
            result["late_review_decision"] = matched["recommendation"]["recommendation"]
            result["review_latency_seconds"] = round((ready - timestamp(matched["decision_at"])).total_seconds(), 2)
            result["review_entry_lead_seconds"] = round((at - ready).total_seconds(), 2)
        return result

    ready, matched = max(eligible, key=lambda value: value[0])
    # A decision invalidated by a recorded WAIT transition cannot cover a later entry.
    after_review = [t for t in transitions if t.get("generation_id") == matched["generation_id"]
                    and ready <= timestamp(t["at"]) < until]
    label = matched["recommendation"]["recommendation"]
    result = {"decision": label, "review_available_at": matched["review_available_at"],
              "review_expires_at": matched["expires_at"],
              "risk_screen": matched.get("risk_screen"), "late_exact_review": False}
    result.update(review_latency_seconds=round((ready - timestamp(matched["decision_at"])).total_seconds(), 2),
                  review_entry_lead_seconds=round((at - ready).total_seconds(), 2))
    if label == "APPROVE":
        eligible_risk = matched.get("risk_screen") == "MATCHES_RISK_APPROVED_PROPOSAL"
        result["counterfactual"] = "RETAIN_RECORDED_FILL" if eligible_risk else "BLOCKED_BY_RISK"
    elif label == "REJECT":
        result["counterfactual"] = "BLOCKED_BY_REVIEW"
    else:
        transition = min(after_review, key=lambda row: timestamp(row["at"]), default=None)
        result.update(counterfactual="DELAYED_NO_PROVEN_FILL",
                      wait_transition=transition.get("state") if transition else None,
                      wait_transition_at=transition.get("at") if transition else None,
                      delay_observed_seconds=max(0, round(((timestamp(transition["at"]) if transition else
                          min(timestamp(matched["expires_at"]), until)) - at).total_seconds(), 2)))
        if transition and timestamp(transition["at"]) <= at:
            result["counterfactual"] = "WITHHELD_INVALIDATED_WAIT"
    return result


def metrics(rows):
    closed = sorted((row for row in rows if row["net_pnl"] is not None), key=lambda r: r["closed_at"])
    values = [row["net_pnl"] for row in closed]
    positive = sum(x for x in values if x > 0)
    negative = -sum(x for x in values if x < 0)
    point = peak = drawdown = 0.0
    for value in values:
        point += value
        peak = max(peak, point)
        drawdown = max(drawdown, peak - point)
    return {"closed_trades": len(values), "winners": sum(x > 0 for x in values),
            "losers": sum(x < 0 for x in values), "net_inr": round(sum(values), 2),
            "net_expectancy_inr": round(mean(values), 2) if values else None,
            "profit_factor": round(positive / negative, 3) if negative else None,
            "realized_drawdown_inr": round(drawdown, 2)}


def risk_flags(proposal, signal, instruments, entry_at):
    provenance = proposal.get("provenance") or {}
    expected = provenance.get("expected_round_trip_after_costs") or {}
    ratio = expected.get("net_reward_risk")
    flags = {"reward_risk_below_0_5": ratio < .5 if isinstance(ratio, (float, int)) else None,
             "weak_directional_momentum": None, "momentum_fading": None,
             "range_bound": None, "near_directional_session_extreme": None}
    evidence = {"expected_net_reward_risk": ratio}
    trace = signal.get("provenance") or {}
    iid = proposal.get("instrument_id")
    try:
        as_of = timestamp(trace["evaluation_as_of"])
        bar = timestamp(trace["data_timestamp"])
        if iid not in instruments or not bar + timedelta(minutes=5) <= as_of <= entry_at:
            return flags, evidence
        features = candle_features(instruments, iid, as_of, bar)
        if not isclose(features["latest_close"], trace["evaluation_price"], rel_tol=0, abs_tol=1e-8):
            return flags, evidence
        side = 1 if proposal.get("side") == "BUY" else -1
        momentum = side * features["momentum_15m_pct"]
        closes = [bar[3] for bar in features["recent_completed_ohlcv"]]
        recent = side * (closes[-1] / closes[-2] - 1)
        earlier = side * (closes[-2] / closes[0] - 1) / 2
        level = features["observed_session_high" if side > 0 else "observed_session_low"]
        distance = abs(float(proposal["entry_price"]) / level - 1) * 100
        regime = features["causal_stock_regime"]
        flags.update(weak_directional_momentum=momentum <= .20,
                     momentum_fading=earlier > 0 and recent < earlier / 2,
                     range_bound=regime == "RANGE_BOUND" if regime != "UNKNOWN" else None,
                     near_directional_session_extreme=distance <= .15)
        evidence.update(directional_momentum_15m_pct=round(momentum, 4),
                        regime=regime, distance_from_extreme_pct=round(distance, 4))
    except (DataQualityError, KeyError, TypeError, ValueError, ZeroDivisionError):
        pass
    return flags, evidence


def reviewer_audit(ledger, archive, start, cutoff):
    session_open = datetime.combine(cutoff.date(), time(9, 15), cutoff.tzinfo)
    lower, upper = session_open.astimezone(UTC).isoformat(), cutoff.astimezone(UTC).isoformat()
    until = cutoff.astimezone(UTC)
    reviews = json_lines(archive)
    transitions = json_lines(archive.with_suffix(".lifecycle.jsonl"))
    rows = []
    with closing(open_readonly(ledger)) as db:
        db.execute("BEGIN")
        instruments = {row["instrument_id"]: instrument_from_row(dict(row))
                       for row in db.execute("SELECT * FROM instruments WHERE market='IN'")}
        completed = {}
        for row in db.execute("SELECT payload,known_at FROM paper_outcomes WHERE closed_at>=? AND known_at<?",
                              (lower, upper)):
            episode = json.loads(row["payload"])
            if episode["fill_ids"]:
                completed[episode["fill_ids"][0]] = episode
        fills = db.execute("""
            SELECT f.fill_id,f.client_order_id,f.instrument_id,f.timestamp,o.trade_intent,o.strategy,
                   p.proposal_payload,g.payload
            FROM fills f JOIN orders o ON o.client_order_id=f.client_order_id
            LEFT JOIN proposal_submissions p ON p.client_order_id=f.client_order_id
            LEFT JOIN generated_strategy_signals g ON g.generation_id=json_extract(p.proposal_payload,'$.generation_id')
            WHERE f.timestamp>=? AND f.timestamp<? AND o.trade_intent IN ('BUY','SHORT_SELL')
            ORDER BY f.timestamp,f.fill_id
            """, (lower, upper)).fetchall()
    seen_orders = set()
    for raw in fills:
        fill_id, order_id, iid, at, intent, strategy, proposal_json, signal_json = raw
        if order_id in seen_orders:
            continue
        seen_orders.add(order_id)
        proposal = json.loads(proposal_json) if proposal_json else {}
        entry = {**proposal, "entry_at": at, "instrument_id": iid, "intent": intent, "strategy": strategy}
        paired = adjudicate(entry, reviews, transitions, until)
        episode = completed.get(fill_id)
        flags, evidence = risk_flags(entry, json.loads(signal_json) if signal_json else {}, instruments, timestamp(at))
        rows.append({"entry_at": at, "instrument_id": iid, "strategy": strategy,
                     "generation_id": proposal.get("generation_id"), "fill_id": fill_id,
                     "closed_at": episode.get("closed_at") if episode else None,
                     "net_pnl": episode.get("net_pnl") if episode else None,
                     "pre_entry_flags": flags, "pre_entry_evidence": evidence, **paired})
    closed = [row for row in rows if row["net_pnl"] is not None]
    retained = [row for row in closed if row["counterfactual"] == "RETAIN_RECORDED_FILL"]
    prevented = [row for row in closed if row["decision"] in {"WAIT", "REJECT"}
                 or row["counterfactual"] == "BLOCKED_BY_RISK"]
    waits = [row for row in rows if row["decision"] == "WAIT"]
    closed_waits = [row for row in waits if row["net_pnl"] is not None]
    latencies = [row["review_latency_seconds"] for row in waits]
    wait_summary = {
        "timely_waits": len(waits),
        "late_exact_waits": sum(row.get("late_review_decision") == "WAIT" for row in rows),
        "median_response_seconds": round(median(latencies), 2) if latencies else None,
        "resolved_transitions": dict(Counter(row.get("wait_transition") or "UNRESOLVED" for row in waits)),
        "avoided_losses_inr": round(-sum(row["net_pnl"] for row in closed_waits if row["net_pnl"] < 0), 2),
        "missed_winners_inr": round(sum(row["net_pnl"] for row in closed_waits if row["net_pnl"] > 0), 2),
        "filled_after_verified_reassessment": 0,
    }
    cohorts = {}
    for flag in rows[0]["pre_entry_flags"] if rows else ():
        cohorts[flag] = {"flag_present": metrics([r for r in closed if r["pre_entry_flags"][flag] is True]),
                         "flag_absent": metrics([r for r in closed if r["pre_entry_flags"][flag] is False]),
                         "unknown": sum(r["pre_entry_flags"][flag] is None for r in closed)}
    unfilled = Counter()
    generations = {row["generation_id"] for row in rows}
    for review in reviews:
        ready = review.get("review_available_at")
        if (ready and timestamp(ready) < until and review.get("generation_id") not in generations
                and review.get("measurement") == "PROSPECTIVE_SHADOW"):
            unfilled[(review.get("recommendation") or {}).get("recommendation", review["status"])] += 1
    return {
        "scope": "Synthetic evaluation ledger, paired recorded entries only. This is not an independent portfolio replay. "
                 "No later fill is credited without a fresh, matching deterministic approval and executable evidence.",
        "cutoff": cutoff.isoformat(), "baseline": metrics(closed), "hypothetical_ai_gated": metrics(retained),
        "timely_decisions": dict(Counter(r["decision"] for r in rows)),
        "unfilled_or_unmatched_review_decisions": dict(unfilled),
        "matched_closed_baseline": metrics([r for r in closed if r["decision"] != "NO_TIMELY_REVIEW"]),
        "entries_in_window": sum(timestamp(r["entry_at"]) >= start for r in rows),
        "known_review_avoided_losses_inr": round(-sum(r["net_pnl"] for r in prevented if r["net_pnl"] < 0), 2),
        "known_review_missed_winners_inr": round(sum(r["net_pnl"] for r in prevented if r["net_pnl"] > 0), 2),
        "unreviewed_closed": metrics([r for r in closed if r["decision"] == "NO_TIMELY_REVIEW"]),
        "delayed_entries": sum(r["counterfactual"] == "DELAYED_NO_PROVEN_FILL" for r in rows),
        "wait_analysis": wait_summary,
        "verified_delayed_fills": 0, "risk_flag_cohorts": cohorts, "trades": rows,
        "learning": "Small samples and incomplete review coverage cannot establish reviewer uplift.",
    }

