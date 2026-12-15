"""Three independent shadow portfolios over archived India synthetic observations."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
import json
from math import isclose
from statistics import median
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.india_orb_compare import BAR, IST, LIMITS, SESSION, Scenario, economics, fee, run
from scripts.india_trade_review_shadow import cases, open_readonly, review_case
from stockmarket.api.bootstrap import _research_from_env, instrument_from_row
from stockmarket.core.ai.trade_review import as_time, wait_deadline, wait_transition
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.data.quality import completed_intraday_bars
from stockmarket.core.markets import default_markets
from stockmarket.core.market_profiles import default_research_sessions
from stockmarket.core.models import Signal, SignalSide, TradeIntent
from stockmarket.core.strategies.india_intraday import INDIA_INTRADAY_SETUPS, US_INTRADAY_SETUPS, IndiaIntradayStrategy
from stockmarket.core.strategies.orb_vwap import OrbVwapConfig, OrbVwapStrategy
from stockmarket.core.sizing import BrokerConstraints, SizingLimits
from stockmarket.core.us_paper_costs import US_PAPER_FRICTION_BPS, us_paper_fee

ARMS = ("deterministic", "ai_ranked", "ai_ranked_and_reviewed")
ADAPTIVE = "ai_adaptive_strategy"
DISCOVERY = "ai_led_discovery"
DISCOVERY_CONTROL = "strategy_led_discovery_control"
STARTING = 100_000
DAILY_LIMIT = 2_000
SLIPPAGE = .002
US_LIMITS = SizingLimits(risk_per_trade_pct=.0025, max_order_notional=5000,
                        max_position_notional_pct=.1, max_total_notional_pct=.1,
                        max_sector_exposure_pct=.3, broker=BrokerConstraints(max_order_quantity=20))


def shadow_market_session(day, market):
    if market == "IN":
        return SESSION
    registry = default_markets()
    regular_end = registry.get("US").close_time_on(day)
    flatten = (datetime.combine(day, regular_end) - timedelta(minutes=10)).time()
    return replace(default_research_sessions(registry)["US"], market_close=regular_end,
                   entry_cutoff=min(time(15, 30), flatten), square_off=flatten)


def discovery_risk_matches(signal, proposal, recorded, at):
    if not recorded <= at < signal.timestamp + timedelta(minutes=10):
        return False
    levels = ((signal.entry_price, "entry_price"), (signal.stop_loss, "stop_price"),
              (signal.take_profit, "target_price"))
    return all(isinstance(proposal.get(field), (int, float))
               and isclose(actual, proposal[field], rel_tol=0, abs_tol=1e-8) for actual, field in levels)


def read_archive(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def write_report(path: Path, report: dict) -> None:
    staged = path.with_suffix(".tmp")
    staged.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    staged.replace(path)


def ledger_inputs(db, day, *, fresh_quotes=None, market="IN"):
    zone = IST if market == "IN" else ZoneInfo("America/New_York")
    start = datetime.combine(day, time(), zone).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    instruments = {row["instrument_id"]: instrument_from_row(dict(row))
                   for row in db.execute("SELECT * FROM instruments WHERE market = ?", (market,))}
    observations = {}
    for row in db.execute(
        "SELECT timestamp, payload FROM audit_log WHERE action=? AND entity_id=? ORDER BY seq",
        ("INDIA_SHADOW_SAMPLE" if market == "IN" else "US_SHADOW_SAMPLE",
         f"{'india' if market == 'IN' else 'us'}-synthetic-shadow-{day}"),
    ):
        for iid, facts in json.loads(row["payload"])["rows"].items():
            last = facts.get("last") or {}
            if not last.get("timestamp"):
                continue
            at, price = as_time(last["timestamp"]), last.get("price")
            seen_at = as_time(row["timestamp"])
            if iid in instruments and start <= at <= seen_at < end and instruments[iid].is_valid_price(price):
                observations[(iid, seen_at)] = price
                if fresh_quotes is not None:
                    minute = seen_at.replace(second=0, microsecond=0)
                    if minute < seen_at:
                        minute += timedelta(minutes=1)
                    if minute - at <= timedelta(seconds=60):
                        fresh_quotes[iid, minute] = price
    batches = []
    for row in db.execute(
        "SELECT created_at, updated_at, payload FROM autonomous_research_runs "
        "WHERE created_at >= ? AND created_at < ? AND status IN ('COMPLETE','PARTIAL') ORDER BY created_at",
        (start.isoformat(), end.isoformat()),
    ):
        shortlist = json.loads(row["payload"]).get("shortlist") or {}
        if ((market == "IN" and shortlist.get("source") != "openai_web_search")
                or shortlist.get("status") != "RESEARCH_COMPLETE"):
            continue
        completed = max(as_time(row["created_at"]), as_time(shortlist["evaluated_at"])) if shortlist.get(
            "evaluated_at") else as_time(row["updated_at"])
        source_round = as_time(row["created_at"]).replace(second=0, microsecond=0)
        expires = source_round.replace(minute=source_round.minute // 15 * 15) + timedelta(minutes=15)
        direction_map = {"BULLISH": "LONG", "BEARISH": "SHORT", "NEUTRAL": "BOTH",
                         "LONG": "LONG", "SHORT": "SHORT", "BOTH": "BOTH"}
        ranked = dict.fromkeys((x["instrument_id"], direction_map.get(x.get("direction", "BOTH"), "BOTH"))
                               for x in shortlist.get("candidates", ()) if x["instrument_id"] in instruments)
        ranked = list(ranked)[:25]
        if completed < expires and ranked:
            batches.append((completed, expires, ranked))
    return instruments, observations, batches


def workflow_replay(candidates, reviews, observations):
    """Exercise recorded WAIT decisions chronologically, never backdate an approval."""
    by_generation = {row["signal"]["generation_id"]: row for row in candidates}
    transitions = []
    for review in reviews:
        if (review.get("recommendation") or {}).get("recommendation") != "WAIT":
            continue
        case = by_generation.get(review["generation_id"])
        if case is None:
            continue
        signal = case["signal"]["signal"]
        original = as_time(review["decision_at"])
        expires = wait_deadline(original)
        waiting = {**review, "bar_at": case["signal"]["provenance"]["data_timestamp"],
                   "expires_at": expires.isoformat(), "setup": {"intent": signal["intent"]}}
        outcome, transitioned_at = "EXPIRED", expires
        for (iid, at), price in sorted(observations.items(), key=lambda item: item[0][1]):
            if iid != review["instrument_id"] or not original < at < expires:
                continue
            bar_at = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0) - BAR
            state = wait_transition(waiting, at=at, bar_at=bar_at, price=price,
                                    stop=signal["stop_loss"], target=signal["take_profit"])
            if state in {"INVALIDATED_PRICE", "REASSESS"}:
                outcome, transitioned_at = state, at
                break
        transitions.append({"instrument_id": review["instrument_id"], "generation_id": review["generation_id"],
                            "first_state": "WAIT", "outcome": outcome, "at": transitioned_at.isoformat()})
    return transitions


def reassess_recorded(path: Path, archive: Path, day: date, report: dict) -> None:
    """Obtain a second opinion only where a new recorded setup was available before expiry."""
    analyst, _, errors = _research_from_env(os.environ, default_markets(), ("IN",),
                                           default_sessions={"IN": SESSION})
    if analyst is None or errors:
        raise RuntimeError("Existing AI provider configuration is unavailable")
    with closing(open_readonly(path)) as db:
        candidates = cases(db, day, None)
        instruments, observations, _ = ledger_inputs(db, day)
    original = {r["generation_id"]: r for r in read_archive(archive)}
    original_cases = {r["signal"]["generation_id"]: r for r in candidates}
    reassessed = {}
    for step in report.get("workflow_replay", []):
        if step["outcome"] != "REASSESS":
            continue
        first = original[step["generation_id"]]
        first_case = original_cases[step["generation_id"]]
        first_signal = first_case["signal"]["signal"]
        first_bar = as_time(first_case["signal"]["provenance"]["data_timestamp"])
        trigger, expires = as_time(step["at"]), wait_deadline(as_time(first["decision_at"]))
        eligible = []
        for case in candidates:
            signal = case["signal"]["signal"]
            provenance = case["signal"]["provenance"]
            recorded = as_time(case["recorded_at"])
            if (case["instrument_id"] == step["instrument_id"] and as_time(first["decision_at"]) < recorded < expires
                    and signal["intent"] == first_signal["intent"]
                    and first_bar < as_time(provenance["data_timestamp"])
                    and min(first_signal["stop_loss"], first_signal["take_profit"]) <
                    provenance["evaluation_price"] < max(first_signal["stop_loss"], first_signal["take_profit"])):
                eligible.append((max(trigger, recorded), case))
        if not eligible:
            iid = step["instrument_id"]
            price = observations.get((iid, trigger))
            rebuilt = rebuild_setup(instruments, iid, first_signal, trigger, price)
            if rebuilt is None:
                step["reassessment_status"] = "NO_VALID_RECOMPUTED_SETUP"
                continue
            eligible.append((trigger, rebuilt))
            step["reassessment_source"] = "RECONSTRUCTED_SYNTHETIC_BARS_VERIFIED_BY_RECORDED_QUOTE"
        else:
            step["reassessment_source"] = "RECORDED_SETUP"
        available, case = min(eligible, key=lambda item: item[0])
        key = (case["signal"]["generation_id"], case["risk"]["evaluation_id"])
        if key not in reassessed:
            reassessed[key] = review_case(analyst, instruments, case, prospective=False)
        step["reassessment"] = reassessed[key]
        step["reassessment_input_available_at"] = available.isoformat()
        step["reassessment_status"] = reassessed[key]["status"]


def rebuild_setup(instruments, iid, original, at, observed_price):
    """Re-evaluate the same strategy without copying the old account risk decision."""
    instrument = instruments[iid]
    config = OrbVwapConfig(allow_short=True)
    name = original["strategy"]
    strategy = OrbVwapStrategy(config) if name == "orb_vwap" else IndiaIntradayStrategy(name, config)
    provider = MockProvider(instruments, synthetic_india=True, clock=lambda: at)
    if observed_price is None or not isclose(provider.get_quote(instrument).price, observed_price):
        return None
    bars = completed_intraday_bars(provider.get_ohlcv(instrument, "5m", at - timedelta(days=1), at), "5m", at)
    if bars.empty:
        return None
    signal = strategy.evaluate(instrument, bars, SESSION, as_of=at)
    if not signal.intent.is_entry or signal.intent.value != original["intent"]:
        return None
    if not min(signal.stop_loss, signal.take_profit) < observed_price < max(signal.stop_loss, signal.take_profit):
        return None
    buy = signal.intent is TradeIntent.BUY
    fill = signal.entry_price * (1 + SLIPPAGE if buy else 1 - SLIPPAGE)
    quantity = min(100, int(LIMITS.max_order_notional / fill))
    quantity -= quantity % instrument.lot_size
    if not instrument.is_valid_order_quantity(quantity):
        return None
    cost = economics(quantity, fill, signal, SLIPPAGE)
    if cost["net_pnl"] <= 0:
        return None
    key = f"recomputed:{iid}:{name}:{signal.timestamp.isoformat()}"
    return {
        "instrument_id": iid, "recorded_at": at.isoformat(),
        "signal": {"generation_id": key, "generated_at": at.isoformat(),
                   "signal": {"intent": signal.intent.value, "strategy": name, "reasons": signal.reasons,
                              "entry_price": signal.entry_price, "take_profit": signal.take_profit,
                              "stop_loss": signal.stop_loss},
                   "provenance": {"evaluation_as_of": at.isoformat(),
                                  "data_timestamp": signal.timestamp.isoformat(),
                                  "evaluation_price": float(bars.close.iloc[-1])}},
        "risk": {"status": "NOT_EVALUATED", "evaluation_id": key,
                 "provenance": {"expected_round_trip_after_costs": cost}},
    }


def viable_shadow_signals(instrument, rows, at, *, session=SESSION):
    us = instrument.market == "US"
    config = OrbVwapConfig(allow_short=not us)
    names = US_INTRADAY_SETUPS if us else INDIA_INTRADAY_SETUPS
    strategies = [OrbVwapStrategy(config), *(IndiaIntradayStrategy(name, config) for name in names)]
    slip = US_PAPER_FRICTION_BPS / 10_000 if us else SLIPPAGE
    limits = US_LIMITS if us else LIMITS
    viable = []
    if rows.empty:
        return viable
    for strategy in strategies:
        signal = strategy.evaluate(instrument, rows, session, as_of=at)
        if not signal.intent.is_entry:
            continue
        buy = signal.intent is TradeIntent.BUY
        entry = signal.entry_price * (1 + slip if buy else 1 - slip)
        quantity = min(20 if us else 100, int(limits.max_order_notional / entry))
        quantity -= quantity % instrument.lot_size
        if (instrument.is_valid_order_quantity(quantity)
                and min(signal.stop_loss, signal.take_profit) < entry < max(signal.stop_loss, signal.take_profit)):
            viable.append((signal, economics(quantity, entry, signal, slip,
                                              fee_estimator=us_paper_fee if us else fee,
                                              stop_stress_bps=0 if us else 40)))
    return sorted(viable, key=lambda x: (-x[1]["net_reward_risk"], -x[1]["net_pnl"], x[0].strategy))


def timely_discovery_approval(review, signal, at):
    return (
        review["decision"] == "APPROVE"
        and signal.timestamp + timedelta(minutes=5) <= as_time(review["requested_at"])
        <= as_time(review["available_at"]) <= at < as_time(review["expires_at"])
        and tuple(review["key"][2:]) == (signal.strategy, signal.intent.value, signal.timestamp.isoformat())
        and all(isclose(review["setup"][key], level, rel_tol=0, abs_tol=1e-8)
                for key, level in (("entry", signal.entry_price), ("stop", signal.stop_loss),
                                   ("target", signal.take_profit)))
    )


def discovery_inputs(archive, instruments, until, json_lines):
    discoveries = []
    for row in json_lines(archive.with_suffix(".discovery.jsonl")):
        if row.get("status") != "REVIEWED" or row.get("measurement") != "PROSPECTIVE_SYNTHETIC_DISCOVERY":
            continue
        ready, expires = as_time(row["available_at"]), as_time(row["expires_at"])
        if not as_time(row["observed_at"]) <= ready < min(expires, until):
            continue
        for option in row["opportunities"]:
            iid = option["instrument_id"]
            expected_net = option.get("expected_net_usd" if row.get("market") == "US" else "expected_net_inr")
            if iid in instruments and expected_net is not None and expected_net > 0:
                discoveries.append((ready, expires, iid, {**option, "batch": row["batch_ready_at"]}))
    previews = [row for row in json_lines(archive.with_suffix(".discovery-review.jsonl"))
                if row.get("measurement") == "PROSPECTIVE_DISCOVERY_SETUP_REVIEW"
                and as_time(row["available_at"]) < until]
    return discoveries, previews


def compare_session(path: Path, archive: Path, day: date, *, cutoff=None, pair_only=False, market="IN",
                    historical_comparisons=()) -> dict:
    from scripts.india_reviewer_audit import json_lines, metrics

    us = market == "US"
    session = shadow_market_session(day, market)
    close = datetime.combine(day, session.market_close if us else time(15, 30), session.zone)
    until = min(close, cutoff) if cutoff else close
    reviews = [row for row in json_lines(archive) if row.get("review_available_at")
               and as_time(row["review_available_at"]) < until]
    fresh_quotes = {}
    with closing(open_readonly(path)) as db:
        instruments, observations, batches = ledger_inputs(db, day, fresh_quotes=fresh_quotes, market=market)
        candidates = cases(db, day, None, market=market)
    observations = {key: price for key, price in observations.items() if key[1] < until}
    batches = [row for row in batches if row[0] < until]
    candidates = [row for row in candidates if as_time(row["recorded_at"]) < until]
    discoveries, previews = discovery_inputs(archive, instruments, until, json_lines)
    reviewed = {tuple(row["key"][:4]) for row in previews}
    hypotheses = {(option["batch"], iid, option["strategy"], option["direction"])
                  for _, _, iid, option in discoveries}
    latency = [(as_time(row["available_at"]) - as_time(row["requested_at"])).total_seconds() for row in previews]
    review_metrics = {
        "hypotheses": len(hypotheses), "hypotheses_reviewed": len(hypotheses & reviewed),
        "decisions": dict(Counter(row["decision"] for row in previews)),
        "median_response_seconds": round(median(latency), 2) if latency else None,
    }
    arms = (*(ARMS[1:] if pair_only else ARMS), ADAPTIVE, DISCOVERY_CONTROL, DISCOVERY)
    history_arms = ("current_research", "historical_context") if historical_comparisons else ()
    arms += history_arms
    report = {
        "session": day.isoformat(), "market": market, "currency": "USD" if us else "INR",
        "scope": "synthetic shadow only; common recorded quote samples; independent portfolios",
        "execution_policy": ({"starting_usd": STARTING, "cash_reserve_usd": 0, "max_positions": 1,
                              "max_entries": 2, "daily_loss_usd": 1000,
                              "slippage_per_leg_bps": US_PAPER_FRICTION_BPS} if us else
                             {"starting_inr": STARTING, "cash_reserve_inr": 5000, "max_positions": 3,
                              "max_entries": 10, "daily_loss_inr": DAILY_LIMIT,
                              "cumulative_loss_inr": 2000, "slippage_per_leg_bps": 20}),
        "status": "AWAITING_OBSERVATIONS",
        "discovery_review_metrics": review_metrics,
        "portfolios": {arm: {("starting_usd" if us else "starting_inr"): STARTING,
                             ("net_usd" if us else "net_inr"): 0, "trades": 0} for arm in arms},
    }
    if not observations or (not batches and not history_arms):
        return report
    report["workflow_replay"] = workflow_replay(candidates, reviews, observations)
    report["recorded_marks"] = len(observations)
    minute_marks = {}
    for (iid, at), price in sorted(observations.items(), key=lambda item: item[0][1]):
        minute = at.replace(second=0, microsecond=0)
        if minute < at:
            minute += timedelta(minutes=1)
        minute_marks[iid, minute] = price
    provider = MockProvider(instruments, synthetic_india=not us, synthetic_us=us, clock=lambda: close)

    @lru_cache(maxsize=None)
    def bars(iid, at):
        return completed_intraday_bars(
            provider.get_ohlcv(instruments[iid], "5m", at - timedelta(days=1), at), "5m", at)

    def ranking(at, size):
        scores = []
        for iid in instruments:
            rows = bars(iid, at).tail(21)
            if len(rows) != 21:
                continue
            changes = rows.close.pct_change().dropna()
            deviation = changes.std(ddof=0)
            if deviation > 0:
                scores.append((-abs(float(changes.sum())) / deviation, iid))
        return [iid for _, iid in sorted(scores)[:size]]

    @lru_cache(maxsize=None)
    def viable_signals(iid, at):
        return viable_shadow_signals(instruments[iid], bars(iid, at), at, session=session)

    def signals(_stress, iid, _day, at):
        viable = viable_signals(iid, at)
        if not viable:
            return Signal(instrument_id=iid, symbol=instruments[iid].symbol, timestamp=at, strategy="orb_vwap",
                          side=SignalSide.HOLD, reasons=("NO_APPLICABLE_SETUP",)), {}
        return viable[0]

    approved = [r for r in reviews if r.get("measurement") == "PROSPECTIVE_SHADOW"
                and r.get("risk_screen") == "MATCHES_RISK_APPROVED_PROPOSAL"
                and (r.get("recommendation") or {}).get("recommendation") == "APPROVE"]

    def gate(iid, signal, at):
        for row in approved:
            if iid != row["instrument_id"] or not as_time(row["review_available_at"]) <= at < as_time(row["expires_at"]):
                continue
            setup = row["setup"]
            if (signal.strategy == setup["strategy"] and signal.intent.value == setup["intent"]
                    and as_time(row["bar_at"]) == signal.timestamp
                    and all(isclose(a, setup[field], rel_tol=0, abs_tol=1e-8) for a, field in
                            ((signal.entry_price, "entry"), (signal.take_profit, "target"), (signal.stop_loss, "stop")))):
                return True
        return False

    overrides = set()

    def adaptive(stress, iid, day, at):
        baseline = signals(stress, iid, day, at)
        for candidate in viable_signals(iid, at):
            if gate(iid, candidate[0], at):
                if candidate[0].strategy != baseline[0].strategy:
                    overrides.add((iid, at))
                return candidate
        return baseline

    approvals = {}
    for row in candidates:
        if row["risk"].get("status") != "RISK_APPROVED" or not row["risk"].get("trade_proposal"):
            continue
        signal = row["signal"]["signal"]
        bar = as_time(row["signal"]["provenance"]["data_timestamp"])
        key = row["instrument_id"], bar, signal["strategy"], signal["intent"]
        approvals.setdefault(key, []).append((as_time(row["recorded_at"]), row["risk"]["trade_proposal"]))

    def discovery_gate(iid, signal, at):
        key = iid, signal.timestamp, signal.strategy, signal.intent.value
        for recorded, proposal in approvals.get(key, ()):
            if discovery_risk_matches(signal, proposal, recorded, at):
                return True
        return False

    def discovery_signals(stress, iid, day, at, decision_at):
        for signal, cost in viable_signals(iid, at):
            if any(ready <= decision_at < expires and symbol == iid and option["strategy"] == signal.strategy
                   and option["direction"] == signal.intent.value
                   for ready, expires, symbol, option in discoveries):
                return signal, cost
        # The separate gate prevents baseline fallback from admitting a trade.
        baseline, _ = signals(stress, iid, day, at)
        return Signal(instrument_id=iid, symbol=baseline.symbol, timestamp=at, strategy=baseline.strategy,
                      side=SignalSide.HOLD, reasons=("NO_MATCHING_DISCOVERY",)), {}

    def discovery_admission(iid, signal, at):
        if (iid, at) not in fresh_quotes or not discovery_gate(iid, signal, at):
            return False
        return any(ready <= at < expires and symbol == iid
                   and review["key"][:2] == [option["batch"], iid]
                   and timely_discovery_approval(review, signal, at)
                   for ready, expires, symbol, option in discoveries
                   for review in previews)

    lists = {arm: [] for arm in arms}
    matched_batches = 0
    for at, expires, ai in batches:
        deterministic = ranking(at, len(ai)) if not pair_only else None
        if deterministic is not None and len(deterministic) != len(ai):
            continue
        matched_batches += 1
        for arm in arms:
            if arm == DISCOVERY or arm in history_arms:
                continue
            picks = [(iid, "BOTH") for iid in deterministic] if arm == "deterministic" else ai
            lists[arm].extend((at, expires, iid, direction) for iid, direction in picks)
    lists[DISCOVERY] = [(ready, expires, iid, "LONG" if option["direction"] == "BUY" else "SHORT")
                        for ready, expires, iid, option in discoveries]
    matched_history_batches = 0
    open_at = datetime.combine(day, session.effective_entry_start, session.zone)
    by_symbol = {instrument.symbol: iid for iid, instrument in instruments.items()}
    for batch in historical_comparisons:
        available = as_time(batch["available_at"])
        if batch["market"] != market or not open_at <= available < until:
            continue
        if any(batch["arms"][arm]["status"] != "COMPLETE" for arm in history_arms):
            continue
        matched_history_batches += 1
        for arm in history_arms:
            for row in batch["arms"][arm]["candidates"]:
                expiry = as_time(row["expires_at"])
                if row["symbol"] in by_symbol and available < expiry:
                    lists[arm].append((available, expiry, by_symbol[row["symbol"]], row["direction"]))
    if history_arms:
        report["matched_historical_batches"] = matched_history_batches
        report["historical_comparison"] = {}
        for arm in history_arms:
            picks = lists[arm]
            direction_hits = []
            qualifying = 0
            for ready, expiry, iid, direction in picks:
                marks = sorted((at, price) for (symbol, at), price in fresh_quotes.items()
                               if symbol == iid and ready <= at <= expiry)
                if (len(marks) >= 2 and marks[0][0] <= ready + timedelta(minutes=2)
                        and marks[-1][0] >= expiry - timedelta(minutes=2)):
                    move = marks[-1][1] - marks[0][1]
                    direction_hits.append(move > 0 if direction == "LONG" else move < 0)
                qualifying += any(
                    signal.intent is (TradeIntent.BUY if direction == "LONG" else TradeIntent.SHORT_SELL)
                    for at, _ in marks if at < expiry for signal, _ in viable_signals(iid, at))
            report["historical_comparison"][arm] = {
                "candidates": len(picks), "direction_samples": len(direction_hits),
                "direction_accuracy": sum(direction_hits) / len(direction_hits) if direction_hits else None,
                "strategy_qualified_candidates": qualifying,
            }

    def historical_selector(picks):
        def select(stress, iid, day, bar_at, decision_at):
            intent = next((TradeIntent.BUY if direction == "LONG" else TradeIntent.SHORT_SELL
                           for ready, expiry, symbol, direction in reversed(sorted(picks))
                           if symbol == iid and ready <= decision_at < expiry), None)
            for signal, cost in viable_signals(iid, bar_at):
                if signal.intent is intent:
                    return signal, cost
            return Signal(instrument_id=iid, symbol=instruments[iid].symbol, timestamp=bar_at,
                          strategy="orb_vwap", side=SignalSide.HOLD,
                          reasons=("NO_MATCHING_SHADOW_SETUP",)), {}
        return select

    for arm, picks in lists.items():
        scenario = Scenario(arm, budget=True, daily_limit=1000 if us else DAILY_LIMIT,
                            slippage_bps=US_PAPER_FRICTION_BPS if us else 20)
        sessions = {day: {"picks": sorted(picks), "until": until,
                          "forward_start": datetime.combine(day, session.entry_start if us else time(9, 45),
                                                            session.zone),
                          "observation_minutes": {at for _, at in minute_marks}}}
        result = run(
            scenario, instruments, sessions,
            lambda _, iid, at: (fresh_quotes if arm == DISCOVERY or arm in history_arms
                                else minute_marks).get((iid, at)),
            adaptive if arm == ADAPTIVE else signals,
            candidate_gate={ARMS[2]: gate, DISCOVERY: discovery_admission,
                            DISCOVERY_CONTROL: discovery_gate}.get(arm),
            select_signal=(discovery_signals if arm == DISCOVERY else
                           historical_selector(picks) if arm in history_arms else None),
            revalidate_size=arm == DISCOVERY,
            **({"session": session, "limits": US_LIMITS, "capital_reserve": 0, "max_positions": 1,
                "max_entries": 2, "equity_floor": 95000, "fee_estimator": us_paper_fee,
                "stop_stress_bps": 0} if us else {}))
        realized = metrics([{"closed_at": row["exit_at"], "net_pnl": row["net"]}
                            for row in result["executions"]])
        if us:
            realized = {key.replace("_inr", "_usd"): value for key, value in realized.items()}
        if us:
            result = {key.replace("_inr", "_usd"): value for key, value in result.items()}
        report["portfolios"][arm] = {("starting_usd" if us else "starting_inr"): STARTING,
                                     **result, "realized_metrics": realized}
        if arm in history_arms:
            report["historical_comparison"][arm]["after_cost"] = (
                realized if result["executions"] else None)
    report["status"] = "REPLAY_COMPLETE"
    report["matched_batches"] = matched_batches
    report["review_coverage"] = dict(Counter(
        (r.get("recommendation") or {}).get("recommendation", r["status"]) for r in reviews))
    report["prospective_approved_reviews"] = len(approved)
    report["adaptive_strategy_overrides"] = len(overrides)
    report["discovery_hypotheses_available"] = len(discoveries)
    def setup_key(row):
        return tuple(row[key] for key in ("instrument_id", "strategy", "side", "bar_at", "stop", "target"))

    ai_entered = {setup_key(row) for row in report["portfolios"][DISCOVERY]["entries"]}
    unmatched = [row for row in report["portfolios"][DISCOVERY_CONTROL]["executions"]
                 if setup_key(row) not in ai_entered]
    filled = {
        (option["batch"], iid, option["strategy"], option["direction"])
        for ready, expires, iid, option in discoveries
        for entry in report["portfolios"][DISCOVERY]["entries"]
        if iid == entry["instrument_id"] and entry["strategy"] == option["strategy"]
        and entry["side"] == ("LONG" if option["direction"] == "BUY" else "SHORT")
        and ready <= as_time(entry["entry_at"]) < expires
    }
    review_metrics.update({
        "expired_unfilled_hypotheses": len({
            (option["batch"], iid, option["strategy"], option["direction"])
            for _, expires, iid, option in discoveries if expires <= until
        } - filled),
        "baseline_only_profitable_count": sum(row["net"] > 0 for row in unmatched),
        ("baseline_only_profitable_usd" if us else "baseline_only_profitable_inr"):
            round(sum(max(0, row["net"]) for row in unmatched), 2),
        "baseline_only_losing_count": sum(row["net"] < 0 for row in unmatched),
        ("baseline_only_losses_usd" if us else "baseline_only_losses_inr"):
            round(sum(max(0, -row["net"]) for row in unmatched), 2),
        "comparison_limit": "Baseline-only closes are potential misses or avoided losses; causes are unproven.",
    })
    report["discovery_scope"] = (
        "AI hypotheses choose direction and an existing strategy from the common shortlist. "
        "Deterministic levels and fresh matched prior risk approval govern every modeled fill. "
        "Model levels and expected net are recorded for research. Synthetic data only.")
    if pair_only:
        baseline, gated = (report["portfolios"][arm]["entries"] for arm in ARMS[1:])
        def key(entry):
            return (entry["instrument_id"], entry["side"], entry["expected_entry"], entry["target"], entry["stop"])
        original = {}
        for entry in baseline:
            original.setdefault(key(entry), []).append(as_time(entry["entry_at"]))
        report["later_matching_shadow_entries"] = sum(
            bool(original.get(key(entry))) and min(original[key(entry)]) < as_time(entry["entry_at"])
            for entry in gated)
    report["comparison_limit"] = "Retrospective reviews cannot authorize replay fills. Missing review coverage does not measure incremental profitability."
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("ledger", type=Path)
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--session", required=True, type=date.fromisoformat)
    p.add_argument("--market", choices=("IN", "US"), default="IN")
    p.add_argument("--historical-comparison", type=Path, action="append", default=[])
    p.add_argument("--reassess-recorded", action="store_true")
    a = p.parse_args()
    result = compare_session(a.ledger, a.archive, a.session, market=a.market,
                             historical_comparisons=[json.loads(path.read_text(encoding="utf-8"))
                                                     for path in a.historical_comparison])
    if a.reassess_recorded:
        reassess_recorded(a.ledger, a.archive, a.session, result)
    write_report(a.output, result)
