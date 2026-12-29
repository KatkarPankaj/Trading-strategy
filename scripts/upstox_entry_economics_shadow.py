"""Reprice frozen Upstox long-entry cohorts with independent advisory exit variants."""

import argparse
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, time, timedelta
import json
from pathlib import Path

import pandas as pd

from scripts.india_market_opportunity_audit import BAR, IST, SESSION, STRATEGIES, bars
from scripts.india_orb_compare import fee, paper_round_trip
from scripts.upstox_quantitative_pilot import MANIFEST, ROOT, load_symbol
from stockmarket.core.india_charges import paper_entry_economics
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass

SLIPPAGE = .002
STOP_STRESS_BPS = 40
RATIOS = (.5, .75, 1, 1.5, 2)
DEVIATIONS = (20, 30, 40)
HOLD_MINUTES = (15, 30, 60)


def result(quantity, entry, quote):
    return paper_round_trip(quantity, entry, quote, buy=True, slippage=SLIPPAGE, fee_estimator=fee)


def simulate(candles, at, entry, stop, target, quantity, half, *, minutes=None,
             trail=None, limit=False):
    """Use next open after a touch. Resolve two-sided bars with the stop first."""
    expires = at + timedelta(minutes=minutes) if minutes else None
    close = datetime.combine(at.date(), SESSION.square_off, IST)
    active_stop = stop
    pending = None
    for i, row in enumerate(candles.loc[at:close].itertuples()):
        stamp = row.Index
        bid = row.open * (1 - half)
        if (pending or row.open <= active_stop or (row.open >= target and (i or not limit))
                or stamp >= close or (expires and stamp >= expires)):
            return stamp.isoformat(), result(quantity, entry, bid)
        if row.low <= active_stop:
            pending = "stop"
        elif row.high >= target and (i or not limit):
            pending = "target"
        if trail and row.close >= entry + trail:
            active_stop = max(active_stop, row.close - trail)
    return None


def read_candidate(record, frame, instrument, half):
    allocation = record["allocation"]
    original = record["trade"]
    at = pd.Timestamp(allocation["entry"]).tz_convert(IST)
    signal_at = datetime.combine(at.date(), time.fromisoformat(original["signal"]), IST)
    midnight = datetime.combine(at.date(), time.min, IST)
    history = pd.concat([bars(frame.loc[frame.index < midnight]).tail(21),
                         bars(frame.loc[midnight:signal_at - timedelta(minutes=1)])])
    signal = STRATEGIES[record["strategy"]].evaluate(
        replace(instrument, shortable=True), history, SESSION, as_of=signal_at)
    if not signal.intent.is_entry or signal.intent.order_side.value != "BUY":
        return None
    trigger = signal.entry_price
    ask = allocation["entry_quote"] * (1 + half)
    entry = ask * (1 + SLIPPAGE)
    stop, target, quantity = (allocation[key] for key in ("stop", "target", "lot"))
    quantity = min(original["quantity"], int(25_000 / (entry * quantity)) * quantity)
    if not quantity or not stop < entry < target:
        return None
    candles = frame.loc[str(at.date())]
    prior = candles.loc[candles.index < at].tail(20)
    previous = prior.close.shift()
    atr = pd.concat([prior.high - prior.low, (prior.high - previous).abs(),
                     (prior.low - previous).abs()], axis=1).max(axis=1).mean()
    costs = paper_entry_economics(quantity, entry, target * (1 - half), stop * (1 - half),
                                 buy=True, slippage=SLIPPAGE,
                                 fee_estimator=fee, stop_stress_bps=STOP_STRESS_BPS)
    deviation = (entry / trigger - 1) * 10_000
    baseline = simulate(candles, at, entry, stop, target, quantity, half)
    if baseline is None:
        return None
    out = {"baseline": baseline}
    for ratio in RATIOS:
        out[f"net_rr_{ratio:g}"] = baseline if costs["stressed_net_reward_risk"] >= ratio else None
    for cap in DEVIATIONS:
        out[f"entry_deviation_{cap}bps"] = baseline if deviation <= cap else None
    for minutes in HOLD_MINUTES:
        out[f"hold_{minutes}m"] = simulate(candles, at, entry, stop, target, quantity, half, minutes=minutes)
    out["volatility_stop"] = simulate(candles, at, entry, max(stop, entry - 2 * atr), target, quantity, half)
    out["trailing"] = simulate(candles, at, entry, stop, target, quantity, half, trail=2 * atr)
    out["limit_entry"] = None
    limit_expiry = min(at + BAR, datetime.combine(at.date(), SESSION.entry_cutoff, IST)
                       - timedelta(minutes=1))
    limit_window = candles.loc[at + timedelta(minutes=1):limit_expiry]
    for stamp, row in limit_window.iterrows():
        # Require a trade through the limit after allowing for the modeled ask and one full tick.
        if row.low * (1 + half) <= trigger - instrument.tick_size and stop < trigger < target:
            out["limit_entry"] = simulate(candles, stamp, trigger, stop, target, quantity, half, limit=True)
            break
    return {"decision_at": at.isoformat(), "signal_at": signal_at.isoformat(),
            "symbol": instrument.symbol, "strategy": record["strategy"],
            "trigger": trigger, "reference_price": allocation["entry_quote"],
            "modeled_bid": allocation["entry_quote"] * (1 - half), "modeled_ask": ask,
            "executable_entry": entry, "quantity": quantity, "stop": stop, "target": target,
            "entry_deviation_bps": deviation, "atr_1m": atr,
            "relative_volume": (original.get("research_entry_evidence") or {}).get("relative_volume"),
            "remaining_net_reward": costs["net_pnl"], "stressed_net_loss": costs["stressed_net_stop_loss"],
            "net_reward_risk": costs["net_reward_risk"],
            "stressed_net_reward_risk": costs["stressed_net_reward_risk"],
            "modeled_entry_fee": costs["entry_fee"],
            "modeled_target_fee": costs["exit_fee"],
            "saved_baseline_net": original.get("net", original.get("marked_net")), "results": out}


