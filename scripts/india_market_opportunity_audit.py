"""Read-only India audit of simulated decisions and separately licensed NSE observations."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
import io
import json
import os
from pathlib import Path
import sqlite3
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

from scripts.india_orb_compare import BAR, IST, LIMITS, SESSION as BASE_SESSION
from scripts.india_orb_compare import economics, fee, paper_round_trip, size_position
from scripts.india_reviewer_audit import reviewer_audit
from scripts.india_profit_booking_shadow import (
    conservative_quantity, policy_statistics, price_bands, profit_booking_replay,
)
from scripts.india_trade_shadow_replay import compare_session
from scripts.india_entry_economics_audit import booked_costs, leg_costs, modeled_entry_summary
from scripts.kite_login import load_login_environment
from stockmarket.api.bootstrap import instrument_from_row
from stockmarket.core.ai.india_web_research import research_candidates
from stockmarket.core.ai.market_audit_learning import GUIDANCE, audit_learning_receipt
from stockmarket.core.data import DataQualityError
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.data.kite_client import KiteConnectClient, KiteConnectError
from stockmarket.core.data.kite_usage import KiteUsageController, KiteUsagePolicy
from stockmarket.core.persistence import SQLiteDatabase, Store
from stockmarket.core.strategies.india_intraday import INDIA_INTRADAY_SETUPS, IndiaIntradayStrategy
from stockmarket.core.strategies.orb_vwap import OrbVwapConfig, OrbVwapStrategy


SESSION = replace(BASE_SESSION, entry_start=time(9, 45))
CONFIG = OrbVwapConfig(allow_short=True)
STRATEGIES = {
    "orb_vwap": OrbVwapStrategy(CONFIG),
    **{name: IndiaIntradayStrategy(name, CONFIG) for name in INDIA_INTRADAY_SETUPS},
}
COLUMNS = ["open", "high", "low", "close", "volume"]


def india_time(value, *, naive_zone=IST):
    """Interpret local scheduling inputs as IST and legacy ledger inputs as UTC."""
    at = datetime.fromisoformat(value) if isinstance(value, str) else value
    return (at.replace(tzinfo=naive_zone) if at.tzinfo is None else at).astimezone(IST)


def ledger_time(value):
    return india_time(value, naive_zone=UTC)


def candle_clock(frame):
    if frame.index.tz == IST:
        return frame
    index = frame.index.tz_localize(IST) if frame.index.tz is None else frame.index.tz_convert(IST)
    return frame.set_axis(index)


def schedule(now):
    local = india_time(now)
    day = local.date()
    if day.weekday() >= 5 or local.time() < time(9, 45):
        return None
    if local.time() >= time(15, 31):
        return datetime.combine(day, time(15, 30), IST)
    first = datetime.combine(day, time(9, 45), IST)
    slots = min(11, (local - first) // timedelta(minutes=30))
    return first + slots * timedelta(minutes=30)


def utc_bound(at):
    return india_time(at).astimezone(UTC).isoformat(timespec="seconds")


def write_json(path, payload):
    def scalar(value):
        if isinstance(value, np.generic):
            return value.item()
        raise TypeError(f"Unsupported audit JSON value: {type(value).__name__}")

    staging = path.with_suffix(".tmp")
    staging.write_text(json.dumps(payload, indent=2, allow_nan=False, default=scalar) + "\n", encoding="utf-8")
    staging.replace(path)


def ledger_data(path, start, end, shadow_path):
    day_open = datetime.combine(end.date(), time(9, 15), IST)
    bounds = utc_bound(start), utc_bound(end)
    counts = Counter()
    reasons = Counter()
    by_symbol = defaultdict(Counter)
    strategies = defaultdict(Counter)
    picks = defaultdict(set)
    batches = []
    predicate_keys = set()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        db.row_factory = sqlite3.Row
        instruments = {r["symbol"]: instrument_from_row(dict(r))
                       for r in db.execute("SELECT * FROM instruments")}
        for run_id, at, payload in db.execute(
            "SELECT run_id,updated_at,payload FROM autonomous_research_runs WHERE updated_at>=? AND updated_at<?",
            (utc_bound(day_open), bounds[1]),
        ):
            ready = ledger_time(at)
            shortlist = json.loads(payload).get("shortlist") or {}
            if shortlist.get("source") == "openai_web_search":
                context = shortlist.get("capital_context") or {}
                batches.append({
                    "run_id": run_id, "ready_at": ready.isoformat(), "status": shortlist.get("status"),
                    "learning_ids": context.get("audit_learning_ids"),
                    "learning_receipt": context.get("audit_learning_receipt"),
                    "candidates": [{"symbol": item["instrument_id"].split(":")[-1],
                                    "direction": item.get("direction")}
                                   for item in shortlist.get("candidates", [])][:25],
                })
            for item in shortlist.get("candidates", []):
                symbol = item["instrument_id"].split(":")[-1]
                picks[symbol].add((ready.isoformat(), item.get("direction")))
                if ready >= start:
                    counts["shortlisted"] += 1
        counts["unique_shortlisted"] = sum(any(india_time(t) >= start for t, _ in events)
                                          for events in picks.values())
        for row in db.execute(
            "SELECT payload FROM autonomous_paper_cycle_candidates WHERE updated_at>=? AND updated_at<?", bounds
        ):
            payload = json.loads(row[0])
            trace = payload.get("decision_trace") or {}
            symbol = (trace.get("candidate_id") or "").split(":")[-1]
            for gate in trace.get("gate_outcomes", []):
                if gate.get("gate") == "strategy_signal_and_registration":
                    provenance = gate.get("provenance") or {}
                    for item in provenance.get("india_setup_evaluations", []):
                        strategy = strategies[item["strategy"]]
                        strategy[item.get("status") or "UNKNOWN"] += 1
                        counts["strategy_approved" if item.get("status") == "ELIGIBLE" else "strategy_rejected"] += 1
                        bar_at = provenance.get("data_timestamp")
                        if bar_at:
                            for predicate in item.get("failed_predicates", []):
                                key = (symbol, item["strategy"], bar_at, predicate)
                                if key not in predicate_keys:
                                    predicate_keys.add(key)
                                    strategy[f"failed_predicate:{predicate}"] += 1
                reason = gate.get("reason")
                if reason:
                    reasons[str(reason)] += 1
                    by_symbol[symbol][str(reason)] += 1
        fills = db.execute(
            "SELECT DISTINCT client_order_id,instrument_id FROM fills WHERE timestamp>=? AND timestamp<?", bounds
        ).fetchall()
        counts["executed_orders"] = len({row[0] for row in fills if row[0]})
        filled_symbols = {row[1].split(":")[-1] for row in fills}
        for (payload,) in db.execute(
            "SELECT payload FROM paper_outcomes WHERE closed_at>=? AND closed_at<? AND known_at<?",
            (*bounds, bounds[1]),
        ):
            outcome = json.loads(payload)
            strategy = strategies[(outcome.get("attribution") or {}).get("strategy_id") or "unattributed"]
            strategy["closed_trades"] += 1
            strategy["net_pnl"] += outcome["net_pnl"]
            counts["closed_trades"] += 1
            counts["net_pnl"] += outcome["net_pnl"]
    if shadow_path.exists():
        for line in shadow_path.read_text(encoding="utf-8").splitlines():
            try:
                review = json.loads(line)
            except json.JSONDecodeError:
                continue  # A concurrent append can leave the final line incomplete.
            ready = review.get("review_available_at")
            if ready and start <= ledger_time(ready) < end:
                label = (review.get("recommendation") or {}).get("recommendation")
                if label in {"APPROVE", "WAIT", "REJECT"}:
                    counts["shadow_" + label.lower()] += 1
    return dict(counts), reasons, by_symbol, strategies, picks, instruments, filled_symbols, batches


def constituents():
    result = {}
    for size in (50, 100, 200):
        url = f"https://nsearchives.nseindia.com/content/indices/ind_nifty{size}list.csv"
        req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(req, timeout=15) as response:
            rows = csv.DictReader(io.StringIO(response.read().decode("utf-8-sig")))
            result[size] = {r["Symbol"]: r for r in rows}
        if len(result[size]) != size:
            raise ValueError("Official constituent count mismatch")
    if not result[50].keys() <= result[100].keys() <= result[200].keys():
        raise ValueError("Official constituent lists are inconsistent")
    return result


def kite_audit_client(env_path):
    env = load_login_environment(env_path)
    database = SQLiteDatabase(env.get("KITE_LOGIN_USAGE_DATABASE") or
                              str(env_path.parent / "kite_login_usage.db"))
    client = KiteConnectClient.from_env(env, KiteUsageController(Store(database).kite_usage,
                                                               KiteUsagePolicy.from_env(env)))
    client._require_current_access_token()
    return client


def kite_frames(env_path, symbols, cutoff, token_cache):
    client = kite_audit_client(env_path)
    if token_cache.exists():
        tokens = json.loads(token_cache.read_text(encoding="utf-8"))
    else:
        raw = client.download_instrument_master().decode("utf-8-sig")
        tokens = {r["tradingsymbol"]: {key: r[key] for key in ("instrument_token", "tick_size", "lot_size")}
                  for r in csv.DictReader(io.StringIO(raw)) if r["exchange"] == r["segment"] == "NSE"
                  and r["instrument_type"] == "EQ"}
        write_json(token_cache, {symbol: tokens[symbol] for symbol in symbols if symbol in tokens})
    errors = {}
    frames = {}
    # Include the previous session for same-clock volume and strategy warmup.
    query = {"from": (cutoff - timedelta(days=4)).strftime("%Y-%m-%d 09:15:00"),
             "to": cutoff.strftime("%Y-%m-%d %H:%M:%S")}
    for symbol in ["NIFTY 50", *sorted(symbols)]:
        try:
            token = 256265 if symbol == "NIFTY 50" else int(tokens[symbol]["instrument_token"])
            rows = client.api_request_json(
                method="GET", endpoint=f"/instruments/historical/{token}/minute", category="historical",
                purpose="Private read-only NSE Market Opportunity Audit", query=query,
            )["candles"]
            index = pd.DatetimeIndex([india_time(r[0]) for r in rows], tz=IST)
            frame = pd.DataFrame([r[1:6] for r in rows], index=index, columns=COLUMNS).sort_index()
            valid = (frame.low > 0) & (frame.volume >= 0) & (frame.high >= frame[["open", "close"]].max(axis=1)) & (
                frame.low <= frame[["open", "close"]].min(axis=1))
            if frame.index.has_duplicates or not frame.index.floor("min").equals(frame.index):
                raise ValueError("Invalid historical candle timestamps")
            frames[symbol] = frame.loc[valid & (frame.index < cutoff)]
            if symbol == "NIFTY 50" and not (frames[symbol].index.date == cutoff.date()).any():
                return {}, tokens, {"session": "NO_CURRENT_SESSION_CANDLES"}
        except KiteConnectError as exc:
            errors[symbol] = exc.code
            if symbol == "NIFTY 50" or exc.status_code in {401, 403, 429}:
                break
        except (KeyError, ValueError) as exc:
            errors[symbol] = type(exc).__name__
    return frames, tokens, errors


def bars(frame):
    grouped = frame.resample("5min")
    return grouped.agg(dict(open="first", high="max", low="min", close="last", volume="sum")).loc[
        grouped.close.count() == 5]


def stamp(at):
    return at.strftime("%H:%M")


def market_window(frame, start, end):
    start, end = india_time(start), india_time(end)
    frame = candle_clock(frame)
    minute = timedelta(minutes=1)
    current = frame.loc[start:end - minute]
    expected = int((end - start) / minute)
    if len(current) != expected or start not in current.index or end - minute not in current.index:
        return None
    baseline = float(current.iloc[0].open)
    change = float(current.iloc[-1].close / baseline - 1)
    sign = 1 if change >= 0 else -1
    moved = sign * (current.close / baseline - 1) >= 0.0075
    confirmed = current.index[moved & moved.shift(1, fill_value=False)]
    past = frame.loc[frame.index.date < start.date()]
    volume_ratio = None
    if not past.empty:
        previous = past.loc[past.index.date == past.index[-1].date()].between_time(
            start.time(), (end - minute).time())
        if len(previous) == expected and previous.volume.sum() > 0:
            volume_ratio = round(float(current.volume.sum() / previous.volume.sum()), 2)
    preceding = frame.loc[start - timedelta(minutes=30):start - minute]
    preceding = preceding.loc[preceding.index.date == start.date()]
    breakout = None
    if len(preceding) == 30:
        level = preceding.high.max() if sign > 0 else preceding.low.min()
        crossing = current.loc[(sign * (current.close - level) > 0) & (current.volume > 0)]
        if not crossing.empty:
            breakout = (crossing.index[0] + minute).isoformat()
    relative_changes = current.close.pct_change().dropna()
    return {"move_pct": round(100 * change, 3), "direction": "LONG" if sign > 0 else "SHORT",
            "price_at_window_start": baseline, "traded_value_proxy_inr": float((current.close * current.volume).sum()),
            "minute_return_volatility_pct": float(relative_changes.std(ddof=0) * 100)
            if len(relative_changes) else None,
            "detected_at": (confirmed[0] + minute).isoformat() if len(confirmed) else None,
            "relative_volume": volume_ratio, "breakout_at": breakout}


def entry_evidence(candles, at, sign):
    """Record a research-only condition using completed minutes before the modeled fill."""
    minute = timedelta(minutes=1)
    prior = candles.loc[at - 35 * minute:at - minute]
    if len(prior) != 35:
        return None
    reference, confirmation = prior.iloc[:30], prior.iloc[30:]
    threshold = reference.high.max() if sign > 0 else reference.low.min()
    baseline = reference.volume.sum() / 6
    return {"breakout": bool(sign * (confirmation.close.iloc[-1] - threshold) > 0),
            "relative_volume": round(float(confirmation.volume.sum() / baseline), 4) if baseline > 0 else None}


def replay(frame, instrument, window, cutoff):
    window, cutoff = india_time(window), india_time(cutoff)
    frame = candle_clock(frame)
    instrument = replace(instrument, shortable=True)
    session_open = datetime.combine(cutoff.date(), time(9, 15), IST)
    prior = frame.loc[frame.index.date < cutoff.date()]
    current = frame.loc[session_open:cutoff - timedelta(minutes=1)]
    history = pd.concat([bars(prior).tail(21), bars(current)])
    minutes = current.loc[max(session_open + timedelta(minutes=30), window):]
    slippage = 0.002
    output = {}
    for name, strategy in STRATEGIES.items():
        checks = Counter()
        failed_predicates = Counter()
        first_setup = pending = position = closed = fresh = None
        for at, candle in minutes.iterrows():
            if at.time() >= SESSION.entry_cutoff and position is None:
                break
            if at.minute % 5 == 0:
                completed = history.loc[:at - BAR]
                fresh = None
                if not completed.empty and completed.index[-1] == at - BAR:
                    try:
                        diagnostics = []
                        options = ({"diagnostics": diagnostics}
                                   if isinstance(strategy, (OrbVwapStrategy, IndiaIntradayStrategy)) else {})
                        fresh = strategy.evaluate(instrument, completed, SESSION, as_of=at, **options)
                        if not fresh.intent.is_entry:
                            failed_predicates.update(diagnostics or fresh.reasons)
                    except DataQualityError:
                        checks["invalid_candle_history"] += 1
                if fresh and fresh.intent.is_entry:
                    checks["entry_signals"] += 1
                    first_setup = first_setup or stamp(at)
                    if pending is None and position is None:
                        pending = at, fresh, False

            if candle.volume <= 0:
                continue
            if pending is not None and position is None:
                proposed, signal, touched = pending
                buy = signal.intent.order_side.value == "BUY"
                sign = 1 if buy else -1
                favorable = candle.high if buy else candle.low
                if at >= proposed + BAR:
                    pending = None
                elif at > proposed and (touched or sign * (candle.open - signal.entry_price) >= 0):
                    pending = None
                    fill = candle.open * (1 + sign * slippage)
                    valid_bracket = min(signal.stop_loss, signal.take_profit) < fill < max(
                        signal.stop_loss, signal.take_profit)
                    if (not fresh or fresh.intent is not signal.intent
                            or sign * (candle.open - fresh.entry_price) < 0 or not valid_bracket):
                        checks["trigger_or_bracket_invalid"] += 1
                        continue
                    quantity = size_position(
                        instrument, signal.intent.order_side, entry_price=signal.entry_price,
                        stop_price=signal.stop_loss, equity=100_000, available_cash=95_000,
                        limits=LIMITS, gross_exposure=0, sector_exposure=0,
                    ).quantity
                    while quantity > 0:
                        costs = economics(quantity, fill, signal, slippage)
                        if (costs["net_pnl"] > 0 and costs["stressed_net_stop_loss"] <= 2_000
                                and quantity * fill + costs["entry_fee"] <= 25_000):
                            break
                        quantity -= instrument.lot_size
                    if quantity <= 0:
                        checks["cost_or_risk_rejected"] += 1
                        continue
                    position = {"entry": stamp(at), "signal": stamp(proposed),
                                "side": "LONG" if buy else "SHORT", "quantity": quantity,
                                "expected_net_reward_risk": round(float(costs["net_reward_risk"]), 4),
                                "research_entry_evidence": entry_evidence(current, at, sign)}
                    recent = current.loc[current.index < at].tail(20)
                    allocation = {"entry": at.isoformat(),
                                  "entry_quote": float(candle.open), "entry_fill": float(fill),
                                  "stop": float(signal.stop_loss), "target": float(signal.take_profit),
                                  "lot": instrument.lot_size, "favorable_pct": 0.0,
                                  "turnover": float((recent.close * recent.volume).sum()),
                                  "volatility_pct": float(recent.close.pct_change().std(ddof=0) * 100)}
                    exit_next = None
                elif at > proposed:
                    pending = proposed, signal, sign * (favorable - signal.entry_price) >= 0

            if position is None:
                continue
            reason = exit_next
            if sign * (candle.open - signal.stop_loss) <= 0:
                reason = "stop"
            elif reason is None and sign * (candle.open - signal.take_profit) >= 0:
                reason = "target"
            if reason:
                trade = paper_round_trip(quantity, fill, candle.open, buy=buy,
                                         slippage=slippage, fee_estimator=fee)
                closed = dict(position, exit=stamp(at), result=reason, net=round(trade["net_pnl"], 2))
                allocation["exit_quote"] = float(candle.open)
                allocation["exit"] = at.isoformat()
                allocation["favorable_pct"] = max(allocation["favorable_pct"],
                                                   sign * (candle.open / fill - 1) * 100)
                entry_at = india_time(allocation["entry"])
                lead = current.loc[entry_at - timedelta(minutes=15):entry_at - timedelta(minutes=1)]
                prior_move = (100 * sign * (lead.iloc[-1].close / lead.iloc[0].open - 1)
                              if len(lead) == 15 else None)
                setup = position["research_entry_evidence"] or {}
                condition = ("breakout_with_rvol_1_25" if setup.get("breakout")
                             and (setup.get("relative_volume") or 0) >= 1.25 else "other_setup")
                parts = Counter(leg_costs(quantity, fill, not buy))
                parts.update(leg_costs(quantity, trade["exit_fill_price"], buy))
                parts["entry_slippage"] = quantity * abs(fill - allocation["entry_quote"])
                parts["exit_slippage"] = quantity * abs(candle.open - trade["exit_fill_price"])
                parts["broker_reference_gross"] = quantity * sign * (candle.open - allocation["entry_quote"])
                closed["entry_economics"] = {
                    "costs": dict(parts), "prior_move_pct": prior_move,
                    "prior_move_cohort": ("prior_move_unknown" if prior_move is None else
                                          "prior_move_ge_0_6" if prior_move >= .6 else "prior_move_lt_0_6"),
                    "entry_condition": condition,
                    "after_entry_favorable_pct": max(0.0, (
                        (1 + sign * allocation["favorable_pct"] / 100)
                        * (1 - sign * slippage) - 1) * sign * 100),
                }
                break
            adverse = candle.low if buy else candle.high
            favorable = candle.high if buy else candle.low
            if sign * (adverse - signal.stop_loss) > 0:
                allocation["favorable_pct"] = max(allocation["favorable_pct"],
                                                   sign * (favorable / fill - 1) * 100)
            stop = sign * (adverse - signal.stop_loss) <= 0
            target = sign * (favorable - signal.take_profit) >= 0
            exit_next = "stop" if stop else "target" if target else None

        if position and not closed:
            trade = paper_round_trip(quantity, fill, current.iloc[-1].close, buy=buy,
                                     slippage=slippage, fee_estimator=fee)
            closed = dict(position, result="open_at_cutoff", marked_net=round(trade["net_pnl"], 2))
            allocation["exit_quote"] = float(current.iloc[-1].close)
        output[name] = dict(first_setup=first_setup, checks=dict(checks),
                            failed_predicates=dict(failed_predicates), trade=closed,
                            allocation=allocation if closed else None)
    return output


def compare(market, picks, reasons, universe):
    onset = market["detected_at"]
    events = sorted((india_time(at), direction) for at, direction in picks if direction in {"LONG", "SHORT"})
    before = [event for event in events if onset and event[0] < india_time(onset)]
    first = events[0] if events else (None, None)
    return {
        "in_trading_universe": universe,
        "first_shortlist_at": first[0].isoformat() if first[0] else None, "first_shortlist_direction": first[1],
        "before_detection": bool(before) if onset else None,
        "correct_before_detection": before[-1][1] == market["direction"] if before else None,
        "first_direction_matches": first[1] == market["direction"] if first[0] else None,
        "late": bool(events and not before) if onset else None,
        "synthetic_rejection_reasons": dict(reasons),
    }



def score_shortlist(candidates, frames, instrument_for, start, end):
    observations = []
    for pick in candidates:
        symbol, direction = pick["symbol"], pick["direction"]
        if symbol not in frames or direction not in {"LONG", "SHORT"}:
            continue
        movement = market_window(frames[symbol], start, end)
        if movement is None:
            continue
        alternatives = replay(frames[symbol], instrument_for(symbol), start, end)
        offers = [(name, result["trade"]) for name, result in alternatives.items()
                  if result["trade"] and result["trade"]["side"] == direction]
        chosen = min(offers, key=lambda item: (item[1]["entry"], item[0]), default=None)
        observations.append({
            "symbol": symbol, "direction": direction, "sustained_move": movement["detected_at"] is not None,
            "direction_correct": direction == movement["direction"] if movement["move_pct"] else None,
            "trade": {"strategy": chosen[0], **chosen[1]} if chosen else None,
        })
    closed_by_exit = defaultdict(float)
    closed = []
    for row in observations:
        trade = row["trade"]
        if trade and "net" in trade:
            closed.append(trade["net"])
            closed_by_exit[trade["exit"]] += trade["net"]
    gross_profit = sum(net for net in closed if net > 0)
    gross_loss = -sum(net for net in closed if net < 0)
    equity = peak = drawdown = 0.0
    for _, net in sorted(closed_by_exit.items()):
        equity += net
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "selected": len(candidates), "scored": len(observations),
        "correct_direction": sum(row["direction_correct"] is True for row in observations),
        "sustained_correct": sum(row["direction_correct"] is True and row["sustained_move"]
                                 for row in observations),
        "closed": len(closed), "positive_closed": sum(net > 0 for net in closed),
        "closed_net_inr": round(sum(closed), 2), "observations": observations,
        "negative_closed": sum(net < 0 for net in closed),
        "net_expectancy_inr": round(sum(closed) / len(closed), 2) if closed else None,
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else None,
        "closed_trade_drawdown_inr": round(drawdown, 2) if closed else None,
    }


def compare_shortlists(previous, batches, frames, instrument_for, end):
    if not previous or not previous.get("ready_at"):
        return {"status": "WAITING_FOR_ARCHIVED_SHORTLIST"}
    ready, end = india_time(previous["ready_at"]), india_time(end)
    start = ready.replace(second=0, microsecond=0) + timedelta(
        minutes=5 - ready.minute % 5)
    if ready.date() != end.date() or end - start < timedelta(minutes=5):
        return {"status": "INSUFFICIENT_FORWARD_WINDOW"}
    active = max((batch for batch in batches if india_time(batch["ready_at"]) <= ready
                  and batch.get("status", "RESEARCH_COMPLETE") == "RESEARCH_COMPLETE"),
                 key=lambda batch: india_time(batch["ready_at"]), default=None)
    if active is None or ready - india_time(active["ready_at"]) > timedelta(minutes=20):
        return {"status": "NO_CONTEMPORANEOUS_NIFTY50_BATCH"}
    size = min(len(active["candidates"]), len(previous["candidates"]))
    if size == 0:
        return {"status": "NO_MATCHED_CANDIDATES", "nifty50_selected": len(active["candidates"]),
                "nifty200_selected": len(previous["candidates"])}
    return {
        "status": "SCORED", "start": start.isoformat(), "end": end.isoformat(),
        "nifty50_learning_ids": active.get("learning_ids"),
        "nifty200_learning_ids": previous.get("learning_ids"),
        "nifty200_source": previous.get("source", "VERIFIED_PUBLIC_AI"),
        "nifty50": score_shortlist(active["candidates"][:size], frames, instrument_for, start, end),
        "nifty200": score_shortlist(previous["candidates"][:size], frames, instrument_for, start, end),
        "scope": "Equal-ranked list sizes, shared forward window, identical replay rules. Observational comparison.",
    }


def recurring_metrics(audits):
    dimensions = {key: Counter() for key in ("stock", "strategy", "sector", "time_of_day", "rejection_reason")}
    missed = {}
    friction = {}
    effectiveness = defaultdict(Counter)
    for item in audits:
        market = item.get("real_market", {}).get("examples", {})
        day = india_time(item["cutoff"]).date().isoformat()
        for trade in item["counterfactual"]["profitable_examples"]:
            signature = (day, trade["symbol"], trade["entry"], trade["exit"], trade["side"])
            if signature in missed:
                continue
            missed[signature] = trade["net"]
            row = market.get(trade["symbol"], {})
            dimensions["stock"][trade["symbol"]] += 1
            dimensions["strategy"][trade["strategy"]] += 1
            dimensions["sector"][row.get("sector") or "unattributed"] += 1
            hour, minute = trade["entry"].split(":")
            dimensions["time_of_day"][f"{hour}:{'00' if int(minute) < 30 else '30'}"] += 1
            tags = row.get("synthetic_rejection_reasons", {})
            if not trade["in_trading_universe"]:
                tags = {"OUTSIDE_EXECUTION_UNIVERSE": True}
            for reason in tags or {"NO_RECORDED_SYNTHETIC_REJECTION": True}:
                dimensions["rejection_reason"][reason] += 1
        for symbol, row in market.items():
            trade = row.get("first_modeled_trade")
            if trade and trade["result"] == "target" and trade.get("net", 0) < 0:
                friction[(day, symbol, trade["entry"], trade["exit"], trade["side"])] = -trade["net"]
        comparison = item.get("shortlist_comparison", {})
        if comparison.get("status") == "SCORED":
            for arm in ("nifty50", "nifty200"):
                ids = comparison.get(f"{arm}_learning_ids")
                cohort = ("local_market_only" if arm == "nifty200"
                          and comparison.get("nifty200_source") == "LOCAL_MARKET_ONLY"
                          else "untracked" if ids is None else "with_learning" if ids else "without_learning")
                result = comparison[arm]
                bucket = effectiveness[f"{arm}_{cohort}"]
                bucket["windows"] += 1
                for metric in ("selected", "scored", "correct_direction", "sustained_correct", "closed",
                               "positive_closed", "closed_net_inr"):
                    bucket[metric] += result[metric]
    for result in effectiveness.values():
        if result["scored"]:
            result["direction_accuracy_pct"] = round(100 * result["correct_direction"] / result["scored"], 2)
    return {
        "missed_examples": len(missed), "modeled_independent_net_inr": round(sum(missed.values()), 2),
        "recurring_by": dimensions, "potentially_avoidable_modeled_loss_inr": round(sum(friction.values()), 2),
        "potentially_avoidable_examples": len(friction), "ai_learning_effectiveness": effectiveness,
        "scope": "Avoidable-loss proxy counts modeled target exits with negative net P&L. "
                 "Research cohorts are observational and require comparable samples before judging improvement.",
    }



def generate_shadow(symbols, root, key, diagnostics):
    requested = datetime.now(IST)
    receipt = audit_learning_receipt(requested, root)
    learning_ids = receipt["ids"] if receipt else []
    ranked = research_candidates(
        symbols, requested, api_key=key.read_text(encoding="utf-8").strip(), capital_context={},
        verify_evidence_time=True, opportunity_audit=True, diagnostics=diagnostics,
        validated_guidance=[GUIDANCE[name] for name in learning_ids],
    )
    return {"status": "VERIFIED" if ranked else "NO_VERIFIED_CANDIDATES",
            "requested_at": requested.isoformat(), "ready_at": datetime.now(IST).isoformat(),
            "source": "VERIFIED_PUBLIC_AI", "learning_ids": learning_ids,
            "learning_receipt": receipt, "candidates": ranked}


def local_shadow(market, symbols, cutoff, ready):
    """Rank completed-window price and volume observations entirely locally."""
    candidates = []
    for symbol in sorted(symbols & market.keys()):
        row = market[symbol]
        relative = row.get("relative_to_nifty_pct_points")
        volume = row["relative_volume"]
        if (relative is None or volume is None or volume < 1.25
                or not (row["breakout_at"] or row["detected_at"]) or abs(relative) < 0.35
                or (relative > 0) != (row["direction"] == "LONG")):
            continue
        quality = abs(relative) * min(volume, 3)
        candidates.append({"symbol": symbol, "direction": row["direction"], "quality": round(quality, 3)})
    ranked = sorted(candidates, key=lambda row: (-row["quality"], row["symbol"]))[:25]
    return {"status": "LOCAL_MARKET_ONLY", "source": "LOCAL_MARKET_ONLY",
            "input_cutoff": cutoff.isoformat(), "ready_at": ready.isoformat(),
            "learning_ids": None, "candidates": ranked}



def disposition(row, trade, filled):
    if filled:
        return "SYNTHETIC_ORDER_FILLED"
    if not row["in_trading_universe"]:
        return "OUTSIDE_EXECUTION_UNIVERSE"
    if row["first_shortlist_at"] is None:
        return "NOT_SELECTED"
    if row["late"]:
        return "SHORTLISTED_AFTER_MOVE"
    if row["first_direction_matches"] is False:
        return "DIRECTION_MISMATCH"
    if row["synthetic_rejection_reasons"]:
        return "SYNTHETIC_STRATEGY_OR_RISK_REJECTION"
    if not trade:
        return "NO_EXECUTABLE_SETUP"
    return "NO_RECORDED_SYNTHETIC_FILL"


def confirmed_miss(example):
    evidence = example.get("research_entry_evidence") or {}
    volume = evidence.get("relative_volume")
    # The current archived entry-evidence schema independently corroborates ORB/VWAP only.
    return (example["strategy"] == "orb_vwap"
            and example["disposition"] == "NO_RECORDED_SYNTHETIC_FILL"
            and example["in_trading_universe"] and example["shortlisted_before_detection"]
            and evidence.get("breakout") is True and volume is not None
            and volume >= CONFIG.volume_spike_threshold)


def open_position_shadow(path, cutoff, *, stop_gap_stress=False):
    """Replay fixed, recorded fills on the local minute-price model without dispatching orders."""
    cutoff = india_time(cutoff)
    start = datetime.combine(cutoff.date(), time(9, 15), IST)
    end = cutoff.astimezone(UTC).isoformat()
    provider = MockProvider({}, synthetic_india=True, india_stop_gap_stress=stop_gap_stress)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        instruments = {row["instrument_id"]: instrument_from_row(dict(row)) for row in
                       db.execute("SELECT * FROM instruments WHERE market='IN'")}
        entries = db.execute("""
            SELECT f.fill_id,f.instrument_id,f.side,f.quantity,f.price,f.fee,f.timestamp,s.strategy,s.payload
            FROM fills f JOIN orders o USING(client_order_id) JOIN signals s USING(signal_id)
            WHERE f.timestamp >= ? AND f.timestamp < ? AND o.trade_intent IN ('BUY','SHORT_SELL')
            ORDER BY f.timestamp,f.fill_id
        """, (start.astimezone(UTC).isoformat(), end)).fetchall()
        booked_close = [(ledger_time(closed), json.loads(raw)) for closed, raw in db.execute(
            "SELECT closed_at,payload FROM paper_outcomes WHERE closed_at >= ? AND closed_at < ? AND known_at < ?",
            (start.astimezone(UTC).isoformat(), end, end))]
        results = []
        for row in entries:
            signal = json.loads(row["payload"])
            target, stop = signal.get("take_profit"), signal.get("stop_loss")
            if target is None or stop is None:
                continue
            instrument = instruments[row["instrument_id"]]
            entered = ledger_time(row["timestamp"])
            buy = row["side"] == "BUY"
            sign = 1 if buy else -1
            # Exclude the still-forming cutoff minute. Earlier exits consume no future observations.
            minutes = pd.date_range(pd.Timestamp(entered).ceil("min"), cutoff.replace(second=0, microsecond=0),
                                    freq="min", inclusive="left")
            quotes = [(at, provider._synthetic_sample(instrument, at)[0]) for at in minutes]
            if not quotes:
                continue
            closed_at, actual = next(((closed, outcome) for closed, outcome in booked_close
                                      if row["fill_id"] in (outcome.get("fill_ids") or ())), (None, None))

            def net(price):
                filled = price * (1 - sign * .002)
                return round(sign * (filled - row["price"]) * row["quantity"] - row["fee"]
                             - fee(row["quantity"], filled, buy), 2)

            def replay_exit(cap):
                for at, quote in quotes:
                    reason = ("STOP" if sign * (quote - stop) <= 0 else
                              "TARGET" if sign * (quote - target) >= 0 else
                              "MAX_HOLD" if cap and at >= entered + timedelta(minutes=cap) else
                              "SESSION_FLATTEN" if at.time() >= time(15, 20) else None)
                    if reason:
                        return {"status": reason, "at": at.isoformat(), "net_inr": net(quote)}
                return {"status": "OPEN_AT_CUTOFF", "marked_net_inr": net(quotes[-1][1])}

            mark = quotes[-1][1]
            marked_net = net(mark)
            reward, risk = net(target) - marked_net, marked_net - net(stop)
            baseline = replay_exit(None)
            history = provider.get_ohlcv(instrument, "5m", start, cutoff)
            completed = history.loc[history.index + BAR <= cutoff]
            thesis = "UNVERIFIED_FOR_STRATEGY"
            if row["strategy"] == "orb_vwap" and not completed.empty and completed.volume.sum() > 0:
                typical = (completed.high + completed.low + completed.close) / 3
                vwap = float((typical * completed.volume).sum() / completed.volume.sum())
                thesis = ("VWAP_SIDE_HELD" if sign * (completed.close.iloc[-1] - vwap) > 0
                          else "VWAP_SIDE_LOST")
            row_data = {"instrument_id": row["instrument_id"], "entry_at": entered.isoformat(),
                        "fill_id": row["fill_id"], "quantity": row["quantity"], "entry_price": row["price"],
                        "strategy": row["strategy"], "capital_inr": round(row["price"] * row["quantity"], 2),
                        "minutes_held_at_cutoff": round((cutoff - entered).total_seconds() / 60, 2),
                        "actual_closed_net_inr": actual.get("net_pnl") if actual else None,
                        "entry_thesis": thesis,
                        "bracket_intact_at_cutoff": sign * (mark - stop) > 0 and sign * (target - mark) > 0,
                        "remaining_reward_risk": round(reward / risk, 4) if risk > 0 and reward >= 0 else None,
                        "exit_now_marked_net_inr": marked_net, "existing_bracket_shadow": baseline,
                        "hold_caps_shadow": {str(cap): replay_exit(cap) for cap in (30, 60, 90, 120)}}
            path_before_actual_exit = [net(quote) for at, quote in quotes if closed_at is None or at < closed_at]
            actual_or_mark = actual.get("net_pnl") if actual else marked_net
            favorable = max([0.0, *path_before_actual_exit, actual_or_mark])
            row_data.update(
                max_favorable_net_inr=round(favorable, 2),
                gave_back_net_inr=round(favorable - actual_or_mark, 2),
                profit_booking_policies=profit_booking_replay(
                    quotes, entry=row["price"], quantity=row["quantity"], entry_fee=row["fee"],
                    buy=buy, lot=instrument.lot_size, stop=stop, target=target, fee=fee),
                stress_risk_quantity_at_starting_equity=conservative_quantity(
                    entry=row["price"], stop=stop, approved=row["quantity"], lot=instrument.lot_size,
                    buy=buy, risk_budget=100_000 * LIMITS.risk_per_trade_pct),
            )
            if len(quotes) >= 31:
                momentum = sign * (mark / quotes[-16][1] - 1) * 100
                previous = sign * (quotes[-16][1] / quotes[-31][1] - 1) * 100
                row_data.update(momentum_15m_pct=round(momentum, 4), prior_momentum_15m_pct=round(previous, 4),
                                capital_occupied_without_net_gain=marked_net <= 0 and baseline["status"] == "OPEN_AT_CUTOFF")
            results.append(row_data)
    return {"scope": "Recorded synthetic entries; independent minute-sampled shadow exits. Open marks are not closed P&L.",
            "positions_and_replays": results, "profit_booking_summary": policy_statistics(results, india_time),
            "ai_position_exit_comparison": "UNAVAILABLE_WITHOUT_TIMESTAMPED_POSITION_REVIEWS"}


def research_receipts(batches, frames, instrument_for, start, cutoff):
    start, cutoff = india_time(start), india_time(cutoff)
    records = []
    for batch in batches:
        ready = india_time(batch["ready_at"])
        first = ready.replace(second=0, microsecond=0) + timedelta(minutes=5 - ready.minute % 5)
        horizon = first + timedelta(minutes=15)
        if ready < start - timedelta(minutes=25):
            continue
        row = dict(batch)
        if row["learning_ids"] is None:
            row["learning_use"] = "UNINSTRUMENTED"
        elif row["learning_ids"]:
            row["learning_use"] = "SNAPSHOT_RECORDED" if row.get("learning_receipt") else "IDS_ONLY"
        else:
            row["learning_use"] = "NO_VALIDATED_GUIDANCE"
        row["forward_result"] = None
        if start < horizon <= cutoff and batch["status"] == "RESEARCH_COMPLETE":
            row["forward_window"] = {"start": first.isoformat(), "end": horizon.isoformat()}
            row["forward_result"] = score_shortlist(batch["candidates"], frames, instrument_for, first, horizon)
        records.append(row)
    return records



def allocation_shortlist(reports, start):
    for past in reversed(list(reports)):
        snapshot = past.get("nifty200_shadow", {})
        if (past.get("measurement") == "SCHEDULED_AUDIT" and past.get("available_at")
                and india_time(past["available_at"]) <= start
                and snapshot.get("ready_at") and india_time(snapshot["ready_at"]) <= start):
            return {item["symbol"] for item in snapshot["candidates"]}
    return set()


def audit(args, cutoff, *, reconstruction=False, market_data=None):
    cutoff = india_time(cutoff)
    root = args.output
    start = cutoff - timedelta(minutes=15 if cutoff.time() == time(15, 30) else 30)
    day = cutoff.date().isoformat()
    shadow_path = args.ledger.parent / f"india-ai-trade-review-{day}.jsonl"
    counts, reasons, reasons_by_symbol, strategies, picks, instruments, filled_symbols, batches = ledger_data(
        args.ledger, start, cutoff, shadow_path)
    reviewer = reviewer_audit(args.ledger, shadow_path, start, cutoff)
    startup_path = shadow_path.with_suffix(".startup-status.json")
    if startup_path.is_file():
        try:
            startup = json.loads(startup_path.read_text(encoding="utf-8-sig"))
            if startup.get("session") == day and india_time(startup["checked_at"]) <= cutoff:
                reviewer["observer_startup"] = startup
        except (KeyError, OSError, ValueError):
            reviewer["observer_startup"] = {"status": "INVALID_STARTUP_REPORT"}
    position_shadow = open_position_shadow(args.ledger, cutoff)
    try:
        reviewer["independent_replay"] = compare_session(
            args.ledger, shadow_path, cutoff.date(), cutoff=cutoff, pair_only=True)
    except (DataQualityError, sqlite3.Error, ValueError) as exc:
        reviewer["independent_replay"] = {"status": "UNAVAILABLE", "error": type(exc).__name__}
    try:
        if market_data is None:
            indexes = constituents()
            frames, tokens, errors = kite_frames(args.env_file, set(indexes[200]), cutoff,
                                                 root / f"instruments-{day}.json")
        else:
            indexes, frames, tokens, errors = market_data
            frames = {symbol: frame.loc[frame.index < cutoff] for symbol, frame in frames.items()}
    except KiteConnectError as exc:
        frames, tokens, errors = {}, {}, {"provider": exc.code}
    market = {}
    for symbol, frame in frames.items():
        observation = market_window(frame, start, cutoff)
        if observation:
            market[symbol] = observation

    coverage = {str(size): sum(s in market for s in symbols) for size, symbols in indexes.items()}
    complete = coverage["200"] == 200
    ranks = {}
    for size, symbols in indexes.items():
        seen = [s for s in symbols if s in market]
        ranks[str(size)] = {
            "gainers": sorted((s for s in seen if market[s]["move_pct"] > 0),
                              key=lambda s: (-market[s]["move_pct"], s))[:10],
            "losers": sorted((s for s in seen if market[s]["move_pct"] < 0),
                             key=lambda s: (market[s]["move_pct"], s))[:10],
        }
    sector_moves = defaultdict(list)
    benchmark = market.get("NIFTY 50", {}).get("move_pct")
    for symbol, row in market.items():
        if benchmark is not None:
            row["relative_to_nifty_pct_points"] = round(row["move_pct"] - benchmark, 3)
        if symbol in indexes[200]:
            sector_moves[indexes[200][symbol]["Industry"]].append(row["move_pct"])
    sectors = sorted(({"industry": key, "sample_size": len(values),
                       "median_move_pct": round(float(pd.Series(values).median()), 3)}
                      for key, values in sector_moves.items()),
                     key=lambda row: (-row["median_move_pct"], row["industry"]))
    focus = {s for rank in ranks.values() for side in rank.values() for s in side}
    volume = sorted((s for s in market if s in indexes[200] and (market[s]["relative_volume"] or 0) >= 2),
                    key=lambda s: (-market[s]["relative_volume"], s))[:10]
    focus.update(volume)
    shortlisted_in_window = sorted({symbol for symbol, records in picks.items() if any(
        start <= india_time(at) < cutoff for at, _ in records)})
    focus.update(set(shortlisted_in_window) & market.keys() & indexes[200].keys())

    def instrument_for(symbol):
        if symbol in instruments:
            return instruments[symbol]
        return replace(instruments["INFY"], symbol=symbol, instrument_id=f"XNSE:{symbol}",
                       name=symbol, tick_size=float(tokens[symbol]["tick_size"]),
                       lot_size=int(tokens[symbol]["lot_size"]), provider_symbol=symbol,
                       exchange_symbol=symbol, sector=indexes[200][symbol]["Industry"])

    examples = {}
    patterns = Counter()
    for symbol in sorted(focus):
        row = market[symbol]
        membership = next(size for size in indexes if symbol in indexes[size])
        decision = compare(row, picks[symbol], reasons_by_symbol[symbol], membership == 50)
        if decision["in_trading_universe"] and row["detected_at"]:
            if not decision["first_shortlist_at"]:
                patterns["discovery_gap"] += 1
            if decision["late"]:
                patterns["late_shortlist"] += 1
            if decision["first_direction_matches"] is False:
                patterns["direction_mismatch"] += 1
        simulations = replay(frames[symbol], instrument_for(symbol), start, cutoff)
        candidates = [(name, result["trade"]) for name, result in simulations.items() if result["trade"]]
        # Deduplicate alternatives using chronology and a stable strategy tie-break, not realized P&L.
        chosen = min(candidates, key=lambda item: (item[1]["entry"], item[0]), default=None)
        if chosen and chosen[1].get("net", 0) < 0 and chosen[1]["result"] == "target":
            patterns["execution_friction"] += 1
        examples[symbol] = {"index": membership, "sector": indexes[200][symbol]["Industry"],
                            **row, **decision, "replay": simulations,
                            "first_modeled_trade": {"strategy": chosen[0], **chosen[1]} if chosen else None,
                            "disposition": disposition(decision, chosen, symbol in filled_symbols)}

    news = []
    news_status = "NO_ARCHIVED_PUBLIC_EVIDENCE" if reconstruction else "UNAVAILABLE"
    diagnostics = Counter()
    shortlist = {"status": "UNAVAILABLE", "ready_at": None, "candidates": []}
    prior_reports = [item for item in reports_for_day(root, day)
                     if item.get("available_at") and india_time(item["cutoff"]) < cutoff
                     and india_time(item["available_at"]) <= cutoff]
    previous = prior_reports[-1].get("nifty200_shadow") if prior_reports else None
    if not previous:
        try:
            previous = json.loads((root / f"shadow-seed-{day}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    if previous and previous.get("ready_at") and india_time(previous["ready_at"]) >= cutoff:
        previous = None
    comparison = compare_shortlists(previous, batches, frames, instrument_for, cutoff)
    key = args.ai_key_file
    if not reconstruction and market and key.is_file() and cutoff.time() < time(15, 30):
        try:
            # The symbol list is the official public roster. No market candles, mover rankings or ledger data leave here.
            shortlist = generate_shadow(set(indexes[200]), root, key, diagnostics)
            ranked = shortlist["candidates"]
            news = [dict(item, sources=[source for source in item["sources"] if
                    start <= india_time(source["observed_at"]) <= cutoff])
                    for item in ranked if all(
                        india_time(source["observed_at"]) <= cutoff for source in item["sources"])]
            news = [item for item in news if item["sources"]]
            diagnostics["verified_candidates_in_audit_window"] = len(news)
            news_status = "VERIFIED_PUBLIC_CITATIONS" if news else "NO_VERIFIED_CITATIONS"
        except RuntimeError as exc:
            news_status = "PUBLIC_RESEARCH_ERROR"
            if str(exc).startswith("Public research request failed with HTTP 429"):
                diagnostics["openai_http_429"] += 1
        except (ValueError, OSError):
            news_status = "PUBLIC_RESEARCH_ERROR"
    if not reconstruction and complete and cutoff.time() < time(15, 30) and not shortlist["candidates"]:
        shortlist = local_shadow(market, set(indexes[200]), cutoff, datetime.now(IST))
    missed = []
    losses = []
    unconfirmed = []
    predicate_counts = defaultdict(Counter)
    disposition_counts = Counter()
    regime_strategy = defaultdict(Counter)
    for symbol, row in examples.items():
        trade = row["first_modeled_trade"]
        disposition_counts[row["disposition"]] += 1
        if trade and trade.get("net", 0) > 0 and symbol not in filled_symbols:
            example = {"symbol": symbol, **trade, "in_trading_universe": row["in_trading_universe"],
                       "shortlisted_before_detection": row["before_detection"],
                       "disposition": row["disposition"]}
            if confirmed_miss(example):
                missed.append(example)
            else:
                unconfirmed.append(example)
        if trade and trade.get("net", 0) < 0:
            losses.append({"symbol": symbol, **trade, "disposition": row["disposition"]})
        for strategy, result in row["replay"].items():
            predicate_counts[strategy].update(result.get("failed_predicates", {}))
            if (closed := result["trade"]) and "net" in closed:
                regime_strategy[strategy]["closed"] += 1
                regime_strategy[strategy]["positive"] += int(closed["net"] > 0)
                regime_strategy[strategy]["net"] += closed["net"]
    entry_summary = modeled_entry_summary(
        (symbol, row["first_modeled_trade"]) for symbol, row in examples.items()
        if row["first_modeled_trade"]
    )
    return {
        "window_start": start.isoformat(), "cutoff": cutoff.isoformat(),
        "available_at": datetime.now(IST).isoformat(),
        "measurement": "RETROSPECTIVE_CUTOFF_RECONSTRUCTION" if reconstruction else "SCHEDULED_AUDIT",
        "ai_trade_reviewer": reviewer,
        "open_position_shadow": position_shadow,
        "real_market_price_bands": price_bands(market.values(), fee),
        "entry_economics": entry_summary,
        "synthetic_costs_through_cutoff": booked_costs(
            args.ledger, utc_bound(cutoff.replace(hour=9, minute=15)), utc_bound(cutoff)),
        "status": "COMPLETE" if complete else "PARTIAL_MARKET_COVERAGE",
        "nifty200_shadow": shortlist,
        "shortlist_comparison": comparison,
        "research_requests": research_receipts(batches, frames, instrument_for, start, cutoff),
        "synthetic": {"counts": counts, "rejections": dict(reasons), "strategies": strategies,
                      "shortlisted_symbols": shortlisted_in_window,
                      "shortlisted_without_market_coverage": sorted(set(shortlisted_in_window) - market.keys()),
                      "shadow_journal_present": shadow_path.exists()},
        "real_market": {"coverage": coverage, "errors": errors, "rankings": ranks, "examples": examples,
                        "volume_spikes": volume, "nifty_move_pct": benchmark, "industry_rotation": sectors,
                        "public_news_status": news_status, "public_news": news,
                        "public_evidence_diagnostics": diagnostics},
        "counterfactual": {"profitable_examples": missed,
                           "unconfirmed_profitable_examples": unconfirmed,
                           "losing_examples": losses, "disposition_counts": disposition_counts,
                           "illustrative_net_inr": round(sum(item["net"] for item in missed), 2),
                           "scope": "Independent first entry per symbol. Candidate list is retrospective. "
                                    "20 bps each leg plus fees. Closed only. No portfolio-level P&L claim."},
        "learning": {"sample_counts": dict(patterns), "recommendations": [GUIDANCE[key] for key in patterns],
                     "shadow_failed_predicates": {name: dict(counts) for name, counts in predicate_counts.items()},
                     "benchmark_context": ("unavailable" if benchmark is None else "up" if benchmark >= 0.25
                                           else "down" if benchmark <= -0.25 else "flat"),
                     "strategy_examples_by_benchmark_context": regime_strategy,
                     "scope": "Local descriptive findings only. Strategy changes require independent validation."},
    }


def reports_for_day(root, day):
    for path in sorted(root.glob(f"audit-{day}-*.json")):
        yield json.loads(path.read_text(encoding="utf-8"))


def observed_learning(root, as_of):
    path = root / f"learning-evidence-{as_of.date()}-midday.json"
    if not path.exists():
        return None
    evidence = json.loads(path.read_text(encoding="utf-8"))
    available_at = evidence.get("available_at")
    return evidence if available_at and india_time(available_at) <= as_of else None


def close_findings(audits):
    totals = defaultdict(Counter)
    receipts = {}
    covered = set()
    sources = Counter()
    for item in audits:
        for receipt in item.get("research_requests", []):
            existing = receipts.get(receipt["run_id"])
            if existing is None or receipt["forward_result"] is not None:
                receipts[receipt["run_id"]] = receipt
        market = item["real_market"]
        sources.update(market.get("public_evidence_diagnostics", {}))
        benchmark = market.get("nifty_move_pct")
        regime = item["learning"].get("benchmark_context", "unavailable")
        for symbol, row in market["examples"].items():
            trade = row["first_modeled_trade"]
            if not trade or "net" not in trade:
                continue
            signature = (symbol, trade["entry"], trade["exit"], trade["side"])
            if signature in covered:
                continue
            covered.add(signature)
            group = totals[(trade["strategy"], regime)]  # Grouped by the observed audit-window benchmark.
            group["closed"] += 1
            group["wins"] += trade["net"] > 0
            group["after_cost_net"] += trade["net"]
            if benchmark is not None and row.get("relative_volume") is not None and row.get("breakout_at"):
                aligned = (trade["side"] == row["direction"]
                           and abs(row.get("relative_to_nifty_pct_points", 0)) >= 0.35
                           and row["relative_volume"] >= 1.25)
                if aligned:
                    group["relative_strength_breakout_examples"] += 1
                    group["relative_strength_breakout_net"] += trade["net"]
    groups = [{"strategy": strategy, "benchmark_context": regime, **row,
               "net_expectancy": round(row["after_cost_net"] / row["closed"], 2)}
              for (strategy, regime), row in totals.items()]
    groups.sort(key=lambda row: (-row["net_expectancy"], row["strategy"], row["benchmark_context"]))
    request_quality = defaultdict(Counter)
    for receipt in receipts.values():
        result = receipt["forward_result"]
        if result is None:
            continue
        bucket = request_quality[receipt["learning_use"]]
        bucket["requests"] += 1
        for metric in ("selected", "scored", "correct_direction", "sustained_correct",
                       "closed", "positive_closed", "closed_net_inr"):
            bucket[metric] += result[metric]
    return {
        "strategy_conditions": groups, "research_requests": list(receipts.values()),
        "learning_receipt_counts": Counter(row["learning_use"] for row in receipts.values()),
        "request_forward_quality_by_learning_use": request_quality,
        "public_citation_diagnostics": sources,
        "research_to_validate": [
            "Re-test relative strength with volume-confirmed breakouts on unseen sessions using only completed bars.",
            "Compare earlier and later entries with identical size, costs, bracket validation and no forced trades.",
            "Re-test news-driven signals only when both publication and any claimed price observation can be verified.",
        ],
        "interpretation": "Same-session retrospective samples are exploratory. Full-window benchmark and volume "
                          "labels describe observations and must not be used as historical entry inputs.",
    }


def close_text(report):
    metrics = report["cumulative_audit_metrics"]
    findings = report["close_findings"]
    lines = [
        f"India Market Opportunity Audit · {report['date']}",
        f"Data through {report.get('through', report['date'])}.",
        f"Coverage: {report['windows_recorded']}/{report['windows_expected']} windows captured. "
        f"{report['complete_market_windows']} with complete market coverage.",
        "",
        f"Real-market independent missed examples: {metrics['missed_examples']}. "
        f"Modeled after-cost net: INR {metrics['modeled_independent_net_inr']:.2f}.",
        "Potentially avoidable modeled loss (negative net despite a target exit): "
        f"INR {metrics['potentially_avoidable_modeled_loss_inr']:.2f}.",
        "",
        "Synthetic paper results from recorded audit windows",
        f"Executed orders: {report['synthetic']['counts'].get('executed_orders', 0)}. "
        f"Closed-trade net: INR {report['synthetic']['counts'].get('net_pnl', 0):.2f}.",
        "",
        "Observed strategy conditions (exploratory)",
    ]
    for row in findings["strategy_conditions"][:8]:
        lines.append(f"- {row['strategy']} · {row['benchmark_context']} benchmark · "
                     f"{row['closed']} closed examples · INR {row['net_expectancy']:.2f} net per example.")
    if not findings["strategy_conditions"]:
        lines.append("- No closed modeled examples to assess.")
    if costs := report.get("synthetic_costs"):
        lines += ["", "Synthetic ledger transaction costs",
                  f"- Fill reconciliation counts {costs['counts']}."]
        lines.extend(f"- {key} {value:.2f}." for key, value in costs["inr_or_labelled_bps"].items())
    if economics := report.get("entry_economics"):
        lines += ["", "Real-market candle replay entry economics"]
        lines.extend(
            f"- {key} recorded {value['positive_net']}/{value['closed']} positive closes, "
            f"INR {value['net_expectancy_inr']:.2f} per close and "
            f"{value['mean_favorable_pct']:.3f}% mean favorable movement after modeled slippage."
            for key, value in economics["conditions"].items()
        )
    lines += ["", "Research learning and matched-universe comparison"]
    lines.extend(f"- {key}: {value} requests." for key, value in findings["learning_receipt_counts"].items())
    for cohort, values in findings["request_forward_quality_by_learning_use"].items():
        lines.append(f"- {cohort}: {values['requests']} scored requests, {values['correct_direction']} of "
                     f"{values['scored']} selections matched direction, INR {values['closed_net_inr']:.2f} "
                     "closed modeled net.")
    for arm, values in metrics["ai_learning_effectiveness"].items():
        lines.append(f"- {arm}: {values['scored']} scored selections, {values['correct_direction']} "
                     f"direction matches, INR {values['closed_net_inr']:.2f} closed modeled net.")
    if not metrics["ai_learning_effectiveness"]:
        lines.append("- No scored matched-universe comparison yet.")
    if reviewer := report.get("ai_trade_reviewer"):
        lines += ["", "AI trade reviewer · synthetic paper only",
                  f"- Timely decisions: {reviewer['timely_decisions']}.",
                  f"- Matched decisions would withhold INR {reviewer['known_review_avoided_losses_inr']:.2f} "
                  f"in recorded losses and INR {reviewer['known_review_missed_winners_inr']:.2f} in recorded winners.",
                  f"- Observed WAIT delays: {reviewer['delayed_entries']}; "
                  f"proven later fills in the paired view: {reviewer['verified_delayed_fills']}."]
        for arm, values in reviewer.get("independent_replay", {}).get("portfolios", {}).items():
            metrics_arm = values.get("realized_metrics")
            if metrics_arm:
                lines.append(f"- {arm}: {metrics_arm['closed_trades']} closed, "
                             f"INR {metrics_arm['net_inr']:.2f} net, "
                             f"INR {metrics_arm['realized_drawdown_inr']:.2f} realized drawdown.")
        overrides = reviewer.get("independent_replay", {}).get("adaptive_strategy_overrides")
        if overrides is not None:
            lines.append(f"- Adaptive strategy substitutions at decision time {overrides}.")
    lines += ["", "Candidates for out-of-sample validation",
              *[f"- {item}" for item in findings["research_to_validate"]], "", findings["interpretation"]]
    return "\n".join(lines) + "\n"


def persist(root, report):
    cutoff = india_time(report["cutoff"])
    day = cutoff.date().isoformat()
    write_json(root / f"audit-{day}-{cutoff:%H%M}.json", report)
    latest = root / "latest.json"
    latest_cutoff = (india_time(json.loads(latest.read_text(encoding="utf-8"))["cutoff"])
                     if latest.exists() else cutoff)
    if latest_cutoff <= cutoff:
        write_json(latest, report)
    # Advisory prompts receive only static, allowlisted instructions after repeated evidence
    # across distinct complete windows. Symbols, numbers and outcomes are kept local.
    recurrence = Counter()
    history = [json.loads(path.read_text(encoding="utf-8"))
               for path in sorted(root.glob("audit-????-??-??-????.json"))[-70:]]
    for past in history:
        if past["status"] == "COMPLETE" and india_time(past["cutoff"]) <= max(latest_cutoff, cutoff):
            recurrence.update(past["learning"]["sample_counts"].keys())
    evidence = observed_learning(root, india_time(report["available_at"]))
    scoped_checks = set(evidence.get("advisory_checks", [])) if evidence else set()
    write_json(root / "learning.json", {
        "available_at": report["available_at"],
        "validated_checks": sorted(key for key in GUIDANCE if recurrence[key] >= 2 or key in scoped_checks),
        "local_price_allocation_development_artifacts": [
            path.name for path in sorted(root.glob("price-allocation-session-*.json"))[-10:]
        ],
        "local_price_allocation_evidence": [
            {"cutoff": past["cutoff"], "study": past["price_allocation_shadow"]}
            for past in history if past["status"] == "COMPLETE"
            and past.get("price_allocation_shadow", {}).get("version") == 2
            and past["measurement"] == "SCHEDULED_AUDIT"
        ],
    })
    write_json(root / "recurrence.json", recurring_metrics(history))
    if latest_cutoff <= cutoff and report.get("ai_trade_reviewer"):
        reviewer = report["ai_trade_reviewer"]
        write_json(root / f"reviewer-learning-{day}.json", {
            "available_at": report["available_at"], "cutoff": report["cutoff"],
            "scope": reviewer["scope"], "timely_decisions": reviewer["timely_decisions"],
            "matched_closed_baseline": reviewer["matched_closed_baseline"],
            "shadow": reviewer["hypothetical_ai_gated"], "risk_flag_cohorts": reviewer["risk_flag_cohorts"],
            "independent_replay": {name: arm.get("realized_metrics") for name, arm in
                                   reviewer["independent_replay"].get("portfolios", {}).items()},
            "discovery_review_metrics": reviewer["independent_replay"].get("discovery_review_metrics"),
            "observer_startup": reviewer.get("observer_startup"),
            "known_review_avoided_losses_inr": reviewer["known_review_avoided_losses_inr"],
            "known_review_missed_winners_inr": reviewer["known_review_missed_winners_inr"],
            "wait_analysis": reviewer["wait_analysis"],
            "learning": reviewer["learning"],
        })
    if cutoff.time() == time(15, 30):
        consolidated = consolidate_session(list(reports_for_day(root, day)), history, evidence)
        write_json(root / f"eod-{day}.json", consolidated)
        text_path = root / f"eod-{day}.txt"
        staging = text_path.with_suffix(".txt.tmp")
        staging.write_text(close_text(consolidated), encoding="utf-8")
        staging.replace(text_path)


def consolidate_session(audits, history, evidence):
    report = audits[-1]
    cutoff = india_time(report["cutoff"])
    counts = Counter()
    reasons = Counter()
    strategies = defaultdict(Counter)
    by_regime = defaultdict(lambda: defaultdict(Counter))
    for item in audits:
        counts.update(item["synthetic"]["counts"])
        reasons.update(item["synthetic"]["rejections"])
        for name, values in item["synthetic"]["strategies"].items():
            strategies[name].update(values)
        context = item["learning"].get("benchmark_context", "unavailable")
        for name, values in item["learning"].get("strategy_examples_by_benchmark_context", {}).items():
            by_regime[context][name].update(values)
    # Unique-shortlisted counts per interval cannot be added into a distinct daily count.
    counts.pop("unique_shortlisted", None)
    return {
        "date": cutoff.date().isoformat(), "through": report["cutoff"],
        "windows_recorded": len(audits), "windows_expected": 13,
        "complete_market_windows": sum(item["status"] == "COMPLETE" for item in audits),
        "synthetic": {"counts": counts, "rejections": reasons, "strategies": strategies},
        "real_market_strategy_examples_by_benchmark_context": by_regime,
        "cumulative_audit_metrics": recurring_metrics(audits),
        "rolling_audit_metrics": recurring_metrics(history),
        "close_findings": close_findings(audits),
        "midday_learning_evidence": evidence,
        "ai_trade_reviewer": report.get("ai_trade_reviewer"),
        "synthetic_costs": report.get("synthetic_costs_through_cutoff"),
        "entry_economics": modeled_entry_summary(
            (symbol, row["first_modeled_trade"]) for item in audits
            for symbol, row in item["real_market"]["examples"].items() if row["first_modeled_trade"]),
        "window_summaries": [{"cutoff": item["cutoff"], "status": item["status"],
                              "missed_examples": item["counterfactual"]["profitable_examples"],
                              "learning": item["learning"]} for item in audits],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, default=Path("outputs/india-multi-strategy-evaluation.db"))
    parser.add_argument("--env-file", type=Path, default=Path("C:/private/india/india.env"))
    parser.add_argument("--ai-key-file", type=Path, default=Path("secrets/New_apikEY"))
    parser.add_argument("--output", type=Path, default=Path("outputs/india-market-audit"))
    parser.add_argument("--seed-shadow", action="store_true", help="record one prospective public-only shortlist")
    parser.add_argument("--recover-cutoff", type=india_time, help="reconstruct a past audit using cutoff evidence")
    args = parser.parse_args()
    now = datetime.now(IST)
    if args.seed_shadow:
        if now.weekday() >= 5 or not time(9, 45) <= now.time() < time(15, 15):
            parser.error("The prospective seed requires an open India session.")
        args.output.mkdir(parents=True, exist_ok=True)
        path = args.output / f"shadow-seed-{now.date()}.json"
        if not path.exists():
            diagnostics = Counter()
            seed = generate_shadow(set(constituents()[200]), args.output, args.ai_key_file, diagnostics)
            write_json(path, dict(seed, public_evidence_diagnostics=diagnostics))
            print(seed["status"], len(seed["candidates"]), dict(diagnostics), flush=True)
        return
    cutoff = args.recover_cutoff or schedule(now)
    if args.recover_cutoff and (cutoff >= now or schedule(cutoff + timedelta(minutes=1)) != cutoff):
        parser.error("Recovery requires a past scheduled India audit cutoff.")
    if not cutoff or (not args.recover_cutoff and now >= cutoff + timedelta(minutes=15)):
        return
    args.output.mkdir(parents=True, exist_ok=True)
    name = f"audit-{cutoff.date()}-{cutoff:%H%M}.json"
    if (args.output / name).exists():
        return
    report = audit(args, cutoff, reconstruction=bool(args.recover_cutoff))
    persist(args.output, report)
    print(f"{report['status']} for {cutoff.isoformat()}: {report['real_market']['coverage']}", flush=True)


if __name__ == "__main__":
    main()



