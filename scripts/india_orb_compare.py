"""Read-only India ORB/VWAP sensitivity replay over saved paper shortlists."""

import argparse
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from itertools import product
import json
from pathlib import Path
import sqlite3
from time import sleep
from zoneinfo import ZoneInfo

import pandas as pd

from stockmarket.api.bootstrap import instrument_from_row
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.india_charges import estimate_cnc_leg, paper_entry_economics, paper_round_trip
from stockmarket.core.market_session import MarketSession
from stockmarket.core.models import TradeIntent
from stockmarket.core.sizing import BrokerConstraints, SizingLimits, size_position
from stockmarket.core.strategies.orb_vwap import OrbVwapConfig, OrbVwapStrategy, entry_signal
from stockmarket.core.strategies.india_intraday import INDIA_INTRADAY_SETUPS, IndiaIntradayStrategy


IST = ZoneInfo("Asia/Kolkata")
BAR = timedelta(minutes=5)
SESSION = MarketSession("Asia/Kolkata", time(9, 15), time(9, 30), time(15),
                        time(15, 20), time(15, 30))
LIMITS = SizingLimits(risk_per_trade_pct=0.005, max_order_notional=31666.66,
                      max_position_notional_pct=0.25, max_total_notional_pct=0.75,
                      max_sector_exposure_pct=0.30, max_total_notional=75000,
                      broker=BrokerConstraints(max_order_quantity=100))


def fee(quantity, price, sell):
    return estimate_cnc_leg(quantity, price, sell=sell, delivery=False, conservative=False)


@dataclass(frozen=True)
class Scenario:
    name: str
    legacy_feed: bool = False
    minimum_rr: float = 0
    entry_filter: str = ""
    budget: bool = False
    target: float = 0.008
    stop: float = 0.004
    atr_brackets: bool = False
    structure_brackets: bool = False
    slippage_bps: int = 20
    independent_days: bool = False
    opening_cash: float = 100000.0
    prior_daily_pnl: float = 0.0
    daily_limit: float = 500.0


SCENARIOS = (
    Scenario("Original rules and legacy feed", legacy_feed=True),
    Scenario("Original rules and continuous feed"),
    Scenario("Net reward/risk >= 1.0", minimum_rr=1),
    Scenario("Net reward/risk >= 1.5", minimum_rr=1.5),
    Scenario("Net reward/risk >= 2.0", minimum_rr=2),
    Scenario("Directional trend", entry_filter="trend"),
    Scenario("Fresh breakout", entry_filter="fresh"),
    Scenario("Second completed candle", entry_filter="second"),
    Scenario("Breakout retest", entry_filter="retest"),
    Scenario("Stressed daily loss budget", budget=True),
    Scenario("Freshness, trend, and stressed budget", entry_filter="fresh_trend", budget=True),
)


