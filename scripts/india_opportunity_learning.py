"""Frozen long-only India opportunity research. Independent episodes, never orders."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from math import floor, sqrt
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.india_historical_learning import (
    CACHE, IST, LIMITS, MANIFEST, SESSION, _instruments, default_markets, load_cached,
    membership, session_calendar, size_position, write_report,
)
from scripts.india_watch_study import SCENARIOS, charges, metrics
from stockmarket.core.ai.historical_learning import ROOT, annual_learning
from stockmarket.core.india_charges import paper_entry_economics, paper_round_trip
from stockmarket.core.models import OrderSide

HOME = ROOT / "IN" / "opportunity-v1"
RULES = ("range_breakout", "momentum_extension", "resistance_retest", "volatility_expansion")
FIELDS = ["open", "high", "low", "close", "volume"]
CAL = default_markets().get("IN").calendar_for("XNSE")
START = SESSION.market_open


def slot(t):
    return ((t.hour - START.hour)*60 + t.minute - START.minute)//5


def proposals(bars, index, tick):
    """Pass only completed prefixes to the level builder. Each rule fires at most once."""
    seen = set()
    for i in range(6, min(len(bars), slot(SESSION.entry_cutoff))):
        history = bars[:i]
        if not np.isfinite(history).all() or not np.isfinite(index[:i]).all():
            break
        o, h, low, c, v = history.T
        if v[-1] <= 0 or v[-1] < 1.2 * v[-6:-1].mean():
            continue
        last = c[-1]
        vwap = np.average((h + low + c)/3, weights=v)
        if last <= vwap:
            continue
        resistance = max(h[:-1])
        ceiling, support = max(h[:3]), min(low[:3])
        sigma = np.std(np.diff(np.log(c)), ddof=1)
        trend = index[i-1, 3] / index[0, 0] - 1
        regime = "up" if trend > .002 else "down" if trend < -.002 else "flat"
        vol = "high" if sigma >= .002 else "medium" if sigma >= .001 else "low"
        levels = {}
        if c[-2] <= ceiling < last:
            levels["range_breakout"] = ceiling + (ceiling - support)
        if last > c[-2] > c[-3] > c[-4]:
            levels["momentum_extension"] = last + (last - c[-4])
        if low[-1] <= vwap < last < resistance:
            levels["resistance_retest"] = resistance
        if last > max(h[-4:-1]):
            levels["volatility_expansion"] = last * (1 + sigma * sqrt(min(24, slot(SESSION.square_off)-i)))
        for rule, level in levels.items():
            if rule in seen:
                continue
            seen.add(rule)
            yield dict(rule=rule, i=i, regime=regime, volatility=vol, reference=float(last),
                       target=round(floor(level/tick + 1e-8)*tick, 6),
                       stop=round(float(min(low[-3:]))-tick, 6))


def evaluate(inst, plan, bars, scenario):
    i, stop, target = (plan[k] for k in ("i", "stop", "target"))
    slip, half, stress = SCENARIOS[scenario]
    path = bars[i:min(i+24, slot(SESSION.square_off))]
    if not len(path) or not np.isfinite(path[0, 0]):
        return {"status": "missing_entry"}
    fill = float(path[0, 0]) * (1+half) * (1+slip)
    if not 0 < stop < fill < target:
        return {"status": "outside_bracket"}
    sizing = size_position(inst, OrderSide.BUY, entry_price=fill, stop_price=stop,
                           equity=100000, available_cash=95000, limits=LIMITS)
    qty = sizing.quantity
    while qty > 0:
        costs = paper_entry_economics(qty, fill, target*(1-half), stop*(1-half), buy=True,
                                      slippage=slip, fee_estimator=charges, stop_stress_bps=stress)
        if costs["stressed_net_stop_loss"] <= min(2000, sizing.risk_budget):
            break
        qty -= inst.lot_size
    if qty <= 0:
        return {"status": "size_rejected"}
    rr = costs["stressed_net_reward_risk"]
    result = dict(fill=fill, qty=int(qty), rr=rr, passed=rr >= 2, status="unresolved")
    if len(path) != min(24, slot(SESSION.square_off)-i) or not np.isfinite(path).all():
        return result
    outcome, mark, elapsed = "time", path[-1, 3], len(path)
    for step, (opening, high, low, _, _) in enumerate(path, 1):
        if low <= stop:
            outcome, mark, elapsed = "stop", min(stop, opening), step
            break
        if high >= target + inst.tick_size:
            outcome, mark, elapsed = "target", target, step
            break
    net = paper_round_trip(qty, fill, float(mark)*(1-half), buy=True, slippage=slip,
                           fee_estimator=charges)["net_pnl"]
    return dict(result, status="closed", outcome=outcome, pnl=net, exit_slot=i+elapsed,
                mfe_pct=max(0., 100*(float(path[:, 1].max())/fill-1)),
                mae_pct=max(0., 100*(1-float(path[:, 2].min())/fill)),
                touched=bool(path[:, 1].max() >= target),
                target_minutes=elapsed*5 if outcome == "target" else None)


def daily(frame):
    if frame.empty:
        return {}
    return dict(tuple(frame.groupby(frame.index.date)))


def grid(frame, day):
    # A missing afternoon must never remove an earlier proposal.
    stamps = pd.date_range(datetime.combine(day, START, IST), periods=slot(SESSION.market_close), freq="5min")
    if frame is None:
        return np.full((len(stamps), 5), np.nan)
    a = frame[~frame.index.duplicated(keep=False)].reindex(stamps)[FIELDS].to_numpy(dtype=float, copy=True)
    invalid = ((a[:, :4] <= 0).any(axis=1) | (a[:, 4] < 0)
               | (a[:, 1] < a[:, [0, 2, 3]].max(axis=1)) | (a[:, 2] > a[:, [0, 1, 3]].min(axis=1)))
    a[invalid] = np.nan
    return a


def episodes(symbol, inst, day, bars, index, fold):
    for plan in proposals(bars, index, inst.tick_size):
        at = datetime.combine(day, START, IST) + timedelta(minutes=5*plan["i"])
        yield dict(plan, symbol=symbol, day=str(day), fold=fold, hour=at.strftime("%H"), at=at.isoformat(),
                   **{name: evaluate(inst, plan, bars, name) for name in SCENARIOS})


def summarize(rows, days, scenario, passed=False):
    selected = [(r["day"], r[scenario]) for r in rows if not passed or r[scenario].get("passed")]
    closed = [(day, x) for day, x in selected if x["status"] == "closed"]
    values = [(day, x["exit_slot"], x["pnl"], x["rr"], x["touched"], x["outcome"]) for day, x in closed]
    stats = metrics(values, days)
    times = [x["target_minutes"] for _, x in closed if x["target_minutes"]]
    def average(field):
        return round(sum(x[field] for _, x in closed)/len(closed), 4) if closed else None
    by_day = defaultdict(list)
    for day, x in closed:
        by_day[day].append(x["pnl"])
    means = [sum(v)/len(v) for v in by_day.values()]
    # Conservative ranking statistic, not an iid trade confidence interval.
    lower = np.mean(means)-3*np.std(means, ddof=1)/sqrt(len(means)) if len(means)>1 else None
    return dict(stats, attempts=len(selected), independent_dates=len(means),
                unresolved=sum(x["status"] == "unresolved" for _, x in selected),
                mean_mfe_pct=average("mfe_pct"), mean_mae_pct=average("mae_pct"),
                stop_first_pct=round(100*sum(x["outcome"]=="stop" for _, x in closed)/len(closed), 2)
                if closed else None, median_target_minutes=float(np.median(times)) if times else None,
                target_hits=len(times), daily_score=round(float(lower), 3) if lower is not None else None)


def tables(rows, dates):
    groups = defaultdict(list)
    for r in rows:
        for key in ("rule", "symbol", "hour", "regime", "volatility"):
            groups[r["fold"], r["rule"], key, r[key]].append(r)
    result = []
    for (fold, rule, key, value), group in sorted(groups.items()):
        for name in SCENARIOS:
            for gated in (False, True):
                stats = summarize(group, len(dates[fold]), name, gated)
                if key != "rule" and gated and not stats["attempts"]:
                    continue
                result.append(dict(fold=fold, rule=rule, by=key, value=value, execution=name,
                                   cohort="passed" if gated else "all", **stats))
    return result


def freeze():
    paths = [Path(__file__), Path("scripts/india_watch_study.py"), Path("scripts/india_historical_learning.py"),
             Path("src/stockmarket/core/india_charges.py"), Path("src/stockmarket/core/sizing.py"), MANIFEST]
    return sha256(b"".join(p.read_bytes() for p in paths)).hexdigest()


def historical():
    _, annual = annual_learning()
    protocol = annual["protocol"]
    start, valid, test = (date.fromisoformat(protocol[k]) for k in ("start", "validation_start", "test_start"))
    dates, gaps = session_calendar(start, test-timedelta(days=1), CAL)
    if gaps:
        raise ValueError("Calendar coverage incomplete")
    folds = {d: "development" if d < valid else "validation" for d in dates
             if d < valid or str(d) not in protocol["known_prior_research_sessions"]}
    dates = {f: sorted(str(d) for d in folds if folds[d]==f) for f in ("development", "validation")}
    index = daily(load_cached("NIFTY50", CACHE))
    benchmark = {d: grid(index.get(d), d) for d in folds}
    digest = freeze()
    HOME.mkdir(parents=True, exist_ok=True)
    temp = HOME / "historical.tmp"
    rows, coverage = [], Counter()
    with temp.open("w", encoding="utf8") as stream:
        for symbol, inst in _instruments().items():
            history = daily(load_cached(symbol, CACHE))
            for d, fold in folds.items():
                if not membership(symbol, d):
                    continue
                bars = grid(history.get(d), d)
                complete = np.isfinite(bars).all() and np.isfinite(benchmark[d]).all()
                coverage["complete" if complete else "partial_or_missing"] += 1
                for r in episodes(symbol, inst, d, bars, benchmark[d], fold):
                    stream.write(json.dumps(r, allow_nan=False)+"\n")
                    rows.append(r)
            print(symbol, len(rows), flush=True)
    if digest != freeze():
        raise ValueError("Rules changed while running")
    stats = tables(rows, dates)
    temp.replace(HOME / "historical.jsonl")
    write_report(HOME / "historical.json", dict(status="SHADOW_ONLY", market="IN", version=digest,
                 external_ai_permitted=False, dates=dates, coverage=dict(coverage), tables=stats,
                 excluded_from=str(test), membership_verified=False, scenarios=SCENARIOS))


if __name__ == "__main__":
    historical()

