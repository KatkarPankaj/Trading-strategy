"""Review paper setups with the existing AI provider without writing to the paper ledger."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import json
from math import isclose
import os
from pathlib import Path
import sqlite3
from statistics import median
from time import sleep
from zoneinfo import ZoneInfo

from stockmarket.api.bootstrap import _research_from_env, instrument_from_row
from stockmarket.core.ai.schemas import TradeLearningSchema, TradeReviewSchema
from stockmarket.core.ai.trade_review import as_time, risk_screen, wait_deadline, wait_transition
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.data.provider import DataQualityError
from stockmarket.core.data.quality import completed_intraday_bars
from stockmarket.core.market_profiles import default_research_sessions
from stockmarket.core.markets import default_markets
from stockmarket.core.regime import MarketRegimeEvaluator, RegimeUnavailable
from scripts.kite_login import load_login_environment

IST = ZoneInfo("Asia/Kolkata")
NEW_YORK = ZoneInfo("America/New_York")
DAY_LIMIT = 25
INTENTS = {"BUY", "SHORT_SELL"}


def now() -> datetime:
    return datetime.now(timezone.utc)


def open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ValueError("paper ledger does not exist")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def cases(db: sqlite3.Connection, day: date, after: datetime | None, *, market="IN") -> list[dict]:
    start = datetime.combine(day, time(), NEW_YORK if market == "US" else IST).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    rows = db.execute(
        """SELECT payload, updated_at FROM autonomous_paper_cycle_candidates
           WHERE updated_at >= ? AND updated_at < ?
             AND json_extract(payload, '$.signal.signal.intent') IN ('BUY', 'SHORT_SELL')
           ORDER BY updated_at""",
        (max(start, after).isoformat() if after else start.isoformat(), end.isoformat()))
    result = []
    for row in rows:
        case = json.loads(row["payload"])
        signal = case.get("signal") or {}
        provenance = signal.get("provenance") or {}
        risk = case.get("risk") or {}
        if case.get("stage") == "ORDER_SUBMISSION" and risk.get("status") != "RISK_APPROVED":
            continue
        if provenance.get("market") == market and provenance.get("provider") == "mock" and risk.get("evaluation_id"):
            case["recorded_at"] = row["updated_at"]
            result.append(case)
    return result


def candle_features(instruments, instrument_id: str, as_of: datetime, expected_bar: datetime,
                    *, market="IN") -> dict:
    us = market == "US"
    zone = NEW_YORK if us else IST
    provider = MockProvider(instruments, synthetic_india=not us, synthetic_us=us, clock=lambda: as_of)
    step = timedelta(minutes=5)
    regime_evaluator = MarketRegimeEvaluator()
    start = expected_bar - max(20, regime_evaluator.config.lookback_bars) * step
    instrument = instruments[instrument_id]

    def completed(item, since):
        raw = provider.get_ohlcv(item, "5m", since, as_of)
        return completed_intraday_bars(raw, "5m", as_of)

    bars = completed(instrument, start)
    if len(bars) < 5 or bars.index[-1].to_pydatetime() != expected_bar:
        raise ValueError("completed bars could not be reconstructed at the original cutoff")
    session = bars[bars.index.tz_convert(zone).date == as_of.astimezone(zone).date()]
    if len(session) < 5:
        raise ValueError("insufficient completed session history")
    latest = session.iloc[-1]
    short_window = session.tail(4)
    prior_volume = session.volume.iloc[:-1].tail(20).median()
    stock_return = float(session.close.iloc[-1] / session.close.iloc[-4] - 1)
    peer_returns = []
    for iid, peer in instruments.items():
        if iid == instrument_id:
            continue
        peer_bars = completed(peer, expected_bar - 3 * step)
        if len(peer_bars) == 4 and peer_bars.index.equals(short_window.index):
            peer_returns.append(float(peer_bars.close.iloc[-1] / peer_bars.close.iloc[0] - 1))
    benchmark = median(peer_returns) if peer_returns else None
    try:
        regime = regime_evaluator.evaluate(instrument, bars, as_of=as_of).label.value
    except (DataQualityError, RegimeUnavailable):
        regime = "UNKNOWN"
    return {
        "recent_completed_ohlcv": short_window.to_numpy().tolist(),
        "latest_close": float(latest.close),
        "momentum_15m_pct": 100 * stock_return,
        "last_volume_vs_prior_median": float(latest.volume / prior_volume) if prior_volume > 0 else None,
        "recent_median_bar_range_pct": float((100 * (session.high - session.low) / session.close).tail(10).median()),
        "causal_stock_regime": regime,
        "relative_to_synthetic_universe_median_pct": 100 * (stock_return - benchmark) if benchmark is not None else None,
        "synthetic_benchmark_peers": len(peer_returns),
        "observed_session_high": float(session.high.max()),
        "observed_session_low": float(session.low.min()),
        "minutes_until_entry_cutoff": round((datetime.combine(
            as_of.astimezone(zone).date(), time(15, 30) if us else time(15), zone) - as_of).total_seconds() / 60, 1),
    }


def review_case(analyst, instruments: dict, case: dict, *, prospective: bool, market="IN") -> dict:
    generation = case["signal"]
    signal, provenance, risk = generation["signal"], generation["provenance"], case["risk"]
    proposal = risk.get("trade_proposal") or {}
    generation_id = generation["generation_id"]
    instrument_id = case["instrument_id"]
    decision_at = as_time(case["recorded_at"])
    as_of = as_time(provenance["evaluation_as_of"])
    bar = as_time(provenance["data_timestamp"])
    record = {
        "instrument_id": instrument_id,
        "generation_id": generation_id,
        "risk_evaluation_id": risk["evaluation_id"],
        "decision_at": decision_at.isoformat(),
        "input_cutoff": as_of.isoformat(),
        "measurement": "PROSPECTIVE_SHADOW" if prospective else "RETROSPECTIVE_SHADOW",
        "risk_status": risk.get("status"),
        "bar_at": bar.isoformat(),
        "expires_at": wait_deadline(decision_at).isoformat(),
    }
    if not (bar + timedelta(minutes=5) <= as_of <= as_time(generation["generated_at"]) <= decision_at):
        return {**record, "status": "EVIDENCE_TIME_INVALID"}
    try:
        features = (candle_features(instruments, instrument_id, as_of, bar, market=market) if market == "US"
                    else candle_features(instruments, instrument_id, as_of, bar))
    except (KeyError, ValueError):
        return {**record, "status": "MARKET_CONTEXT_UNAVAILABLE"}
    # Hide the symbol, absolute date, order status and all realized outcomes from the prompt.
    entry = proposal.get("entry_price", signal["entry_price"])
    target = proposal.get("target_price", signal["take_profit"])
    stop = proposal.get("stop_price", signal["stop_loss"])
    logged_close = provenance.get("evaluation_price")
    if (not isinstance(logged_close, (int, float))
            or not isclose(features["latest_close"], logged_close, rel_tol=0, abs_tol=1e-8)):
        return {**record, "status": "FEED_RECONSTRUCTION_MISMATCH"}
    if not all(isinstance(level, (int, float)) and level > 0 for level in (entry, target, stop)):
        return {**record, "status": "INCOMPLETE_SETUP"}
    setup = {
        "scope": f"synthetic {market} equity, fixed continuous feed; advisory only",
        "ohlcv_columns": ["open", "high", "low", "close", "volume"],
        "direction": signal["intent"],
        "strategy": signal["strategy"],
        "strategy_reasons": signal.get("reasons"),
        "stock_regime": signal.get("regime"),
        "entry": entry, "target": target, "stop": stop,
        "distance_from_observed_close_to_target": (
            (target - features["latest_close"]) * (1 if signal["intent"] == "BUY" else -1)),
        "estimated_round_trip": (risk.get("provenance") or {}).get("expected_round_trip_after_costs"),
        "market_context": features,
    }
    from stockmarket.core.ai.market_audit_learning import GUIDANCE, audit_learning_receipt

    receipt = audit_learning_receipt(decision_at)
    learning_ids = receipt["ids"] if receipt else []
    record["audit_learning_ids"] = learning_ids
    record["audit_learning_receipt"] = receipt
    if learning_ids:
        setup["advisory_process_checks"] = [GUIDANCE[key] for key in learning_ids]
    result = analyst.analyze("trade_review", json.dumps(setup, separators=(",", ":"), allow_nan=False))
    record.update(review_available_at=now().isoformat(), prompt_hash=result.prompt_hash,
                  response_hash=result.response_hash, provider=result.provider,
                  setup={"strategy": signal["strategy"], "intent": signal["intent"],
                         "entry": entry, "target": target, "stop": stop})
    if not result.ok or not isinstance(result.output, TradeReviewSchema):
        return {**record, "status": "UNAVAILABLE", "error": (result.error or "INVALID_OUTPUT").split(":")[0]}
    return {
        **record, "status": "REVIEWED", "recommendation": result.output.model_dump(mode="json"),
        "risk_screen": risk_screen(result.output, instruments[instrument_id], risk,
                                   generation_id=generation_id, decision_at=decision_at),
    }


def discover_batch(analyst, instruments, batch, observed_at, *, market="IN"):
    """Ask for independent hypotheses before selecting a deterministic setup."""
    from stockmarket.core.ai.schemas import ShadowDiscoverySchema

    ready, expiry, ranked = batch
    us = market == "US"
    provider = MockProvider(instruments, synthetic_india=not us, synthetic_us=us, clock=lambda: observed_at)
    inputs = {}
    for iid, _ in ranked[:8]:
        raw = provider.get_ohlcv(instruments[iid], "5m", observed_at - timedelta(hours=2), observed_at)
        bars = completed_intraday_bars(raw, "5m", observed_at).tail(12)
        if len(bars) < 5 or not timedelta(minutes=5) <= observed_at - bars.index[-1] < timedelta(minutes=10):
            continue
        inputs[iid] = {"completed_ohlcv": [
            [at.isoformat(), *[float(row[column]) for column in ("open", "high", "low", "close", "volume")]]
            for at, row in bars.iterrows()
        ]}
    record = {"measurement": "PROSPECTIVE_SYNTHETIC_DISCOVERY", "batch_ready_at": ready.isoformat(),
              "observed_at": observed_at.isoformat(), "expires_at": expiry.isoformat(),
              "market": market, "opportunities": []}
    if not inputs:
        return dict(record, status="DATA_UNAVAILABLE")
    result = analyst.analyze("shadow_opportunity_discovery", json.dumps({
        "synthetic_only": True, "market": market, "universe": inputs,
        "currency": "USD" if us else "INR", "reference_notional": 5000 if us else 25_000,
        "friction": ("5 bps each side including spread and adverse slippage, zero commission, "
                     "SEC and FINRA sell-side charges" if us else
                     "20 bps each side plus same-session CNC brokerage, taxes and exchange fees"),
    }, allow_nan=False))
    available = now()
    record.update(available_at=available.isoformat(), prompt_hash=result.prompt_hash,
                  response_hash=result.response_hash)
    if not result.ok or not isinstance(result.output, ShadowDiscoverySchema):
        return dict(record, status="UNAVAILABLE")
    if available >= expiry:
        return dict(record, status="EXPIRED_BEFORE_RESPONSE")
    return dict(record, status="REVIEWED", opportunities=[
        item.model_dump(mode="json") for item in result.output.opportunities
        if item.instrument_id in inputs and (item.strategy == "orb_vwap" or
            item.strategy.startswith("us_" if us else "india_"))
        and (item.expected_net_usd is not None if us else item.expected_net_inr is not None)
    ])


def review_discovery_setups(analyst, instruments, discoveries, seen, output, budget, *, market="IN", session=None):
    """Review deterministic previews derived from discovery, independent of the order ledger."""
    from scripts.india_trade_shadow_replay import viable_shadow_signals

    if not budget:
        return 0
    count = 0
    for discovery in reversed(discoveries):
        at = now()
        if count >= budget or discovery["status"] != "REVIEWED":
            continue
        if not as_time(discovery["available_at"]) <= at < as_time(discovery["expires_at"]):
            continue
        us = market == "US"
        provider = MockProvider(instruments, synthetic_india=not us, synthetic_us=us, clock=lambda: at)
        for option in discovery["opportunities"]:
            if count >= budget:
                break
            iid = option["instrument_id"]
            raw = provider.get_ohlcv(instruments[iid], "5m", at - timedelta(days=1), at)
            bars = completed_intraday_bars(raw, "5m", at)
            options = {"session": session} if us else {}
            for signal, economics in viable_shadow_signals(instruments[iid], bars, at, **options):
                if signal.strategy != option["strategy"] or signal.intent.value != option["direction"]:
                    continue
                expiry = min(as_time(discovery["expires_at"]), signal.timestamp + timedelta(minutes=10))
                key = (discovery["batch_ready_at"], iid, signal.strategy, signal.intent.value,
                       signal.timestamp.isoformat())
                requested = now()
                if key in seen or not signal.timestamp + timedelta(minutes=5) <= requested < expiry:
                    continue
                bracket = {"entry": signal.entry_price, "target": signal.take_profit, "stop": signal.stop_loss}
                context = {
                    "scope": "synthetic AI-led shadow only; no order exists",
                    "direction": signal.intent.value, "strategy": signal.strategy,
                    **bracket, "strategy_reasons": signal.reasons, "hypothesis": option,
                    "estimated_round_trip": economics,
                    "completed_recent_bars": bars.tail(6).to_dict(orient="records"),
                }
                result = analyst.analyze("trade_review", json.dumps(context, default=float, allow_nan=False))
                available = now()
                decision = result.output if result.ok and isinstance(result.output, TradeReviewSchema) else None
                label = decision.recommendation if decision else "UNAVAILABLE"
                if available >= expiry:
                    label = "EXPIRED"
                elif label == "APPROVE" and any(
                    not isclose(getattr(decision, level), price, rel_tol=0, abs_tol=1e-8)
                    for level, price in bracket.items()
                ):
                    label = "BRACKET_MISMATCH"
                record = {
                    "measurement": "PROSPECTIVE_DISCOVERY_SETUP_REVIEW", "key": key,
                    "requested_at": requested.isoformat(), "available_at": available.isoformat(),
                    "expires_at": expiry.isoformat(), "decision": label, "setup": bracket,
                    "model_decision": decision.recommendation if decision else None,
                }
                with output.open("a", encoding="utf-8") as archive:
                    archive.write(json.dumps(record) + "\n")
                seen.add(key)
                count += 1
                break
    return count


def learning_report(db: sqlite3.Connection, analyst, day: date, reviews: list[dict], comparison=None,
                    *, market="IN") -> dict:
    indexed = {(r["generation_id"], r["risk_evaluation_id"]): r for r in reviews}
    labels, rejected, completed = Counter(), Counter(), []
    orders = {}
    for row in cases(db, day, None, market=market):
        risk, signal = row["risk"], row["signal"]
        review = indexed.get((signal["generation_id"], risk["evaluation_id"]))
        if review:
            label = (review.get("recommendation") or {}).get("recommendation", review["status"])
            labels[label] += 1
            oid = (row.get("order") or {}).get("client_order_id")
            if oid:
                orders[oid] = label
        if row["status"] in {"RISK_REJECTED", "EXECUTION_REJECTED", "ORDER_REJECTED"}:
            code = (row.get("rejection_code") or risk.get("rejection_reason") or row["status"])
            rejected[str(code).split(":")[0]] += 1
    for item in db.execute(
        """SELECT o.payload,f.client_order_id FROM paper_outcomes o
           LEFT JOIN fills f ON f.fill_id = json_extract(o.payload, '$.fill_ids[0]')"""):
        t = json.loads(item["payload"])
        if (market == "IN" or t.get("market") == market) and as_time(t["closed_at"]).astimezone(
                NEW_YORK if market == "US" else IST).date() == day:
            completed.append({"strategy": (t.get("attribution") or {}).get("strategy_id"),
                              "net": t["net_pnl"], "exit": t["exit_reasons"],
                              "fees": round(t["fees"], 2), "slippage": round(t.get("slippage", 0), 2),
                              "shadow_label": orders.get(item["client_order_id"], "UNREVIEWED")})
    facts = {"scope": "synthetic paper only, descriptive review after baseline orders",
             "completed": completed, "review_counts": dict(labels),
             "rejection_reason_counts": dict(rejected.most_common(12)),
             "causal_incremental_pnl": None}
    def completed_stats(rows):
        return {"sample_size": len(rows), "wins": sum(t["net"] > 0 for t in rows),
                "net": round(sum(t["net"] for t in rows), 2),
                "fees": round(sum(t["fees"] for t in rows), 2)}
    evidence = {"completed": completed_stats(completed),
                "rejected": {"sample_size": sum(rejected.values()), "reasons": facts["rejection_reason_counts"]},
                "shadow_reviews": {"sample_size": sum(labels.values()), "labels": dict(labels)}}
    for strategy in sorted({t["strategy"] or "unattributed" for t in completed}):
        evidence[f"strategy_{strategy}"] = completed_stats(
            [t for t in completed if (t["strategy"] or "unattributed") == strategy])
    for arm in ("strategy_led_discovery_control", "ai_led_discovery"):
        executions = (comparison or {}).get("portfolios", {}).get(arm, {}).get("executions", [])
        outcomes = [{"net": row["net"], "reason": row["exit_reason"]} for row in executions]
        facts[arm] = outcomes
        for cohort, rows in (("wins", [row for row in outcomes if row["net"] > 0]),
                             ("non_wins", [row for row in outcomes if row["net"] <= 0])):
            evidence[f"{arm}_{cohort}"] = {"sample_size": len(rows),
                                          "net": round(sum(row["net"] for row in rows), 2)}
    result = analyst.analyze("trade_learning", json.dumps({
        "scope": facts["scope"], "evidence": evidence,
    }, separators=(",", ":")))
    note = result.output
    grounded = isinstance(note, TradeLearningSchema) and all(
        item.evidence_id in evidence and item.sample_size == evidence[item.evidence_id]["sample_size"]
        and not any(ch.isdigit() for ch in item.finding) for item in note.findings
    ) and all(not any(ch.isdigit() for ch in limit) for limit in note.evidence_limits)
    return {"facts": facts, "evidence": evidence,
            "recommendation": note.model_dump(mode="json") if grounded else None,
            "provider": result.provider, "prompt_hash": result.prompt_hash,
            "status": "REVIEWED" if grounded else "UNGROUNDED_OUTPUT" if result.ok else "UNAVAILABLE"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("output", type=Path, help="separate JSON Lines review archive")
    parser.add_argument("--env-file", type=Path, help="existing AI provider configuration")
    parser.add_argument("--session", type=date.fromisoformat, required=True)
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--watch", action="store_true", help="read new decisions during the specified session")
    parser.add_argument("--comparison", type=Path, help="write the shadow comparisons at the close")
    parser.add_argument("--discover", action="store_true", help="run bounded synthetic opportunity discovery")
    parser.add_argument("--market", choices=("IN", "US"), default="IN")
    parser.add_argument("--audit-dir", type=Path, help="write half-hour synthetic market opportunity reports")
    parser.add_argument("--check", action="store_true", help="verify startup inputs without running the observer")
    args = parser.parse_args()
    if not 1 <= args.limit <= DAY_LIMIT or not args.output.name.endswith(".jsonl"):
        parser.error("choose a JSON Lines output and a limit between 1 and 25")
    if args.ledger.resolve() == args.output.resolve():
        parser.error("the shadow archive must be separate from the paper ledger")
    if args.comparison and args.comparison.resolve() in {args.ledger.resolve(), args.output.resolve()}:
        parser.error("the comparison must be separate from both input files")
    env = load_login_environment(args.env_file)
    registry = default_markets()
    market = args.market
    us = market == "US"
    zone = NEW_YORK if us else IST
    if us:
        from scripts.india_trade_shadow_replay import shadow_market_session

        if not registry.is_regular_session("US", datetime.combine(args.session, time(10), zone)):
            raise SystemExit("US session is unavailable on the covered exchange calendar")
        with closing(open_readonly(args.ledger)) as db:
            bound = db.execute("SELECT payload FROM audit_log WHERE action='PAPER_WORKER_BOUND' "
                               "ORDER BY seq DESC LIMIT 1").fetchone()
            if not bound or json.loads(bound[0]).get("data_scope") != "US_SYNTHETIC":
                raise SystemExit("US shadow observer requires the existing synthetic-bound ledger")
        session = shadow_market_session(args.session, market)
    else:
        session = None
    analyst, _, errors = _research_from_env(
        env, registry, (market,), default_sessions=default_research_sessions(registry))
    if analyst is None or errors:
        raise SystemExit("Existing AI provider configuration could not be loaded")
    if args.check:
        with closing(open_readonly(args.ledger)) as ledger:
            ledger.execute("SELECT 1 FROM autonomous_paper_cycle_candidates LIMIT 1").fetchone()
        print("Shadow startup configuration and read-only ledger verified.")
        return
    reviews = ([json.loads(line) for line in args.output.read_text(encoding="utf-8").splitlines()]
               if args.output.exists() else [])
    if any(as_time(item["decision_at"]).astimezone(zone).date() != args.session for item in reviews):
        raise SystemExit("The review archive belongs to another session")
    seen = {(r["generation_id"], r["risk_evaluation_id"]) for r in reviews}
    terminal = {r["generation_id"] for r in reviews
                if (r.get("recommendation") or {}).get("recommendation") in {"APPROVE", "REJECT"}}
    state_path = args.output.with_suffix(".lifecycle.jsonl")
    discovery_path = args.output.with_suffix(".discovery.jsonl")
    discoveries = [json.loads(line) for line in discovery_path.read_text(
        encoding="utf-8").splitlines()] if discovery_path.exists() else []
    discovery_seen = {row["batch_ready_at"] for row in discoveries}
    review_path = args.output.with_suffix(".discovery-review.jsonl")
    preview_seen = {tuple(json.loads(line)["key"]) for line in review_path.read_text(
        encoding="utf-8").splitlines()} if review_path.exists() else set()
    preview_budget = min(8, args.limit) if args.discover else 0
    next_discovery = now()
    next_preview = now()
    transitioned = ({json.loads(line)["generation_id"] for line in state_path.read_text(
        encoding="utf-8").splitlines()} if state_path.exists() else set())
    waiting = {r["instrument_id"]: r for r in reviews
               if r["generation_id"] not in transitioned and r.get("setup") and
               (r.get("recommendation") or {}).get("recommendation") == "WAIT"}

    def transition(record, state, at):
        with state_path.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"instrument_id": record["instrument_id"],
                                  "generation_id": record["generation_id"],
                                  "state": state, "at": at.isoformat()}) + "\n")

    start = datetime.combine(args.session, session.market_open if us else time(9, 15), zone)
    close = datetime.combine(args.session, session.market_close if us else time(15, 30), zone)
    next_audit = start + timedelta(minutes=30)
    watermark = max(now(), start.astimezone(timezone.utc)) if args.watch else None
    with closing(open_readonly(args.ledger)) as db:
        instruments = {row["instrument_id"]: instrument_from_row(dict(row))
                       for row in db.execute("SELECT * FROM instruments WHERE market=?", (market,))}
    if args.watch:
        if not instruments:
            raise SystemExit("Shadow instrument universe is empty")
        heartbeat = args.output.with_suffix(".heartbeat.json")
        staging = heartbeat.with_suffix(".tmp")
        staging.write_text(json.dumps({"session": args.session.isoformat(), "status": "READY",
                                      "at": now().isoformat(), "pid": os.getpid(),
                                      "mode": "SYNTHETIC_SHADOW", "market": market}), encoding="utf-8")
        staging.replace(heartbeat)
        while now() < start:
            sleep(2)

    def audit_window(cutoff):
        from scripts.india_trade_shadow_replay import compare_session, write_report

        try:
            report = compare_session(args.ledger, args.output, args.session, cutoff=cutoff,
                                     pair_only=True, market=market)
        except (DataQualityError, sqlite3.Error, ValueError) as exc:
            report = {"status": "UNAVAILABLE", "reason": type(exc).__name__}
        report.update(cutoff=cutoff.isoformat(), data_source="SYNTHETIC", market=market)
        args.audit_dir.mkdir(parents=True, exist_ok=True)
        write_report(args.audit_dir / f"audit-{cutoff:%Y-%m-%d-%H%M}.json", report)
        write_report(args.audit_dir / "latest.json", report)

    while (args.watch and now() < close) or (not args.watch and len(reviews) < args.limit):
        if args.watch:
            for iid, waiting_review in list(waiting.items()):
                current = now()
                if wait_transition(waiting_review, at=current) == "EXPIRED":
                    transition(waiting.pop(iid), "EXPIRED", current)
        with closing(open_readonly(args.ledger)) as db:
            scanned_at = now()
            review_limit = args.limit - preview_budget
            rows = cases(db, args.session, watermark, market=market) if len(reviews) < review_limit else []
        if args.watch:
            watermark = max(watermark, scanned_at - timedelta(seconds=5))
        rows.sort(key=lambda row: row["risk"].get("status") != "RISK_APPROVED")
        sampled = set()
        for row in rows:
            key = (row["signal"]["generation_id"], row["risk"]["evaluation_id"])
            bucket = (row["instrument_id"], row["risk"].get("status"))
            if key in seen or args.watch and key[0] in terminal \
                    or bucket in sampled and row["risk"].get("status") != "RISK_APPROVED":
                continue
            iid = row["instrument_id"]
            if args.watch and row["risk"].get("status") != "RISK_APPROVED":
                continue  # The prospective call budget belongs to executable setups.
            if args.watch and now() >= wait_deadline(as_time(row["recorded_at"])):
                continue
            if args.watch and iid in waiting:
                current = now()
                prior = waiting[iid]
                signal = row["signal"]["signal"]
                provenance = row["signal"]["provenance"]
                state = wait_transition(
                    prior, at=current, bar_at=as_time(provenance["data_timestamp"]),
                    price=provenance.get("evaluation_price"), intent=signal["intent"],
                    stop=prior["setup"]["stop"], target=prior["setup"]["target"])
                if state.startswith("WAITING_"):
                    continue
                transition(waiting.pop(iid), state, current)
                if state not in {"REASSESS", "EXPIRED"}:
                    seen.add(key)
                    continue
            observation = review_case(analyst, instruments, row, prospective=args.watch, market=market)
            with args.output.open("a", encoding="utf-8") as archive:
                archive.write(json.dumps(observation, ensure_ascii=False) + "\n")
            reviews.append(observation)
            seen.add(key)
            sampled.add(bucket)
            if args.watch and observation["status"] == "REVIEWED":
                current = now()
                if current >= as_time(observation["expires_at"]):
                    transition(observation, "EXPIRED_BEFORE_RESPONSE", current)
                elif observation["recommendation"]["recommendation"] == "WAIT":
                    waiting[iid] = observation
                else:
                    terminal.add(key[0])
                    transition(observation, observation["risk_screen"], current)
            if len(reviews) >= review_limit:
                break
        current = now()
        if (args.watch and args.discover and current >= next_discovery and len(discovery_seen) < 5
                and time(9, 45) <= current.astimezone(zone).time() < (
                    (datetime.combine(args.session, session.entry_cutoff) - timedelta(minutes=15)).time()
                    if us else time(14, 45))):
            from scripts.india_trade_shadow_replay import ledger_inputs

            next_discovery = current + timedelta(minutes=1)
            with closing(open_readonly(args.ledger)) as db:
                _, _, batches = ledger_inputs(db, args.session, market=market)
            batch = next((b for b in reversed(batches) if b[0] <= current < b[1]
                          and b[0].isoformat() not in discovery_seen), None)
            if batch:
                discovery = discover_batch(analyst, instruments, batch, current, market=market)
                with discovery_path.open("a", encoding="utf-8") as archive:
                    archive.write(json.dumps(discovery, ensure_ascii=False) + "\n")
                discovery_seen.add(discovery["batch_ready_at"])
                discoveries.append(discovery)
        if args.watch and preview_budget > len(preview_seen) and now() >= next_preview:
            next_preview = now() + timedelta(seconds=15)
            review_discovery_setups(analyst, instruments, discoveries, preview_seen, review_path,
                                    preview_budget - len(preview_seen), market=market, session=session)
        if args.watch and args.audit_dir and next_audit < close and now() >= next_audit:
            audit_window(next_audit)
            next_audit += timedelta(minutes=30)
        if not args.watch:
            break
        sleep(2)
    if args.watch:
        while now() < close:
            sleep(30)
        for prior in waiting.values():
            transition(prior, "EXPIRED", now())
        if args.audit_dir:
            audit_window(close)
    comparison = None
    if args.comparison:
        from scripts.india_trade_shadow_replay import compare_session, write_report

        comparison = compare_session(args.ledger, args.output, args.session, market=market)
        write_report(args.comparison, comparison)
    with closing(open_readonly(args.ledger)) as db:
        learning = learning_report(db, analyst, args.session, reviews, comparison, market=market)
    args.output.with_suffix(".learning.json").write_text(
        json.dumps(learning, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
