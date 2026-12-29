"""Advisory India WATCH replay. This module cannot submit orders."""

from collections import Counter
from datetime import datetime, timedelta
from math import isfinite
import json

from ..india_charges import estimate_cnc_leg, paper_entry_economics, paper_round_trip
from ..strategies.orb_vwap import OrbVwapConfig
from .relative_plan import WATCH_DATA_REASONS, watch_condition

STEP = timedelta(minutes=5)


def _fee(quantity, price, sell):
    return estimate_cnc_leg(quantity, price, sell=sell, delivery=False, conservative=False)


def opportunity_state(at, expires, superseded, filled=False):
    if at >= expires:
        return "EXPIRED"
    if superseded is not None and superseded <= at:
        return "SUPERSEDED"
    if filled:
        return "ALREADY_EXECUTED"
    return "LIVE_STATE_MISMATCH"


def configurations(volume, rr, slippage):
    return {
        "reference": (volume, rr, slippage, 0),
        "lower_volume": (max(.1, round(volume - .1, 2)), rr, slippage, 0),
        "higher_volume": (round(volume + .2, 2), rr, slippage, 0),
        "lower_net_rr": (volume, max(.5, rr - .5), slippage, 0),
        "higher_net_rr": (volume, rr + .5, slippage, 0),
        "one_bar_later": (volume, rr, slippage, 1),
        "higher_slippage": (volume, rr, slippage + .001, 0),
    }


def replay(candidate, bars, session, close, config, *, budget, lot, stress_bps, fallback_rr):
    """Use only candles completed at decision time; enter no earlier than the next bar open."""
    volume, rr, slip, delay = config
    available = datetime.fromisoformat(candidate["available_at"])
    rejected = datetime.fromisoformat(candidate["rejected_at"])
    expires = datetime.fromisoformat(candidate["expires_at"])
    decision = candidate.get("decision")
    if decision not in {"WATCH", "BUY", "SHORT"}:
        return {"status": "ADVISORY_ONLY"}
    bars = bars.loc[(bars.index + STEP <= close) & ~bars.index.duplicated(keep=False)].sort_index()
    if bars.empty:
        return {"status": "CANDLES_UNAVAILABLE"}
    sign = 1 if candidate["direction"] == "LONG" else -1
    reason = "NO_COMPLETED_TRIGGER"
    for idx, start in enumerate(bars.index):
        at = start + STEP
        if not available <= at < expires or at <= rejected or not session.is_before_entry_cutoff(at):
            continue
        reason = (watch_condition(candidate, bars.iloc[:idx+1], session, at, volume_threshold=volume)
                  if decision == "WATCH" else None)
        if reason:
            continue
        entered_idx = idx + 1 + delay
        if entered_idx >= len(bars):
            return {"status": "NO_ENTRY_BAR"}
        entered = bars.index[entered_idx]
        if entered != at + delay * STEP:
            return {"status": "CANDLE_GAP_AT_ENTRY"}
        if entered >= expires or not session.is_before_entry_cutoff(entered):
            return {"status": "ENTRY_EXPIRED"}
        anchor = float(bars.iloc[idx]["close"])
        opening = float(bars.iloc[entered_idx]["open"])
        if not isfinite(opening) or opening <= 0:
            return {"status": "BAD_ENTRY_BAR"}
        fill = opening * (1 + sign * slip)
        stop = (anchor if decision == "WATCH" else opening) * (1 - sign * OrbVwapConfig().stop_loss_pct)
        target_pct = candidate.get("target_pct")
        target = (fill * (1 + sign * target_pct / 100)
                  if isinstance(target_pct, (int, float)) and 0 < target_pct <= 10
                  else fill + (fill - stop) * fallback_rr)
        if not (0 < stop < fill < target if sign == 1 else 0 < target < fill < stop):
            return {"status": "ENTRY_OUTSIDE_BRACKET"}
        quantity = int(budget / fill / lot) * lot
        if quantity < lot:
            return {"status": "POSITION_TOO_SMALL"}
        costs = paper_entry_economics(quantity, fill, target, stop, buy=sign == 1,
                                     slippage=slip, fee_estimator=_fee, stop_stress_bps=stress_bps)
        if costs["net_pnl"] <= 0 or costs["stressed_net_reward_risk"] < rr:
            return {"status": "NET_REWARD_RISK", "net_reward_risk": costs["stressed_net_reward_risk"]}
        return _exit(bars.iloc[entered_idx:], entered, fill, stop, target, quantity, sign, slip, close)
    return {"status": reason or "NO_COMPLETED_TRIGGER"}


