"""Offline, long-only WATCH opportunity study. No ledger, network or worker access."""
from collections import Counter, defaultdict
from datetime import date
from functools import lru_cache
import json
from math import ceil

import numpy as np

from scripts.india_historical_learning import (
    CACHE, LIMITS, SESSION, _instruments, complete_days, default_markets, fee, load_cached,
    membership, session_calendar, size_position,
)
from stockmarket.core.ai.historical_learning import ROOT, annual_learning
from stockmarket.core.india_charges import paper_entry_economics, paper_round_trip
from stockmarket.core.models import OrderSide

OUTPUT = ROOT / "IN" / "watch-study.json"
WINDOWS = (21, 1, 3, 6, 9)
SCENARIOS = {"reference": (.002, .0002, 40), "adverse": (.0035, .0005, 60)}
charges = lru_cache(maxsize=50000)(fee)


def triggers(bars, baseline, cutoff):
    """One first confirmation per condition and variant. Index i is the next open."""
    _, high, low, close, volume = bars.T
    vwap = np.cumsum((high + low + close) * volume / 3) / np.maximum(volume.cumsum(), 1)
    tr = np.maximum(high - low, np.abs(high - np.r_[close[0], close[:-1]]))
    tr = np.maximum(tr, np.abs(low - np.r_[close[0], close[:-1]]))
    seen = set()
    for i in range(2, cutoff):
        if volume[i-1] <= 0:
            break
        conditions = []
        if i >= 4 and close[i-1] > max(high[i-4:i-1]):
            conditions.append("breakout")
        if i >= 3 and close[i-1] > close[i-2] > close[i-3]:
            conditions.append("momentum")
        if low[i-2] <= vwap[i-2] < close[i-1] and close[i-1] > vwap[i-1]:
            conditions.append("vwap_pullback")
        if not conditions:
            continue
        seasonal = baseline[i-1]
        for w in WINDOWS:
            if i < w:
                continue
            normal = volume[i-21:i-1].mean() if w == 21 else seasonal
            if normal <= 0 or volume[i-1] < 1.2 * normal:
                continue
            for condition in conditions:
                if (w, condition) not in seen:
                    seen.add((w, condition))
                    yield i, w, condition, tr[max(0, i-14):i].mean()


def simulate(inst, bars, i, atr, flatten, scenario, stop_kind):
    slip, half, stress = SCENARIOS[scenario]
    tick = inst.tick_size
    last = float(bars[i, 0])
    fill = last * (1 + half) * (1 + slip)
    edge = ceil(fill / tick - 1e-9) * tick
    raw = {"fixed": last * .996, "volatility": last - 1.5 * atr,
           "structure": min(bars[max(0, i-3):i, 2]) - tick}[stop_kind]
    stop = ceil(raw / tick - 1e-9) * tick
    if not 0 < stop < last:
        return None
    target = ceil((edge + 2.5 * (edge - stop)) / tick - 1e-9) * tick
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
        return None
    end = min(i + 24, flatten)
    path = bars[i:end]
    touched = bool(path[:, 1].max() >= target)
    reason, mark, exit_slot = "time", path[-1, 3], end
    for j, (opening, high, low, _, _) in enumerate(path, i):
        if low <= stop:
            reason, mark, exit_slot = "stop", min(opening, stop), j+1
            break
        if high >= target + tick:
            reason, mark, exit_slot = "target", target, j+1
            break
    pnl = paper_round_trip(qty, fill, mark*(1-half), buy=True, slippage=slip,
                           fee_estimator=charges)["net_pnl"]
    return exit_slot, pnl, costs["stressed_net_reward_risk"], touched, reason


