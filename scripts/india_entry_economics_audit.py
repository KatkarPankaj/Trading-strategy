from collections import Counter, defaultdict
from contextlib import closing
from math import isclose
import sqlite3
import json

from stockmarket.core.india_charges import cnc_leg_breakdown


def leg_costs(quantity, price, sell):
    return {key: float(value) for key, value in cnc_leg_breakdown(
        quantity, price, sell=sell, delivery=False, conservative=False).items()}


def booked_costs(path, start, end):
    """Attribute slippage by signed inventory changes, including short covers and partial fills."""
    costs = Counter()
    positions = defaultdict(int)
    basis_counts = Counter()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        # Opening inventory uses earlier fills. Restrict the cost report to this session.
        for symbol, side, qty, price, fee, slip, at in db.execute(
            "SELECT instrument_id,side,quantity,price,fee,slippage,timestamp FROM fills "
            "WHERE currency='INR' AND timestamp<? ORDER BY timestamp, rowid", (end,),
        ):
            direction = -1 if side == "SELL" else 1
            held = positions[symbol]
            exiting = min(qty, abs(held)) if held * direction < 0 else 0
            positions[symbol] += direction * qty
            if at < start:
                continue
            costs["booked_fees"] += fee
            costs["entry_slippage"] += slip * (qty - exiting) / qty
            costs["exit_slippage"] += slip * exiting / qty
            parts = leg_costs(qty, price, side == "SELL")
            if isclose(fee, sum(parts.values()), abs_tol=.005):
                costs.update(parts)
                basis_counts["fee_components_reconciled"] += 1
            else:
                costs["unattributed_booked_fees"] += fee
                basis_counts["fee_components_unreconciled"] += 1
            quote = price - direction * slip / qty
            if quote > 0:
                basis_counts["fill_slippage_measurements"] += 1
                costs["recorded_slippage_bps_sum"] += 10_000 * slip / qty / quote
            basis_counts["fills"] += 1
        for (payload,) in db.execute(
            "SELECT payload FROM paper_outcomes WHERE closed_at>=? AND closed_at<? AND known_at<?",
            (start, end, end),
        ):
            outcome = json.loads(payload)
            gross, fees, net = (float(outcome[key]) for key in ("gross_pnl", "fees", "net_pnl"))
            costs["closed_gross_after_slippage"] += gross
            costs["closed_fees"] += fees
            costs["closed_net"] += net
            basis_counts["closed_outcomes"] += 1
            basis_counts["closed_outcomes_reconciled"] += isclose(gross - fees, net, abs_tol=.005)
    total_bps = costs.pop("recorded_slippage_bps_sum", 0)
    if basis_counts["fill_slippage_measurements"]:
        costs["mean_recorded_slippage_bps"] = total_bps / basis_counts["fill_slippage_measurements"]
    return {"scope": "Synthetic paper ledger. Slippage is embedded in fill prices.",
            "counts": dict(basis_counts), "inr_or_labelled_bps": {key: round(value, 4)
                                                              for key, value in costs.items()}}


def modeled_entry_summary(rows):
    """Summarize both winning and losing closed paths with strictly pre-entry evidence."""
    counts = defaultdict(Counter)
    costs = Counter()
    seen = set()
    for symbol, trade in rows:
        evidence = trade.get("entry_economics")
        if not evidence or "net" not in trade:
            continue
        key = symbol, trade["entry"], trade["exit"], trade["strategy"], trade["side"]
        if key in seen:
            continue
        seen.add(key)
        costs.update(evidence["costs"])
        for label in ("all", evidence["entry_condition"], evidence["prior_move_cohort"]):
            group = counts[label]
            group["closed"] += 1
            group["positive_net"] += trade["net"] > 0
            group["net_inr"] += trade["net"]
            group["after_entry_favorable_pct_sum"] += evidence["after_entry_favorable_pct"]
            if evidence["prior_move_pct"] is not None:
                group["prior_move_pct_sum"] += evidence["prior_move_pct"]
                group["prior_move_covered"] += 1
    return {
        "scope": "Selected audit replays on real-market candles; modeled fills, no causal or holdout claim.",
        "modeled_costs_inr": {key: round(value, 2) for key, value in costs.items()},
        "conditions": {label: {"closed": group["closed"], "positive_net": group["positive_net"],
                               "net_inr": round(group["net_inr"], 2),
                               "net_expectancy_inr": round(group["net_inr"] / group["closed"], 2),
                               "mean_favorable_pct": round(group["after_entry_favorable_pct_sum"] / group["closed"], 3),
                               "mean_prior_15m_directional_pct": round(
                                   group["prior_move_pct_sum"] / group["prior_move_covered"], 3)
                               if group["prior_move_covered"] else None}
                       for label, group in counts.items()},
    }
