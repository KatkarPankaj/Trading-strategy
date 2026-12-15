"""Compare entry, strategy and management policies on the same India paper shortlist stream."""

import argparse
from contextlib import closing
from datetime import date, datetime, timedelta
from functools import lru_cache
import json
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import gettempdir

from scripts.india_orb_compare import SESSION, Scenario, fee, run
from scripts.india_trade_review_shadow import open_readonly
from scripts.india_trade_shadow_replay import DAILY_LIMIT, viable_shadow_signals, write_report
from scripts.subscription_paper_close_learning import subscription_request
from stockmarket.api.bootstrap import instrument_from_row
from stockmarket.core.ai.historical_learning import saved_public_findings
from stockmarket.core.ai.market_audit_learning import subscription_learning
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.data.quality import completed_intraday_bars
from stockmarket.core.india_charges import paper_round_trip
from stockmarket.core.models import Signal, SignalSide, TradeIntent
from stockmarket.core.paper_worker import PaperWorkerLease
from stockmarket.core.strategies.india_intraday import INDIA_INTRADAY_SETUPS


STRATEGIES = ("orb_vwap", *INDIA_INTRADAY_SETUPS)
RATIOS = (.5, .75, 1., 1.5)


def inputs(ledger, days):
    sessions = {day: {"picks": [], "until": datetime.combine(day, SESSION.square_off, SESSION.zone),
                      "forward_start": datetime.combine(day, SESSION.market_open, SESSION.zone)}
                for day in days}
    with closing(open_readonly(ledger)) as db:
        instruments = {row["instrument_id"]: instrument_from_row(dict(row))
                       for row in db.execute("SELECT * FROM instruments WHERE market='IN'")}
        for row in db.execute("SELECT as_of, updated_at, payload FROM autonomous_research_runs"):
            shortlist = json.loads(row["payload"]).get("shortlist") or {}
            if shortlist.get("status") != "RESEARCH_COMPLETE":
                continue
            start = datetime.fromisoformat(row["as_of"]).astimezone(SESSION.zone)
            if start.date() not in sessions:
                continue
            ready = datetime.fromisoformat(shortlist.get("evaluated_at") or row["updated_at"])
            for candidate in shortlist["candidates"]:
                iid = candidate["instrument_id"]
                end = datetime.fromisoformat(candidate["expires_at"]) if candidate.get("expires_at") else (
                    start.replace(minute=start.minute // 15 * 15, second=0, microsecond=0) + timedelta(minutes=15))
                direction = {"BULLISH": "LONG", "BEARISH": "SHORT"}.get(
                    candidate.get("directional_bias"), candidate.get("direction", "BOTH"))
                if iid in instruments and ready < end and direction in {"LONG", "SHORT", "BOTH"}:
                    sessions[start.date()]["picks"].append((ready, end, iid, direction))
    for session in sessions.values():
        session["picks"] = sorted(set(session["picks"]))
        start, end = session["forward_start"], session["until"]
        session["observation_minutes"] = {start + timedelta(minutes=i)
                                          for i in range(int((end - start).total_seconds() // 60) + 1)}
    return instruments, sessions


def stressed_ratio(cost):
    loss = cost["stressed_net_stop_loss"]
    return cost["net_pnl"] / loss if loss > 0 else 0.


def missed(baseline, variant):
    def key(row):
        return tuple(row[name] for name in ("instrument_id", "strategy", "side", "bar_at", "entry_at"))

    admitted = {key(row) for row in variant["entries"]}
    excluded = [row for row in baseline["executions"] if key(row) not in admitted]
    return {
        "profitable_baseline_trades_absent": [row for row in excluded if row["net"] > 0],
        "losing_baseline_trades_absent": [row for row in excluded if row["net"] < 0],
    }


def review_theses(cases, executable):
    if not cases:
        return {}, "NO_60_MINUTE_CASES"
    prompt = (
        "Act as the paper shadow trade reviewer. These are synthetic observations frozen at the 60-minute "
        "decision. Use only the supplied evidence; do not use tools. For each id return HOLD or EXIT. "
        "Consider directional momentum, volume, VWAP/trend and remaining after-cost reward versus downside. "
        "Keep the existing protective stop. When evidence is unclear choose HOLD. Return only a JSON object "
        "mapping each id to HOLD or EXIT. Evidence: " + json.dumps(cases, default=str))
    try:
        lease = PaperWorkerLease(str(Path(gettempdir(), "stockmarket-codex-subscription")), machine_wide=True)
    except ValueError:
        return {}, "SUBSCRIPTION_BUSY"
    try:
        response = subscription_request(prompt, executable).strip()
        if response.startswith("```") and response.endswith("```"):
            response = response.split("\n", 1)[1].rsplit("\n", 1)[0]
        decisions = json.loads(response)
        if not isinstance(decisions, dict):
            return {}, "INVALID_REVIEW"
        return {key: value for key, value in decisions.items()
                if key in cases and value in ("HOLD", "EXIT")}, "RETROSPECTIVE_SUBSCRIPTION_REVIEW"
    except (RuntimeError, ValueError, OSError, TimeoutExpired):
        return {}, "SUBSCRIPTION_OR_REVIEW_UNAVAILABLE"
    finally:
        lease.close()


def compare(ledger, days, *, codex=None):
    instruments, sessions = inputs(ledger, days)
    provider = MockProvider(instruments, synthetic_india=True)

    @lru_cache(maxsize=None)
    def price(_, iid, at):
        return provider._synthetic_sample(instruments[iid], at)[0]

    @lru_cache(maxsize=None)
    def daily_bars(iid, day):
        end = sessions[day]["until"]
        return provider.get_ohlcv(instruments[iid], "5m", end - timedelta(days=2), end)

    @lru_cache(maxsize=None)
    def bars(iid, at):
        return completed_intraday_bars(daily_bars(iid, at.astimezone(SESSION.zone).date()), "5m", at)

    @lru_cache(maxsize=None)
    def viable(iid, at):
        return viable_shadow_signals(instruments[iid], bars(iid, at), at, session=SESSION)

    def features(iid, at, buy):
        rows = bars(iid, at)
        rows = rows[rows.index.tz_convert(SESSION.zone).date == at.astimezone(SESSION.zone).date()]
        if len(rows) < 4 or rows.volume.sum() <= 0 or rows.volume.iloc[:-1].median() <= 0:
            return None
        sign = 1 if buy else -1
        vwap = (rows.close * rows.volume).sum() / rows.volume.sum()
        return {"momentum_5m": sign * (rows.close.iloc[-1] / rows.close.iloc[-2] - 1),
                "momentum_15m": sign * (rows.close.iloc[-1] / rows.close.iloc[-4] - 1),
                "relative_volume": rows.volume.iloc[-1] / rows.volume.iloc[:-1].median(),
                "directional_vwap_distance": sign * (rows.close.iloc[-1] / vwap - 1)}

    def follow_through(iid, signal, at):
        evidence = features(iid, at, signal.intent is TradeIntent.BUY)
        return bool(evidence and evidence["momentum_5m"] > 0 and evidence["momentum_15m"] > 0
                    and evidence["directional_vwap_distance"] > 0 and evidence["relative_volume"] >= 1)

    def selector(allowed, confirm_late):
        def select(_, iid, day, bar, at):
            direction = next((side for ready, expiry, symbol, side in reversed(sessions[day]["picks"])
                              if symbol == iid and ready <= at < expiry), "BOTH")
            for signal, cost in viable(iid, bar):
                if signal.strategy not in allowed:
                    continue
                if direction != "BOTH" and (signal.intent is TradeIntent.BUY) != (direction == "LONG"):
                    continue
                if (confirm_late and signal.strategy == "orb_vwap"
                        and at.astimezone(SESSION.zone).hour >= 12 and not follow_through(iid, signal, bar)):
                    continue
                return signal, cost
            return Signal(instrument_id=iid, symbol=instruments[iid].symbol, timestamp=bar,
                          strategy="orb_vwap", side=SignalSide.HOLD, reasons=("NO_SHADOW_SETUP",)), {}
        return select

    def simulate(name, *, allowed=STRATEGIES, confirm_late=False, filter_fill=None, exit_rule=None):
        return run(Scenario(name, budget=True, daily_limit=DAILY_LIMIT), instruments, sessions, price, viable,
                   select_signal=selector(allowed, confirm_late), fill_filter=filter_fill, managed_exit=exit_rule)

    def quality(iid, signal, quantity, entry, at, cost):
        sign = 1 if signal.intent is TradeIntent.BUY else -1
        remaining = sign * (signal.take_profit - entry)
        original = sign * (signal.take_profit - signal.entry_price)
        if remaining < .75 * original:
            return "TARGET_ROOM_BELOW_75_PERCENT"
        if not follow_through(iid, signal, at):
            return "MOMENTUM_VOLUME_OR_VWAP_NOT_CONFIRMED"
        return None

    baseline = simulate("baseline")
    entry_arms = {f"stressed_rr_{threshold:g}": simulate(
        f"stressed_rr_{threshold:g}", filter_fill=lambda *args, t=threshold:
        "STRESSED_REWARD_RISK_BELOW_THRESHOLD" if stressed_ratio(args[-1]) < t else None)
        for threshold in RATIOS}
    entry_arms["fill_deterioration_and_follow_through"] = simulate(
        "fill_deterioration_and_follow_through", filter_fill=quality)
    strategy_arms = {name: simulate(name, allowed=allowed, confirm_late=confirm)
                     for name, allowed, confirm in (
                         ("orb_excluded", STRATEGIES[1:], False), ("late_orb_confirmation", STRATEGIES, True),
                         *((name, (name,), False) for name in STRATEGIES))}

    cases, peaks = {}, {}

    def manage(name, decisions=None):
        def apply(iid, signal, quantity, entry, opened, at, mark):
            key = f"{iid}|{signal.strategy}|{opened.isoformat()}"
            buy = signal.intent is TradeIntent.BUY
            net = paper_round_trip(quantity, entry, mark, buy=buy, slippage=.002,
                                   fee_estimator=fee)["net_pnl"]
            if name == "net_profit_50" and net >= 50:
                return "NET_PROFIT_50"
            if name == "trailing":
                peak = peaks[key] = max(net, peaks.get(key, net))
                if peak >= 50 and net <= peak - 25:
                    return "TRAIL_25_AFTER_NET_50"
            if at < opened + timedelta(minutes=60):
                return None
            if name == "fixed_60":
                return "FIXED_60"
            if name == "collect" and key not in cases:
                evidence = features(iid, at, buy)
                if evidence:
                    guidance, receipt = subscription_learning("IN", at)
                    history, version = saved_public_findings("IN", at)
                    cases[key] = {"as_of": at.isoformat(), "direction": "LONG" if buy else "SHORT", "strategy": signal.strategy,
                                  "features": evidence, "net_if_exit": net,
                                  "net_at_target": paper_round_trip(quantity, entry, signal.take_profit, buy=buy,
                                                                   slippage=.002, fee_estimator=fee)["net_pnl"],
                                  "net_at_stop": paper_round_trip(quantity, entry, signal.stop_loss, buy=buy,
                                                                 slippage=.002, fee_estimator=fee)["net_pnl"],
                                  "learning_version": receipt["version"] if receipt else None, "guidance": guidance,
                                  "historical_version": version, "historical_guidance": [row["guidance"] for row in history]}
            if name == "ai_60" and decisions.get(key) == "EXIT":
                reviewed_at = datetime.fromisoformat(cases[key]["as_of"])
                if reviewed_at + timedelta(minutes=1) <= at <= reviewed_at + timedelta(minutes=5):
                    return "AI_THESIS_EXIT"
            return None
        return apply

    management = {name: simulate(name, exit_rule=manage(name)) for name in ("fixed_60", "net_profit_50", "trailing")}
    simulate("capture_60_minute_snapshots", exit_rule=manage("collect"))
    cases = dict(list(cases.items())[:20])
    decisions, review_status = review_theses(cases, codex) if codex else ({}, "NOT_REQUESTED")
    if decisions:
        management["ai_60"] = simulate("ai_60", exit_rule=manage("ai_60", decisions))
    for group in (entry_arms, strategy_arms, management):
        for arm in group.values():
            arm["comparison_to_baseline"] = missed(baseline, arm)
    return {"source": "SYNTHETIC_DEVELOPMENT_ONLY", "sessions": {str(day): len(s["picks"]) for day, s in sessions.items()},
            "baseline": baseline, "entry_quality": entry_arms, "strategy_quality": strategy_arms,
            "management": management, "ai_review": {"status": review_status, "cases": cases, "decisions": decisions,
                                                    "prospective_approval": False}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--session", type=date.fromisoformat, action="append", required=True)
    parser.add_argument("--codex", help="Optional ChatGPT-authenticated Codex executable for one review batch")
    args = parser.parse_args()
    write_report(args.output, compare(args.ledger, args.session, codex=args.codex))
