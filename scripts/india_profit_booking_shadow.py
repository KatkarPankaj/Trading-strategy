"""Fixed-entry, after-cost profit-booking comparisons for the India paper audit."""

from collections import defaultdict
from math import floor
from statistics import mean, median

from stockmarket.core.india_charges import stress_cnc_leg

RUPEE_THRESHOLDS = (50, 100, 150, 200)
PERCENT_THRESHOLDS = (.0025, .005)


def profit_booking_replay(quotes, *, entry, quantity, entry_fee, buy, lot, stop, target,
                          fee, slippage=.002):
    """Evaluate predefined exit arms at the same quotes, with the stop taking priority."""
    sign = 1 if buy else -1
    allocation = entry * quantity

    def net(qty, quote):
        execution = quote * (1 - sign * slippage)
        return sign * (execution - entry) * qty - fee(qty, execution, buy)

    policies = {"fixed_target": None, **{f"net_inr_{n}": n for n in RUPEE_THRESHOLDS},
                **{f"net_pct_{p * 100:g}": allocation * p for p in PERCENT_THRESHOLDS},
                "trailing": None, "partial": None, "momentum": None}
    results = {}
    for name, threshold in policies.items():
        peak = float("-inf")
        remaining, proceeds = quantity, 0.
        partial_at = None
        exit_record = None
        for index, (at, quote) in enumerate(quotes):
            profit = proceeds + net(remaining, quote) - entry_fee
            peak = max(peak, profit)
            reason = ("STOP" if sign * (quote - stop) <= 0 else
                      "TARGET" if sign * (quote - target) >= 0 else
                      "SESSION_FLATTEN" if (at.hour, at.minute) >= (15, 20) else None)
            if reason is None and threshold is not None and profit >= threshold:
                reason = "PROFIT_THRESHOLD"
            if reason is None and name == "trailing" and peak >= 50 and profit <= peak - 25:
                reason = "TRAIL_25_AFTER_NET_50"
            if (reason is None and name == "momentum" and index >= 15 and profit > 0
                    and sign * (quote - quotes[index - 15][1]) <= 0):
                reason = "MOMENTUM_FADED_WHILE_NET_POSITIVE"
            if reason is not None:
                exit_record = {"status": reason, "at": at.isoformat(), "net_inr": round(profit, 2)}
                if partial_at is not None:
                    exit_record.update(partial_at=partial_at, partial_quantity=quantity - remaining)
                break
            if reason is None and name == "partial" and remaining == quantity and profit >= 50:
                half = floor(quantity / (2 * lot)) * lot
                if half and net(half, quote) - entry_fee * half / quantity > 0:
                    proceeds += net(half, quote)
                    remaining -= half
                    partial_at = at.isoformat()
        results[name] = (exit_record or
                         {"status": "OPEN_AT_CUTOFF", "marked_net_inr": round(
                             proceeds + net(remaining, quotes[-1][1]) - entry_fee, 2)})
    return results


def conservative_quantity(*, entry, stop, approved, lot, buy, risk_budget, slippage=.002):
    """Test down-sizing only, keeping the original approved quantity as the ceiling."""
    sign = 1 if buy else -1
    slipped_stop = stop * (1 - sign * slippage)
    for qty in range(approved, 0, -lot):
        loss = max(0., sign * (entry - slipped_stop) * qty)
        loss += stress_cnc_leg(qty, entry, sell=not buy) + stress_cnc_leg(qty, slipped_stop, sell=buy)
        if loss <= risk_budget:
            return qty
    return 0


def price_bands(observations, fee, *, capital=25_000):
    boundaries = [(100, 250, "100–250"), (250, 500, "250–500"), (500, 1000, "500–1,000"),
                  (1000, 2000, "1,000–2,000"), (2000, float("inf"), "2,000+")]
    buckets = {label: [] for _, _, label in boundaries}
    for values in observations:
        price = values["price_at_window_start"]
        group = next((label for lower, upper, label in boundaries if lower <= price < upper), None)
        if group is None:
            continue
        buy, sell = price * 1.002, price * 1.008 * .998
        qty = int(capital // buy)
        while qty > 0 and qty * buy + fee(qty, buy, False) > capital:
            qty -= 1
        scenario_net = qty * (sell - buy) - fee(qty, buy, False) - fee(qty, sell, True) if qty else 0.
        buckets[group].append((qty, scenario_net, abs(values["move_pct"]),
                               values["traded_value_proxy_inr"], values["minute_return_volatility_pct"]))
    labels = ("quantity", "net_for_same_0_8_pct_move_inr", "absolute_window_move_pct",
              "window_traded_value_proxy_inr", "minute_return_volatility_pct")
    return {"capital_inr": capital, "scenario": "Same hypothetical +0.8% move, both legs slipped and charged.",
            "bands": {key: {"names": len(group), **{
                f"median_{label}": round(median(values), 4) if values else None
                for i, label in enumerate(labels)
                for values in ([row[i] for row in group if row[i] is not None],)
            }} for key, group in buckets.items()}}


def policy_statistics(rows, parse_time):
    grouped = defaultdict(list)
    for row in rows:
        for name, result in row["profit_booking_policies"].items():
            if "net_inr" in result:
                grouped[name].append((row, result))
    summary = {}
    for name, group in grouped.items():
        ordered = sorted(group, key=lambda item: parse_time(item[1]["at"]))
        profits = [result["net_inr"] for _, result in ordered]
        gain = sum(n for n in profits if n > 0)
        loss = -sum(n for n in profits if n < 0)
        equity = peak = drawdown = 0.
        for pnl in profits:
            equity += pnl
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        minutes = [(parse_time(result["at"]) - parse_time(row["entry_at"])).total_seconds() / 60
                   for row, result in ordered]
        capital_time = []
        for (row, result), held in zip(ordered, minutes):
            released = (row["capital_inr"] * result["partial_quantity"] / row["quantity"]
                        * (parse_time(result["at"]) - parse_time(result["partial_at"])).total_seconds() / 60
                        if result.get("partial_at") else 0.)
            capital_time.append(row["capital_inr"] * held - released)
        summary[name] = {"closed": len(profits), "net_inr": round(sum(profits), 2),
                         "expectancy_inr": round(mean(profits), 2),
                         "profit_factor": round(gain / loss, 3) if loss else None,
                         "realized_drawdown_inr": round(drawdown, 2),
                         "median_hold_minutes": round(median(minutes), 2),
                         "capital_inr_minutes": round(sum(capital_time), 2)}
    return summary