def _exit(bars, entered, fill, stop, target, quantity, sign, slip, close, *, target_buffer=0):
    # The stop takes priority when both levels appear in the same OHLC bar.
    expected = entered
    for stamp, row in bars.iterrows():
        if stamp != expected or not all(isfinite(float(row[x])) and row[x] > 0 for x in ("open", "high", "low", "close")):
            return {"status": "EXIT_EVIDENCE_GAP"}
        expected += STEP
        stopped = row.low <= stop if sign == 1 else row.high >= stop
        hit = row.high >= target + target_buffer if sign == 1 else row.low <= target - target_buffer
        if stopped:
            mark = min(stop, row.open) if sign == 1 else max(stop, row.open)
            reason = "STOP"
            break
        if hit:
            mark, reason = target, "TARGET"
            break
        mark, reason = row.close, "SESSION_EXIT"
    if reason == "SESSION_EXIT" and expected != close:
        return {"status": "EXIT_EVIDENCE_GAP"}
    net = paper_round_trip(quantity, fill, mark, buy=sign == 1, slippage=slip, fee_estimator=_fee)["net_pnl"]
    return {"status": "CLOSED", "closed_at": expected.isoformat(), "net_pnl": net, "exit_reason": reason}


def compare(rows, metrics):
    """Comparable episode samples. These results are not a portfolio simulation."""
    result = metrics([row for row in rows if row.get("status") == "CLOSED"])
    count = result["closed_trades"]
    return {**result, "attempts": len(rows),
            "win_rate": result["winners"] / count if count else None,
            "decisions": dict(Counter(row["status"] for row in rows))}


def read_episodes(store, start, end):
    """Read a bounded snapshot before any provider requests."""
    bounds = (start.isoformat(), end.isoformat())
    with store.db.read_snapshot():
        batches = store.db.query(
            "SELECT payload FROM autonomous_research_runs WHERE status IN ('COMPLETE','PARTIAL') "
            "AND as_of>=? AND as_of<?", bounds)
        evaluations = store.db.query(
            "SELECT c.payload FROM autonomous_paper_cycle_candidates c "
            "JOIN autonomous_paper_cycles r USING(run_id) WHERE r.as_of>=? AND r.as_of<?", bounds)
        fills = store.db.query(
            "SELECT o.instrument_id, json_extract(g.payload,'$.ai_shortlist.research_at') AS research_at, "
            "MIN(f.timestamp) AS filled_at FROM fills f JOIN orders o USING(client_order_id) "
            "JOIN generated_strategy_signals g ON g.signal_id=o.signal_id "
            "WHERE f.timestamp>=? AND f.timestamp<? GROUP BY o.instrument_id, research_at", bounds)
    filled = {(row["instrument_id"], row["research_at"]): datetime.fromisoformat(row["filled_at"])
              for row in fills}
    published = {}
    actions = Counter()
    for batch in batches:
        shortlist = json.loads(batch["payload"]).get("shortlist") or {}
        if shortlist.get("status") != "RESEARCH_COMPLETE" or not shortlist.get("evaluated_at"):
            continue
        if shortlist.get("ai_no_trade_reasons"):
            actions["NO_TRADE_ROUNDS"] += 1
        for item in shortlist.get("candidates", ()):
            key = item["instrument_id"], item["research_at"]
            published[key] = {**item, "available_at": shortlist["evaluated_at"]}
            actions[item["decision"]] += 1
    trace_counts, invalid, rejected, previous = Counter(), Counter(), {}, {}
    # Keep the JSON sort outside the worker's time-limited SQLite snapshot.
    def decision_time(evaluation):
        trace = json.loads(evaluation["payload"]).get("decision_trace") or {}
        return trace.get("decision_timestamp") or ""

    for evaluation in sorted(evaluations, key=decision_time):
        row = json.loads(evaluation["payload"])
        trace = row.get("decision_trace") or {}
        item = row.get("ai_shortlist") or {}
        generation = row.get("signal") or {}
        provenance = generation.get("provenance") or {}
        generation_key = provenance.get("run_id"), provenance.get("candidate_id")
        old = previous.get(generation_key)
        if generation_key[0] and generation.get("status") == "SIGNAL_GENERATED":
            previous[generation_key] = row
        code = trace.get("rejection_code")
        if not code:
            continue
        trace_counts[code] += 1
        key = item.get("instrument_id"), item.get("research_at")
        candidate = published.get(key)
        if code == "INVALID_OPPORTUNITY_STATE":
            if not candidate or not trace.get("decision_timestamp"):
                invalid["UNCLASSIFIED_MISSING_PROVENANCE"] += 1
                continue
            at = datetime.fromisoformat(trace["decision_timestamp"])
            successor = _supersession(candidate, published.values())
            fill = filled.get(key)
            state = opportunity_state(
                at, datetime.fromisoformat(candidate["expires_at"]), successor, fill is not None and fill <= at)
            if state == "LIVE_STATE_MISMATCH":
                state = _active_state(old, at)
            invalid[state] += 1
        if (candidate and candidate["decision"] in {"WATCH", "BUY", "SHORT"}
                and key not in filled and trace.get("decision_timestamp")):
            at = datetime.fromisoformat(trace["decision_timestamp"])
            if datetime.fromisoformat(candidate["available_at"]) <= at:
                rejected[key] = min(rejected.get(key, at), at)
    episodes = []
    for key in sorted(rejected):
        candidate = published[key]
        successor = _supersession(candidate, published.values())
        expires = datetime.fromisoformat(candidate["expires_at"])
        episodes.append({**candidate, "expires_at": min(expires, successor or expires).isoformat(),
                         "rejected_at": rejected[key].isoformat()})
    return episodes, dict(actions), dict(trace_counts), dict(invalid)