def read_inputs(paths):
    instruments, sessions, seen = {}, {}, set()
    for path in paths:
        with sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            instruments.update({r["instrument_id"]: instrument_from_row(dict(r))
                                for r in db.execute("SELECT * FROM instruments")})
            for row in db.execute("SELECT run_id, as_of, payload FROM autonomous_research_runs"):
                payload = json.loads(row["payload"])
                shortlist = payload.get("shortlist") or {}
                if shortlist.get("source") != "openai_web_search" or row["run_id"] in seen:
                    continue
                seen.add(row["run_id"])
                tick = datetime.fromisoformat(row["as_of"]).astimezone(IST)
                ready = datetime.fromisoformat(shortlist.get("evaluated_at") or row["as_of"]).astimezone(IST)
                end = tick.replace(minute=tick.minute // 15 * 15, second=0, microsecond=0) + timedelta(minutes=15)
                day = sessions.setdefault(tick.date(), {"until": tick, "picks": []})
                day["until"] = max(day["until"], ready, tick)
                day["picks"].extend((ready, end, c["instrument_id"], c.get("direction", "LONG"))
                                    for c in shortlist.get("candidates", ()))
    return instruments, sessions


def run(scenario, instruments, sessions, prices, signals, *, candidate_gate=None, select_signal=None,
        revalidate_size=False, session=SESSION, limits=LIMITS, capital_reserve=5000, max_positions=3,
        max_entries=10, equity_floor=98000, fee_estimator=fee, stop_stress_bps=40,
        fill_filter=None, managed_exit=None):
    cash = scenario.opening_cash
    realized, rejected = [], Counter()
    executions = []
    entries = []
    proposal_checks = 0
    proposal_economics_rejections = 0
    open_at_end = 0
    pending_at_end = 0
    slippage = scenario.slippage_bps / 10_000
    def costs_for(quantity, entry, signal):
        return economics(quantity, entry, signal, slippage, fee_estimator=fee_estimator,
                         stop_stress_bps=stop_stress_bps)

    for day, data in sorted(sessions.items()):
        if scenario.independent_days:
            cash = 100000.0
        open_at = datetime.combine(day, session.market_open, session.zone)
        forward = data.get("forward_start") is not None
        flatten = datetime.combine(day, session.square_off, session.zone)
        last = data["until"].replace(second=0, microsecond=0)
        if forward:
            open_at = max(open_at, data["forward_start"])
        else:
            flatten = min(flatten, last)
            last = flatten
        cutoff = min(datetime.combine(day, session.entry_cutoff, session.zone), flatten)
        watch, pending, positions, evaluated = {}, {}, {}, set()
        opened = {}
        review_waits = set()
        picks = iter(sorted(data["picks"]))
        next_pick = next(picks, None)
        pnl, entries_filled = scenario.prior_daily_pnl, 0
        for stamp in pd.date_range(open_at, last, freq="min"):
            at = stamp.to_pydatetime()
            while next_pick is not None and next_pick[0] <= at:
                ready, end, iid, direction = next_pick
                watch[iid] = (ready, end, direction)
                next_pick = next(picks, None)
            if forward and at not in data["observation_minutes"]:
                continue
            for iid, (signal, quantity, entry, expected_rr) in list(positions.items()):
                mark = prices(scenario.legacy_feed, iid, at)
                if mark is None:
                    continue
                buy = signal.intent is TradeIntent.BUY
                target_hit = mark >= signal.take_profit if buy else mark <= signal.take_profit
                stop_hit = mark <= signal.stop_loss if buy else mark >= signal.stop_loss
                extra_exit = (managed_exit(iid, signal, quantity, entry, opened[iid], at, mark)
                              if managed_exit and at < flatten and not stop_hit and not target_hit else None)
                if at >= flatten or stop_hit or target_hit or extra_exit:
                    trip = paper_round_trip(quantity, entry, mark, buy=buy,
                                            slippage=slippage, fee_estimator=fee_estimator)
                    result = trip["net_pnl"]
                    if forward:
                        expected_exit_mark = signal.take_profit if target_hit else signal.stop_loss if stop_hit else mark
                        executions.append({"instrument_id": iid, "side": "LONG" if buy else "SHORT",
                                           "strategy": signal.strategy, "bar_at": signal.timestamp.isoformat(),
                                           "stop": signal.stop_loss, "target": signal.take_profit,
                                           "exit_at": at.isoformat(), "qty": quantity,
                                           "entry_at": opened[iid].isoformat(),
                                           "exit_reason": ("STOP" if stop_hit else "TARGET" if target_hit else
                                                           extra_exit or "FLATTEN"),
                                           "expected_entry": signal.entry_price * (1 + slippage if buy else 1 - slippage),
                                           "simulated_entry": entry,
                                           "expected_exit": expected_exit_mark * (1 - slippage if buy else 1 + slippage),
                                           "simulated_exit": trip["exit_fill_price"], "net": result})
                    realized.append((day, "LONG" if buy else "SHORT", result, target_hit, expected_rr))
                    cash += result
                    pnl += result
                    del positions[iid]
                    del opened[iid]
            if at >= cutoff or pnl <= -scenario.daily_limit or cash <= equity_floor or entries_filled >= max_entries:
                pending.clear()
                continue
            for iid, (order_at, signal, quantity) in list(pending.items()):
                if entries_filled >= max_entries:
                    break
                if at >= order_at + timedelta(minutes=15):
                    rejected["pending expiry"] += 1
                    del pending[iid]
                    continue
                if candidate_gate is not None and not candidate_gate(iid, signal, at):
                    rejected["shadow approval expired before fill"] += 1
                    del pending[iid]
                    continue
                mark = prices(scenario.legacy_feed, iid, at)
                if mark is None:
                    continue
                buy = signal.intent is TradeIntent.BUY
                if (mark < signal.entry_price if buy else mark > signal.entry_price):
                    continue
                del pending[iid]
                bar_at = at.replace(minute=at.minute // 5 * 5)
                data_at = (select_signal(scenario.legacy_feed, iid, day, bar_at, at) if select_signal
                           else signals(scenario.legacy_feed, iid, day, bar_at))
                fresh = data_at[0]
                entry = mark * (1 + slippage if buy else 1 - slippage)
                if (fresh.intent is not signal.intent or fresh.entry_price is None
                        or (mark < fresh.entry_price if buy else mark > fresh.entry_price)
                        or not min(signal.stop_loss, signal.take_profit) < entry < max(signal.stop_loss, signal.take_profit)):
                    rejected["fill revalidation"] += 1
                    continue
                if revalidate_size:
                    if (fresh.strategy != signal.strategy or fresh.timestamp != signal.timestamp
                            or (fresh.entry_price, fresh.stop_loss, fresh.take_profit)
                            != (signal.entry_price, signal.stop_loss, signal.take_profit)
                            or not candidate_gate(iid, fresh, at)):
                        rejected["reviewed setup changed"] += 1
                        continue
                    inst = instruments[iid]
                    active = {key: q * fill for key, (_, q, fill, _) in positions.items()}
                    active.update({key: q * setup.entry_price for key, (_, setup, q) in pending.items()})
                    gross = sum(active.values())
                    sector = sum(value for key, value in active.items() if instruments[key].sector == inst.sector)
                    size = size_position(inst, signal.intent.order_side, entry_price=entry,
                                         stop_price=signal.stop_loss, equity=cash,
                                         available_cash=cash - capital_reserve - gross, limits=limits,
                                         gross_exposure=gross, sector_exposure=sector)
                    quantity = min(quantity, size.quantity)
                    if not inst.is_valid_order_quantity(quantity):
                        rejected["fill sizing"] += 1
                        continue
                costs = costs_for(quantity, entry, signal)
                if costs["net_pnl"] <= 0 or costs["net_reward_risk"] < scenario.minimum_rr:
                    rejected["fill economics"] += 1
                    continue
                if scenario.budget and costs["stressed_net_stop_loss"] > remaining_budget(
                    positions, pnl, lambda instrument: prices(scenario.legacy_feed, instrument, at),
                    slippage, scenario.daily_limit, fee_estimator=fee_estimator, stop_stress_bps=stop_stress_bps,
                ):
                    rejected["fill loss budget"] += 1
                    continue
                if quantity * entry > min(limits.max_order_notional, cash * limits.max_position_notional_pct):
                    rejected["fill exposure"] += 1
                    continue
                if fill_filter and (reason := fill_filter(iid, signal, quantity, entry, at, costs)):
                    rejected[reason] += 1
                    continue
                positions[iid] = signal, quantity, entry, costs["net_reward_risk"]
                opened[iid] = at
                if forward:
                    entries.append({"instrument_id": iid, "side": "LONG" if buy else "SHORT",
                                    "strategy": signal.strategy, "bar_at": signal.timestamp.isoformat(),
                                    "entry_at": at.isoformat(), "qty": quantity,
                                    "trigger_quote": mark, "expected_entry": signal.entry_price *
                                    (1 + slippage if buy else 1 - slippage), "simulated_entry": entry,
                                    "target": signal.take_profit, "stop": signal.stop_loss,
                                    "expected_net_at_target": costs["net_pnl"],
                                    "expected_net_stop_loss": costs["net_stop_loss"]})
                entries_filled += 1
            for iid, (ready, end, direction) in watch.items():
                if at >= end or iid in pending or iid in positions or len(positions) + len(pending) >= max_positions:
                    continue
                bar_at = at.replace(minute=at.minute // 5 * 5)
                key = (iid, end, bar_at)
                if key in evaluated:
                    continue
                evaluated.add(key)
                signal, metrics = (select_signal(scenario.legacy_feed, iid, day, bar_at, at) if select_signal
                                   else signals(scenario.legacy_feed, iid, day, bar_at))
                intent = TradeIntent.BUY if direction == "LONG" else TradeIntent.SHORT_SELL
                if not signal.intent.is_entry or (direction != "BOTH" and signal.intent is not intent):
                    rejected["strategy or direction"] += 1
                    continue
                if candidate_gate is not None and not candidate_gate(iid, signal, at):
                    # A prospective review can arrive later within this same completed bar.
                    evaluated.discard(key)
                    if key not in review_waits:
                        review_waits.add(key)
                        rejected["shadow review unavailable or abstained"] += 1
                    continue
                if scenario.entry_filter and not metrics[scenario.entry_filter]:
                    rejected[scenario.entry_filter] += 1
                    continue
                inst = instruments[iid]
                target_pct, stop_pct = scenario.target, scenario.stop
                if scenario.atr_brackets:
                    atr = metrics["atr"]
                    target_pct, stop_pct = target_pct * atr / signal.entry_price, stop_pct * atr / signal.entry_price
                if scenario.structure_brackets:
                    target, stop = metrics["structure"]
                    direction = 1 if signal.intent is TradeIntent.BUY else -1
                    target_pct = direction * (target - signal.entry_price) / signal.entry_price
                    stop_pct = direction * (signal.entry_price - stop) / signal.entry_price
                    if min(target_pct, stop_pct) <= 0:
                        rejected["no room to observed level or invalid stop"] += 1
                        continue
                if target_pct != 0.008 or stop_pct != 0.004:
                    signal = entry_signal(signal.strategy, inst, signal.timestamp, signal.side, signal.entry_price,
                                          signal.reasons, stop_loss_pct=stop_pct, take_profit_pct=target_pct,
                                          invalidation=signal.invalidation_conditions)
                    if not signal.intent.is_entry:
                        rejected["invalid bracket"] += 1
                        continue
                active = {i: (s, q, entry) for i, (s, q, entry, _) in positions.items()}
                active.update({i: (s, q, s.entry_price) for i, (_, s, q) in pending.items()})
                gross = sum(q * entry for _, q, entry in active.values())
                sector = sum(q * entry for k, (_, q, entry) in active.items()
                             if instruments[k].sector == inst.sector)
                buy = signal.intent is TradeIntent.BUY
                entry_reference = signal.entry_price
                if revalidate_size:
                    quote = prices(scenario.legacy_feed, iid, at)
                    if quote is None:
                        rejected["missing fresh submission quote"] += 1
                        continue
                    entry_reference = max(quote, entry_reference) if buy else min(quote, entry_reference)
                entry = entry_reference * (1 + slippage if buy else 1 - slippage)
                if revalidate_size and not min(signal.stop_loss, signal.take_profit) < entry < max(
                        signal.stop_loss, signal.take_profit):
                    rejected["submission quote outside reviewed bracket"] += 1
                    continue
                size = size_position(inst, signal.intent.order_side,
                                     entry_price=entry if revalidate_size else signal.entry_price,
                                     stop_price=signal.stop_loss, equity=cash,
                                     available_cash=cash - capital_reserve - gross,
                                     limits=limits, gross_exposure=gross, sector_exposure=sector)
                quantity = size.quantity
                budget = (remaining_budget(positions, pnl, lambda k: prices(scenario.legacy_feed, k, at),
                                           slippage, scenario.daily_limit,
                                           fee_estimator=fee_estimator, stop_stress_bps=stop_stress_bps)
                          if scenario.budget else float("inf"))
                while quantity > 0 and costs_for(quantity, entry, signal)["stressed_net_stop_loss"] > budget:
                    quantity -= inst.lot_size
                if not inst.is_valid_order_quantity(quantity):
                    rejected["sizing or loss budget"] += 1
                    continue
                costs = costs_for(quantity, entry, signal)
                proposal_checks += 1
                if costs["net_pnl"] <= 0 or costs["net_reward_risk"] < scenario.minimum_rr:
                    proposal_economics_rejections += 1
                    rejected["proposal economics"] += 1
                    continue
                pending[iid] = at, signal, quantity
        open_at_end = len(positions)
        pending_at_end = len(pending)
    return {"configuration": scenario.name, **summarize(realized), "entries": entries, "executions": executions,
            "proposal_checks": proposal_checks,
            "proposal_economics_rejection_pct": round(100 * proposal_economics_rejections / proposal_checks, 2)
            if proposal_checks else None,
            "open_at_end": open_at_end, "pending_at_end": pending_at_end,
            "by_side": {side: summarize([x for x in realized if x[1] == side]) for side in ("LONG", "SHORT")},
            "rejections": dict(rejected)}


def summarize(rows):
    results = [x[2] for x in rows]
    wins = sum(x for x in results if x > 0)
    losses = -sum(x for x in results if x < 0)
    trades = len(rows)
    equity = peak = drawdown = 0.0
    for result in results:
        equity += result
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {"trades": trades, "sessions_traded": len({x[0] for x in rows}),
            "target_hit_rate_pct": round(100 * sum(x[3] for x in rows) / trades, 2) if trades else None,
            "win_rate_pct": round(100 * sum(x > 0 for x in results) / trades, 2) if trades else None,
            "mean_net_reward_risk": round(sum(x[4] for x in rows) / trades, 3) if trades else None,
            "net_inr": round(sum(results), 2), "profit_factor": round(wins / losses, 3) if losses else None,
            "average_win_inr": round(wins / sum(x > 0 for x in results), 2) if wins else None,
            "average_loss_inr": round(losses / sum(x < 0 for x in results), 2) if losses else None,
            "max_closed_drawdown_inr": round(drawdown, 2),
            "expectancy_inr": round(sum(results) / trades, 2) if trades else None,
            "positive_sessions": sum(sum(x[2] for x in rows if x[0] == day) > 0 for day in {x[0] for x in rows})}


def economics(quantity, entry, signal, slippage, *, fee_estimator=fee, stop_stress_bps=40):
    return paper_entry_economics(
        quantity, entry, signal.take_profit, signal.stop_loss, buy=signal.intent is TradeIntent.BUY,
        slippage=slippage, fee_estimator=fee_estimator, stop_stress_bps=stop_stress_bps)


def remaining_budget(positions, pnl, price, slippage, daily_limit, *, fee_estimator=fee, stop_stress_bps=40):
    risk = 0.0
    mark_pnl = 0.0
    for iid, (signal, quantity, entry, _) in positions.items():
        mark = price(iid)
        if mark is None:
            return 0.0
        buy = signal.intent is TradeIntent.BUY
        mark_pnl += (mark - entry) * quantity * (1 if buy else -1) - fee_estimator(quantity, entry, not buy)
        estimate = economics(quantity, mark, signal, slippage,
                             fee_estimator=fee_estimator, stop_stress_bps=stop_stress_bps)
        risk += max(0, estimate["stressed_net_stop_loss"] - estimate["entry_fee"])
    return max(0, daily_limit + min(0, pnl + mark_pnl) - risk)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", nargs="+")
    parser.add_argument("--sweep", action="store_true", help="Run the bracket and slippage comparison.")
    parser.add_argument("--setups", action="store_true", help="Compare the fixed India setup families.")
    parser.add_argument("--setup-payoffs", action="store_true", help="Compare the four setups on separate synthetic sessions.")
    parser.add_argument("--setup-stop-gap-stress", action="store_true")
    parser.add_argument("--results", type=Path, help="Write the complete sweep as JSON Lines.")
    parser.add_argument("--through", type=datetime.fromisoformat, help="Freeze archived shortlist availability.")
    parser.add_argument("--forward-from", type=datetime.fromisoformat)
    parser.add_argument("--forward-until", type=datetime.fromisoformat)
    parser.add_argument("--watch-forward", action="store_true")
    parser.add_argument("--opening-cash", type=float, default=100000.0)
    parser.add_argument("--prior-daily-pnl", type=float, default=0.0)
    parser.add_argument("--daily-limit", type=float, default=500.0)
    parser.add_argument("--slippage-bps", type=int, default=20)
    args = parser.parse_args()
    if args.forward_from and (not args.forward_until or args.forward_until <= args.forward_from
                              or args.forward_from.date() != args.forward_until.date()):
        parser.error("Forward shadow requires a later end in the same session")
    instruments, sessions = read_inputs(args.ledger)
    if args.through:
        for day in list(sessions):
            if day > args.through.astimezone(IST).date():
                del sessions[day]
                continue
            data = sessions[day]
            data["until"] = min(data["until"], args.through)
            data["picks"] = [item for item in data["picks"] if item[0] <= args.through]
    instruments = {iid: replace(inst, shortable=True) for iid, inst in instruments.items()}
    replay_clock = (args.forward_until or max(d["until"] for d in sessions.values())) + timedelta(days=1)
    provider = {stress: MockProvider(instruments, synthetic_india=True, india_stop_gap_stress=stress)
                for stress in (False, True)}
    config = OrbVwapConfig(allow_short=True)
    strategies = {"orb_vwap": OrbVwapStrategy(config), **{
        name: IndiaIntradayStrategy(name, config) for name in INDIA_INTRADAY_SETUPS}}
    for feed in provider.values():
        feed._clock = lambda: replay_clock

    @lru_cache(maxsize=None)
    def prices(stress, iid, at):
        return provider[stress]._synthetic_sample(instruments[iid], pd.Timestamp(at))[0]

    @lru_cache(maxsize=None)
    def price_bars(stress, iid, day):
        end = datetime.combine(day, time(15, 30), IST)
        bars = provider[stress].get_ohlcv(instruments[iid], "5m", end - timedelta(days=4), end)
        previous_close = bars.close.shift()
        true_range = pd.concat([bars.high - bars.low, (bars.high - previous_close).abs(),
                                (bars.low - previous_close).abs()], axis=1).max(axis=1)
        bars["atr14"] = true_range.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
        return bars

    @lru_cache(maxsize=None)
    def signals(stress, iid, day, at, name="orb_vwap"):
        bars = price_bars(stress, iid, day)
        bars = bars.loc[(bars.index >= at - timedelta(days=1)) & (bars.index <= at - BAR)]
        strategy = strategies[name]
        signal = strategy.evaluate(instruments[iid], bars, SESSION, as_of=at)
        if signal.intent is TradeIntent.NO_TRADE:
            return signal, {}
        direction = 1 if signal.intent is TradeIntent.BUY else -1
        local = bars.tz_convert(IST)
        same_day = local[local.index.date == day]
        opening = same_day.between_time("09:15", "09:30", inclusive="left")
        edge = opening.high.max() if direction == 1 else opening.low.min()
        beyond = (same_day.close - edge) * direction > 0
        prior_cross = beyond.iloc[:-2]
        fresh = bool(not len(prior_cross) or not prior_cross.iloc[-1])
        previous = (strategy.evaluate(instruments[iid], bars.iloc[:-1], SESSION, as_of=at - BAR)
                    if not args.sweep and not args.forward_from and not args.setups and not args.setup_payoffs else None)
        vwap = lambda rows: (((rows.high + rows.low + rows.close) / 3) * rows.volume).sum() / rows.volume.sum()
        trend = bool(len(same_day) > 3 and (same_day.close.iloc[-1] - same_day.close.iloc[-4]) * direction > 0
                     and (vwap(same_day) - vwap(same_day.iloc[:-3])) * direction > 0)
        touched = same_day.low.iloc[-1] <= edge if direction == 1 else same_day.high.iloc[-1] >= edge
        retest = bool(touched and beyond.iloc[-2] and beyond.iloc[-1])
        prior_range = same_day.iloc[-21:-1]
        recent = same_day.iloc[-3:]
        target = (prior_range.close.mean() if name == "india_range_reversion"
                  else prior_range.high.max() if direction == 1 else prior_range.low.min())
        stop = recent.low.min() if direction == 1 else recent.high.max()
        return signal, {"fresh": fresh, "trend": trend, "second": previous is not None and previous.intent is signal.intent,
                        "retest": retest, "fresh_trend": fresh and trend, "atr": float(bars.atr14.iloc[-1]),
                        "structure": (float(target), float(stop))}

    print(json.dumps({"sessions": {str(day): {"through_ist": data["until"].isoformat(),
                                              "ranked_records": len(data["picks"])}
                                   for day, data in sorted(sessions.items())}}))
    if args.forward_from:
        while True:
            forward_shadow(instruments, sessions, prices, signals, args)
            if not args.watch_forward or datetime.now(IST) >= args.forward_until:
                break
            sleep(20)
            _, sessions = read_inputs(args.ledger)
    elif args.sweep:
        sweep(instruments, sessions, prices, signals, args.results)
    elif args.setup_payoffs:
        dates = [date(2026, 11, n) for n in (23, 24, 25, 26, 27)]
        rows = []
        for name, bracket, minimum in product(strategies, ("fixed", "atr", "structure"), (0, 1, 1.5, 2)):
            scenario = Scenario(name, minimum_rr=minimum, budget=True, independent_days=True,
                                daily_limit=args.daily_limit, slippage_bps=args.slippage_bps,
                                atr_brackets=bracket == "atr", structure_brackets=bracket == "structure",
                                target=4 if bracket == "atr" else 0.008,
                                stop=1.5 if bracket == "atr" else 0.004)
            result = run(scenario, instruments, fixture_sessions(instruments, dates), prices,
                         lambda *data, name=name: signals(*data, name))
            rows.append({"bracket": bracket, "minimum_net_reward_risk": minimum, **result})
        result = json.dumps({"source": "synthetic fixture, both directions",
                             "instruments": sorted(instruments),
                             "sessions": [str(day) for day in dates],
                             "slippage_bps_per_leg": args.slippage_bps,
                             "daily_loss_limit_inr": args.daily_limit, "scenarios": rows}, indent=2)
        if args.results:
            args.results.write_text(result + "\n", encoding="utf-8")
        else:
            print(result)
    elif args.setups:
        rows = []
        for name in strategies:
            scenario = Scenario(name, legacy_feed=args.setup_stop_gap_stress, budget=True, independent_days=True,
                                daily_limit=args.daily_limit, slippage_bps=args.slippage_bps)
            rows.append(run(scenario, instruments, sessions, prices,
                            lambda *data, name=name: signals(*data, name)))
        result = json.dumps({"sessions": len(sessions), "stop_gap_stress": args.setup_stop_gap_stress,
                             "scenarios": rows}, indent=2)
        if args.results:
            args.results.write_text(result + "\n", encoding="utf-8")
        print(result)
    else:
        for scenario in SCENARIOS:
            print(json.dumps(run(scenario, instruments, sessions, prices, signals)))


def forward_shadow(instruments, sessions, synthetic_prices, signals, args):
    """Use only recorded marks after registration. The ledger is opened read-only."""
    start = args.forward_from.astimezone(IST)
    end = args.forward_until.astimezone(IST)
    now = min(end, datetime.now(IST))
    day = start.date()
    observations = {}
    with sqlite3.connect(Path(args.ledger[-1]).resolve().as_uri() + "?mode=ro", uri=True) as db:
        for payload, in db.execute(
            "SELECT payload FROM audit_log WHERE entity_id = ? AND action = 'INDIA_SHADOW_SAMPLE' ORDER BY seq",
            (f"india-synthetic-shadow-{day}",),
        ):
            for iid, row in json.loads(payload)["rows"].items():
                last = row["last"]
                quote_at = datetime.fromisoformat(last["timestamp"]).astimezone(IST)
                if start <= quote_at <= now:
                    observations.setdefault(pd.Timestamp(quote_at).ceil("min").to_pydatetime(), {})[iid] = (
                        quote_at, last["price"])
    first = pd.Timestamp(start).ceil("min").to_pydatetime()
    observations = {at: marks for at, marks in observations.items() if first <= at <= now}
    legacy_matches = all(
        price == synthetic_prices(True, iid, quote.replace(second=0, microsecond=0))
        for marks in observations.values() for iid, (quote, price) in marks.items() if iid in instruments
    )
    continuous_matches = all(
        price == synthetic_prices(False, iid, quote.replace(second=0, microsecond=0))
        for marks in observations.values() for iid, (quote, price) in marks.items() if iid in instruments
    )
    if observations and not (legacy_matches or continuous_matches):
        raise ValueError("Recorded marks do not match either synthetic feed. Do not reconstruct strategy bars.")
    latest = max(observations, default=first)
    samples = {day: {"until": latest, "forward_start": first, "observation_minutes": observations,
                     "picks": [p for p in sessions.get(day, {}).get("picks", []) if p[0] <= now and p[1] > start]}}
    variants = []
    for name, target, stop, atr in (
        ("Existing ORB/VWAP", 0.008, 0.004, False),
        ("ATR 4x target / 1x stop", 4.0, 1.0, True),
        ("ATR 4x target / 1.5x stop", 4.0, 1.5, True),
    ):
        scenario = Scenario(name, legacy_feed=legacy_matches, budget=True, target=target, stop=stop,
                            atr_brackets=atr, slippage_bps=args.slippage_bps, opening_cash=args.opening_cash,
                            prior_daily_pnl=args.prior_daily_pnl, daily_limit=args.daily_limit)
        variants.append(run(scenario, instruments, samples,
                            lambda _, iid, at: observations.get(at, {}).get(iid, (None, None))[1], signals))
    result = {"status": "FINAL" if now >= end else "COLLECTING", "registered_start": start.isoformat(),
              "registered_end": end.isoformat(), "as_of": now.isoformat(),
              "observation_minutes": len(observations),
              "observations": sum(len(m) for m in observations.values()),
              "input": "persisted India synthetic shadow quotes and saved AI shortlists",
              "slippage_bps_per_leg": args.slippage_bps, "opening_cash": args.opening_cash,
              "prior_daily_pnl": args.prior_daily_pnl, "daily_limit": args.daily_limit, "variants": variants}
    if args.results:
        staged = args.results.with_suffix(".tmp")
        staged.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        staged.replace(args.results)
    else:
        print(json.dumps(result))


def fixture_sessions(instruments, dates):
    sessions = {}
    for day in dates:
        opening = datetime.combine(day, time(9, 45), IST)
        cutoff = datetime.combine(day, SESSION.entry_cutoff, IST)
        picks = [(at.to_pydatetime(), at.to_pydatetime() + timedelta(minutes=15), iid, "BOTH")
                 for at in pd.date_range(opening, cutoff, freq="15min", inclusive="left")
                 for iid in sorted(instruments)]
        sessions[day] = {"until": datetime.combine(day, SESSION.square_off, IST), "picks": picks}
    return sessions


def sweep(instruments, archived, prices, signals, output_path):
    fixed = [(target, stop, False) for target, stop in product(
        (0.008, 0.01, 0.015, 0.02), (0.003, 0.004, 0.005, 0.006))]
    atr = [(target, stop, True) for target, stop in product((2, 3, 4), (1, 1.5, 2))]
    cases = []
    for (target, stop, is_atr), freshness, bps in product(fixed + atr, (False, True), (10, 20, 35)):
        bracket = f"ATR {target:g}x/{stop:g}x" if is_atr else f"{target:.1%}/{stop:.1%}"
        cases.append(Scenario(f"{bracket} | freshness {'on' if freshness else 'off'} | {bps} bps",
                              budget=True, entry_filter="fresh" if freshness else "",
                              target=target, stop=stop, atr_brackets=is_atr, slippage_bps=bps,
                              independent_days=True))
    # Preserve a chronological boundary and leave gaps between sampled sessions.
    development = fixture_sessions(instruments, [date(2026, 11, n) for n in (9, 11, 13, 17, 19)])
    holdout = fixture_sessions(instruments, [date(2026, 11, n) for n in (23, 24, 25, 26, 27)])
    cohorts = {"development": development, "holdout": holdout, "saved_shortlist_check": archived}
    writer = output_path.open("w", encoding="utf-8") if output_path else None
    try:
        for cohort, sessions in cohorts.items():
            for case in cases:
                result = {"cohort": cohort, **run(case, instruments, sessions, prices, signals)}
                if writer:
                    writer.write(json.dumps(result) + "\n")
                    writer.flush()
                else:
                    print(json.dumps(result))
            print(f"{cohort}: {len(cases)} configurations across {len(sessions)} sessions", flush=True)
    finally:
        if writer:
            writer.close()


if __name__ == "__main__":
    main()