def scores(rows, name):
    trades, rejected_winners, avoided_losers = [], 0, 0
    for row in rows:
        outcome = row["results"][name]
        baseline_net = row["results"]["baseline"][1]["net_pnl"]
        if outcome is not None:
            trades.append(outcome)
        else:
            rejected_winners += baseline_net > 0
            avoided_losers += baseline_net < 0
    trades.sort(key=lambda item: item[0])
    nets = [trade["net_pnl"] for _, trade in trades]
    gross = [trade["gross_pnl_after_slippage"] for _, trade in trades]
    wins, losses = [net for net in nets if net > 0], [-net for net in nets if net < 0]
    equity = peak = drawdown = 0
    for net in nets:
        equity += net
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    mean = lambda seq: round(sum(seq) / len(seq), 2) if seq else None
    return {"trades": len(nets), "unfilled_or_filtered": len(rows) - len(nets),
            "rejected_winners": rejected_winners, "avoided_losers": avoided_losers,
            "gross_expectancy_after_slippage_before_fees": mean(gross), "net_expectancy": mean(nets),
            "net_pnl": round(sum(nets), 2), "profit_factor": round(sum(wins) / sum(losses), 4) if losses else None,
            "avg_win": mean(wins), "avg_loss": mean(losses), "closed_sample_drawdown": round(drawdown, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cohort", type=Path, default=ROOT / "quantitative-pilot-v2")
    parser.add_argument("--candles", type=Path, default=ROOT / "historical-pilot-1m")
    parser.add_argument("--output", type=Path, default=ROOT / "entry-economics-shadow-v1")
    parser.add_argument("--spread-bps", type=float, default=10)
    args = parser.parse_args()
    if not 0 <= args.spread_bps <= 100:
        parser.error("Spread must be 0 to 100 basis points")
    registry = default_markets().get("IN")
    groups = defaultdict(list)
    skipped = 0
    for item in json.loads(MANIFEST.read_text(encoding="utf-8")):
        fields = {key: value for key, value in item.items() if key not in {"market", "asset_class"}}
        instrument = registry.instrument(asset_class=AssetClass(item["asset_class"]), **fields)
        frame = load_symbol(instrument.symbol, args.candles)
        checkpoint = args.cohort / f"{instrument.symbol}.json"
        for row in json.loads(checkpoint.read_text(encoding="utf-8")):
            if not row["trade"] or row["trade"]["side"] != "LONG":
                continue
            candidate = read_candidate(row, frame, instrument, args.spread_bps / 20_000)
            if candidate is None:
                skipped += 1
            else:
                groups[row["strategy"]].append(candidate)
    rows = [row for group in groups.values() for row in group]
    names = list(rows[0]["results"])
    dates = json.loads((args.cohort / "inputs.json").read_text(encoding="utf-8"))["dates"]
    windows = (dates[:18], dates[18:24], dates[24:])
    report = {"status": "DEVELOPMENT_ONLY", "scope": "Independent long first-entry observations",
              "outside_comparable_cohort": skipped, "modeled_full_spread_bps": args.spread_bps,
              "market_slippage_bps_per_leg": 20, "stop_stress_bps": STOP_STRESS_BPS,
              "all": {name: scores(rows, name) for name in names},
              "chronological_blocks": [
                  {"sessions": block, "policies": {
                      name: scores([row for row in rows if row["decision_at"][:10] in block], name)
                      for name in names}}
                  for block in windows],
              "by_strategy": {key: {name: scores(group, name) for name in names}
                              for key, group in groups.items()}}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    # Keep future-dependent outcomes out of the feature file and join only offline.
    keyed = [{**row, "candidate_id": i} for i, row in enumerate(rows)]
    pd.DataFrame([{key: val for key, val in row.items() if key not in {"results", "saved_baseline_net"}}
                  for row in keyed]).to_csv(args.output / "features.csv", index=False)
    pd.DataFrame([{"candidate_id": row["candidate_id"], "policy": name, "exit_at": outcome[0],
                   "net_pnl": outcome[1]["net_pnl"]}
                  for row in keyed for name, outcome in row["results"].items() if outcome]
                 ).to_csv(args.output / "labels.csv", index=False)
    print(json.dumps(report["all"]))


if __name__ == "__main__":
    main()