def _active_state(previous, at):
    signal_result = (previous or {}).get("signal") or {}
    reasons = (signal_result.get("signal") or {}).get("reasons") or ()
    if "AI_PLAN_ENTRY_CUTOFF" in reasons:
        return "ENTRY_CUTOFF_REACHED"
    trace = (previous or {}).get("decision_trace") or {}
    bar = (signal_result.get("provenance") or {}).get("data_timestamp")
    if trace.get("rejection_code") == "MIN_NET_REWARD_RISK_NOT_MET" and bar:
        if at >= datetime.fromisoformat(bar) + 2 * STEP:
            return "WORKFLOW_DEFECT_REEVALUATION_BLOCKED"
        return "AWAITING_NEW_COMPLETED_BAR"
    return "UNCLASSIFIED_ACTIVE_STATE_MISMATCH"


def _supersession(candidate, published):
    return min((datetime.fromisoformat(row["available_at"]) for row in published
                if row["instrument_id"] == candidate["instrument_id"]
                and row["decision"] in {"WATCH", "SELL"}
                and datetime.fromisoformat(row["research_at"]) > datetime.fromisoformat(candidate["research_at"])),
               default=None)


def local_proposals(traces, exits):
    """Map validated cycle and protective decisions to read-only local proposals."""
    results = {}
    for trace in traces:
        signal = trace.get("signal_result") or {}
        side = {"BUY": "BUY", "SHORT_SELL": "SELL"}.get(signal.get("intent"), signal.get("side"))
        accepted = trace.get("final_status") in {"FILLED", "SUBMITTED"}
        reason = trace.get("rejection_code") or trace.get("reason")
        action = side if accepted and side in {"BUY", "SELL"} else (
            "HOLD" if reason in {"AI_WATCH_WAITING_FOR_TRIGGER", "AI_WATCH_VOLUME_UNCONFIRMED",
                                 *WATCH_DATA_REASONS} else "NO_TRADE")
        results[trace["candidate_id"]] = {
            "action": action, "basis": "ENTRY_EVALUATION", "reason": reason,
            "at": trace.get("decision_timestamp"), "order_status": trace.get("final_status")}
    for row in exits:
        if row.get("status") == "MONITORED" or row.get("trigger_reason"):
            results[row["instrument_id"]] = {
                "action": "BUY" if row.get("trigger_reason") and row.get("side") == "BUY" else
                          "SELL" if row.get("trigger_reason") and row.get("side") == "SELL" else "HOLD",
                "basis": "POSITION_PROTECTION", "reason": row.get("trigger_reason"),
                "order_status": row.get("status")}
    return results
