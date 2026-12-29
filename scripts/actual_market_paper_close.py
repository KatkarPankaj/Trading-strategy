"""Write versioned private closing evidence from an actual-market paper ledger."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import monotonic
from zoneinfo import ZoneInfo


PROFILES = {
    "IN": ("outputs/india-upstox-paper", "paper.db", "IN_REAL_MARKET_UPSTOX",
           "Asia/Kolkata", time(15, 30)),
    "US": ("outputs/us-real-market-paper", "twelvedata-paper.db", "US_REAL_MARKET_TWELVEDATA",
           "America/New_York", time(16)),
}


def collect(market, session=None, *, ai_led=False, watch_root=None, shadow=None, close_at=None,
            query_timeout=None):
    folder, filename, scope, timezone, close = PROFILES[market]
    if ai_led:
        folder, filename, scope = f"outputs/{'india' if market == 'IN' else 'us'}-ai-led-paper", "paper.db", (
            scope + "_AI_LED")
    if watch_root is not None:
        if market != "IN":
            raise ValueError("India Watch scope required")
        folder, filename = watch_root.parent, watch_root.name
        scope = "IN_REAL_MARKET_UPSTOX_AI_LED_DIRECT_EXPERIMENT_WATCH_V2"
        ai_led = True
    zone = ZoneInfo(timezone)
    now = datetime.now(zone)
    day = session or (now.date() if now.time() >= close else now.date() - timedelta(days=1))
    if day.weekday() >= 5:
        return {"status": "WEEKEND", "session": str(day)}
    deadline = close_at or datetime.combine(day, close, zone)
    if day > now.date() or now < deadline:
        raise ValueError("Session has not closed")
    lower = datetime.combine(day, time.min, zone).astimezone(UTC).isoformat()
    upper = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC).isoformat()
    root = Path(folder)
    with closing(sqlite3.connect((root / filename).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if query_timeout is not None:
            deadline = monotonic() + query_timeout
            db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        db.execute("BEGIN")
        record = db.execute("SELECT payload FROM audit_log WHERE action='PAPER_WORKER_BOUND' ORDER BY seq LIMIT 1").fetchone()
        if record is None or json.loads(record[0]).get("data_scope") != scope:
            raise ValueError("Unexpected actual-market ledger binding")
        trades = [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM paper_outcomes WHERE closed_at>=? AND closed_at<? "
            "ORDER BY closed_at,outcome_id", (lower, upper))]
        decisions = db.execute(
            "SELECT strategy_name,status,reason,COUNT(*) FROM generated_strategy_signals "
            "WHERE evaluation_as_of>=? AND evaluation_as_of<? GROUP BY strategy_name,status,reason "
            "ORDER BY strategy_name,status,reason", (lower, upper)).fetchall()
        research = db.execute(
            "SELECT run_id,status FROM autonomous_research_runs WHERE as_of>=? AND as_of<? ORDER BY as_of,run_id",
            (lower, upper)).fetchall()
        plan_counts = Counter()
        no_trade_reasons = Counter()
        plan_rejections = Counter()
        if ai_led:
            plans = {}
            for payload, in db.execute(
                "SELECT payload FROM autonomous_research_runs WHERE as_of>=? AND as_of<?",
                (lower, upper)):
                shortlist = json.loads(payload).get("shortlist") or {}
                no_trade_reasons.update(shortlist.get("ai_no_trade_reasons", ()))
                for item in shortlist.get("rejected_candidates", ()):
                    plan_rejections.update(item.get("reasons", ()))
                for item in shortlist.get("candidates", ()):
                    if item.get("plan") and item.get("research_at"):
                        plans[item["instrument_id"], item["research_at"]] = item
            entry_fills = [trade["fill_ids"][0] for trade in trades if trade.get("fill_ids")]
            closed_entries = {row[0] for fill_id in entry_fills for row in db.execute(
                "SELECT client_order_id FROM fills WHERE fill_id=?", (fill_id,))}
            latest = {}
            for payload, in db.execute(
                "SELECT c.payload FROM autonomous_paper_cycle_candidates c "
                "JOIN autonomous_paper_cycles r USING(run_id) "
                "WHERE r.as_of>=? AND r.as_of<? ORDER BY c.updated_at", (lower, upper)):
                row = json.loads(payload)
                trace = row.get("decision_trace") or {}
                plan = row.get("ai_shortlist") or {}
                if plan.get("plan") and isinstance(plan.get("research_at"), str):
                    key = plan.get("instrument_id"), plan["research_at"]
                    latest[key] = trace
            for key, plan in plans.items():
                trace = latest.get(key, {})
                state = trace.get("final_status")
                order_id = trace.get("client_order_id")
                if order_id in closed_entries:
                    plan_counts["CLOSED"] += 1
                elif order_id:
                    order = db.execute("SELECT status,filled_quantity FROM orders WHERE client_order_id=?",
                                       (order_id,)).fetchone()
                    plan_counts["EXECUTED" if order and order[1] else
                                order[0] if order else "ORDER_UNVERIFIED"] += 1
                elif trace.get("rejection_code") in {"AI_PLAN_EXPIRED", "AI_SHORTLIST_EXPIRED"}:
                    plan_counts["EXPIRED"] += 1
                elif state in {"REJECTED", "FAILED"}:
                    plan_counts[state] += 1
                else:
                    expiry = datetime.fromisoformat(plan["expires_at"])
                    plan_counts["MISSED_OR_UNTRIGGERED" if expiry <= now else "WAITING"] += 1
                if trace.get("rejection_code") and state != "FILLED":
                    plan_rejections[trace["rejection_code"]] += 1
    evidence = {
        "schema": 1, "market": market, "session": str(day), "scope": scope,
        "status": "OBSERVED" if trades or decisions or research else "NO_SESSION_EVIDENCE",
        "external_ai_permitted": False, "outcome_ids": [trade["outcome_id"] for trade in trades],
        "closed_trades": len(trades), "gross_pnl": round(sum(row["gross_pnl"] for row in trades), 2),
        "fees": round(sum(row["fees"] for row in trades), 2), "net_pnl": round(sum(row["net_pnl"] for row in trades), 2),
        "strategy_decision_counts": decisions, "research_runs": research, "plan_status_counts": dict(plan_counts),
        "wins": sum(row["net_pnl"] > 0 for row in trades),
        "losses": sum(row["net_pnl"] < 0 for row in trades),
        "exit_reasons": dict(Counter(reason for trade in trades for reason in trade.get("exit_reasons", ()))),
        "ai_no_trade_reason_counts": dict(no_trade_reasons), "plan_rejection_counts": dict(plan_rejections),
    }
    if shadow is not None:
        from scripts.india_reviewer_audit import metrics

        performance = {}
        for strategy in sorted({trade.get("strategy_id") or "UNATTRIBUTED" for trade in trades}):
            stats = metrics([trade for trade in trades if (trade.get("strategy_id") or "UNATTRIBUTED") == strategy])
            stats["win_rate"] = stats["winners"] / stats["closed_trades"] if stats["closed_trades"] else None
            performance[strategy] = stats
        evidence["strategy_performance"] = performance
        evidence["local_learning"] = shadow
    digest = sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()[:16]
    report = {**evidence, "version": f"actual-close-v1-{digest}"}
    directory = root / "closing-evidence"
    directory.mkdir(exist_ok=True)
    path = directory / f"{day}-{report['version']}.json"
    if not path.exists():
        if watch_root is not None:
            from scripts.india_trade_shadow_replay import write_report
            write_report(path, report)
        else:
            try:
                with path.open("x", encoding="utf-8") as stream:
                    json.dump(report, stream, indent=2)
            except FileExistsError:
                pass
    return report


def scheduled_close(store, database, provider, instruments, session, close_at, **options):
    """Only exchange a small request/receipt with the independent scheduled process."""
    day = close_at.date().isoformat()
    folder = database.parent / "closing-evidence"
    folder.mkdir(exist_ok=True)
    for path in sorted(folder.glob(f"{day}-actual-close-v1-*.json")):
        report = json.loads(path.read_text(encoding="utf8"))
        if (report.get("scope") == "IN_REAL_MARKET_UPSTOX_AI_LED_DIRECT_EXPERIMENT_WATCH_V2"
                and report.get("session") == day and report.get("local_learning")):
            return report
    requests = database.parent / "close-requests"
    requests.mkdir(exist_ok=True)
    request = requests / f"{day}.json"
    if not request.exists():
        draft = request.with_suffix(".tmp")
        draft.write_text(json.dumps(dict(session=day, close_at=close_at.isoformat(), options=options,
                                         entry_cutoff=session.entry_cutoff.isoformat())), encoding="utf8")
        draft.replace(request)
    return {"session": day, "status": "AWAITING_SCHEDULED_CLOSE"}


def india_watch_close(store, database, provider, instruments, session, close_at, *,
                      flatten_minutes, slippage, reward_risk, stress_bps, budget, fallback_rr,
                      query_timeout=None):
    from scripts.india_reviewer_audit import metrics
    from stockmarket.core.ai.india_watch_replay import compare, configurations, read_episodes, replay
    from stockmarket.core.data.provider import DataProviderError
    from stockmarket.core.strategies.orb_vwap import OrbVwapConfig

    directory = database.parent / "closing-evidence"
    day = close_at.date()
    paths = sorted(directory.glob("*-actual-close-v1-*.json"))
    history = {}
    for path in paths:
        recorded = json.loads(path.read_text(encoding="utf-8"))
        if recorded.get("scope") != "IN_REAL_MARKET_UPSTOX_AI_LED_DIRECT_EXPERIMENT_WATCH_V2":
            continue
        if recorded.get("local_learning") and recorded["session"] <= str(day):
            history[recorded["session"]] = recorded
    if str(day) in history:
        return history[str(day)]
    binding = store.audit.latest(("PAPER_WORKER_BOUND",))
    if not binding or json.loads(binding["payload"]).get("data_scope") != "IN_REAL_MARKET_UPSTOX_AI_LED_DIRECT_EXPERIMENT_WATCH_V2":
        raise ValueError("Unexpected India Watch ledger binding")
    start = datetime.combine(day, session.market_open, close_at.tzinfo)
    flatten = close_at - timedelta(minutes=flatten_minutes)
    episodes, ai, rejections, invalid = read_episodes(store, start.astimezone(UTC), close_at.astimezone(UTC))
    configurations_by_name = configurations(OrbVwapConfig().volume_spike_threshold, reward_risk, slippage)
    rows = {name: [] for name in configurations_by_name}
    candles = {}
    for episode in episodes:
        iid = episode["instrument_id"]
        instrument = instruments.get(iid)
        if iid not in candles:
            try:
                candles[iid] = provider.get_ohlcv(instrument, "5m", start, flatten) if instrument else None
            except DataProviderError:
                candles[iid] = None
        if candles[iid] is None:
            for results in rows.values():
                results.append({"status": "CANDLES_UNAVAILABLE"})
            continue
        for name, config in configurations_by_name.items():
            rows[name].append(replay(episode, candles[iid], session, flatten, config, budget=budget,
                                     lot=instrument.lot_size, stress_bps=stress_bps, fallback_rr=fallback_rr))
    comparisons = {name: compare(results, metrics) for name, results in rows.items()}
    findings = []
    reference = comparisons["reference"]
    config_values = {name: list(value) for name, value in configurations_by_name.items()}
    assumptions = {"configurations": config_values, "budget": budget, "stop_stress_bps": stress_bps,
                   "fallback_rr": fallback_rr, "flatten_minutes": flatten_minutes}
    for name, stats in comparisons.items():
        if name == "reference":
            continue
        pairs = [(stats, reference)]
        for past in history.values():
            prior = past["local_learning"]
            if prior.get("assumptions") == assumptions:
                pairs.append((prior["comparisons"][name], prior["comparisons"]["reference"]))
        pairs = [(alt, base) for alt, base in pairs if min(alt["closed_trades"], base["closed_trades"]) > 0]
        if (len(pairs) >= 3 and sum(min(alt["closed_trades"], base["closed_trades"]) for alt, base in pairs) >= 30
                and sum(alt["net_inr"] for alt, _ in pairs) > 0
                and sum(alt["net_inr"] > base["net_inr"] for alt, base in pairs) > len(pairs) / 2):
            findings.append({"configuration": name, "sessions": len(pairs), "advice": "HELD_OUT_REVIEW"})
    return collect("IN", day, watch_root=database, close_at=close_at, query_timeout=query_timeout, shadow={
        "evidence": "OBSERVED_UPSTOX_CANDLES_MODELED_FILLS_INDEPENDENT_EPISODES",
        "strategy": "AI_WATCH", "scope": "AFTER_COST_SHADOW_REPLAY",
        "assumptions": assumptions, "comparisons": comparisons,
        "ai_decisions": ai, "rejection_counts": rejections, "invalid_opportunity_states": invalid,
        "findings": findings, "recommendation": "REVIEW_SHADOW_FINDINGS" if findings else "RETAIN_VALIDATE_MORE",
    })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=PROFILES)
    parser.add_argument("--session", type=date.fromisoformat)
    parser.add_argument("--ai-led", action="store_true")
    args = parser.parse_args()
    result = collect(args.market, args.session, ai_led=args.ai_led)
    print(json.dumps({key: result[key] for key in ("status", "session", "version") if key in result}))