def metrics(samples, days):
    # Aggregate simultaneous closes before measuring closed-P&L drawdown.
    sequence = Counter()
    for day, slot, pnl, *_ in samples:
        sequence[day, slot] += pnl
    curve = np.cumsum([0] + [sequence[k] for k in sorted(sequence)])
    n = len(samples)
    profits = [x[2] for x in samples]
    loss = -sum(min(p, 0) for p in profits)
    return dict(n=n, sessions=days, per_day=round(n/days, 3) if days else None,
                net_inr=round(sum(profits), 2), win_pct=round(100*sum(p>0 for p in profits)/n, 2) if n else None,
                expectancy=round(sum(profits)/n, 2) if n else None,
                profit_factor=round(sum(max(p, 0) for p in profits)/loss, 3) if loss else None,
                drawdown=round(float(max(np.maximum.accumulate(curve)-curve)), 2),
                touch_pct=round(100*sum(x[4] for x in samples)/n, 2) if n else None,
                target_first_pct=round(100*sum(x[5]=="target" for x in samples)/n, 2) if n else None,
                mean_stressed_rr=round(sum(x[3] for x in samples)/n, 3) if n else None,
                passed=sum(int(x[3]>=2) for x in samples))


def run():
    _, annual = annual_learning()
    protocol = annual["protocol"]
    start, end, valid, test = (date.fromisoformat(protocol[k]) for k in
                              ("start", "end", "validation_start", "test_start"))
    calendar = default_markets().get("IN").calendar_for("XNSE")
    sessions, gaps = session_calendar(start, end, calendar)
    if gaps:
        raise ValueError("Unverified calendar")
    excluded = set(protocol["known_prior_research_sessions"])
    folds = {d: "development" if d < valid else "validation" if d < test else "test"
             for d in sessions if d < valid or str(d) not in excluded}
    covered = defaultdict(set)
    groups = defaultdict(list)
    coverage = Counter()
    starts = calendar.open_time.hour * 60 + calendar.open_time.minute
    def slot(t):
        return (t.hour*60 + t.minute - starts)//5
    for symbol, inst in _instruments().items():
        frame = load_cached(symbol, CACHE)
        if frame.empty:
            coverage["missing_symbols"] += 1
            continue
        history = []
        daily = complete_days(frame, sessions, calendar)
        for day in sessions:
            if day not in daily:
                coverage["missing_or_invalid_days"] += 1
                history.clear()
                continue
            bars = daily[day].to_numpy(dtype=float)
            times = daily[day].index
            history.append(bars[:,4])
            if len(history) < 21 or day not in folds or not membership(symbol, day):
                continue
            coverage["eligible_symbol_days"] += 1
            covered[folds[day]].add(str(day))
            baseline = np.mean(history[-21:-1], axis=0)
            cache = {}
            for i, w, strategy, atr in triggers(bars, baseline, slot(SESSION.entry_cutoff)):
                hour = times[i].strftime("%H")
                for scenario in SCENARIOS:
                    for kind in ("fixed", "volatility", "structure"):
                        key = i, scenario, kind
                        if key not in cache:
                            cache[key] = simulate(inst, bars, i, atr, slot(SESSION.square_off), scenario, kind)
                        group = groups[folds[day], w, kind, scenario]
                        if cache[key] is not None:
                            group.append((day, *cache[key], strategy, symbol, hour))
                        else:
                            coverage["invalid_bracket_or_size_rows"] += 1
        print(symbol, coverage["eligible_symbol_days"], flush=True)
    summary, details = [], []
    for (fold, w, kind, scenario), rows in sorted(groups.items()):
        meta = dict(fold=fold, candles=w, stop=kind, execution=scenario)
        for cohort, sample in (("all", rows), ("passed", [x for x in rows if x[3]>=2])):
            summary.append({**meta, "cohort":cohort, **metrics(sample, len(covered[fold]))})
            for ix, dimension in enumerate(("strategy","symbol","hour"), 6):
                buckets = defaultdict(list)
                for row in sample:
                    buckets[row[ix]].append(row)
                for value, subset in buckets.items():
                    details.append({**meta, "cohort":cohort, "by":dimension, "value":value,
                                    **metrics(subset, len(covered[fold]))})
    report = dict(status="SHADOW_ONLY", market="IN", external_ai_permitted=False,
                  start=str(start), end=str(end), test_start=str(test), validation_start=str(valid),
                  excluded=sorted(excluded), coverage=dict(coverage), scenarios=SCENARIOS,
                  sessions={fold: sorted(days) for fold, days in covered.items()},
                  summary=summary, details=details)
    temp = OUTPUT.with_suffix(".tmp")
    temp.write_text(json.dumps(report, allow_nan=False), encoding="utf8")
    temp.replace(OUTPUT)


if __name__ == "__main__":
    run()

