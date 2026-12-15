"""Continuous, read-only India evaluation-account price sleeve replay."""
from collections import Counter
from dataclasses import fields
from datetime import timedelta
from itertools import groupby
import json
from pathlib import Path
from statistics import mean
from types import SimpleNamespace

import pandas as pd

from scripts.india_orb_compare import SESSION, fee, paper_round_trip
from stockmarket.core.india_charges import paper_entry_economics
from stockmarket.core.market_stats import MarketStatsProvider, MarketStatsSettings
from stockmarket.core.models import Order, OrderSide, OrderType
from stockmarket.core.risk_portfolio import PortfolioRiskState, check_portfolio_limits
from stockmarket.core.settings import RiskSettings
from stockmarket.core.sizing import PaperCapitalAllocation


SLEEVES = {
    "A": (("low", .75), ("high", .25)),
    "B": (("low", .60), ("mid", .15), ("high", .25)),
    "C": (("all", 1.0),),
}


def price_band(price):
    if 200 <= price < 500:
        return "low"
    if 500 <= price < 1_000:
        return "mid"
    if 1_000 <= price <= 3_000:
        return "high"
    return "outside"


def evaluation_profile():
    path = Path(__file__).resolve().parents[1] / "config" / "india-paper-worker-8002.json"
    env = json.loads(path.read_text(encoding="utf-8"))["environment"]
    ints = {"max_open_positions", "max_trades_per_day", "max_orders_per_minute"}
    risk = RiskSettings(**{
        field.name: (int if field.name in ints else float)(env[field.name.upper()])
        for field in fields(RiskSettings)
    })
    capital = PaperCapitalAllocation(float(env["PAPER_STARTING_CASH"]),
                                     float(env["INDIA_PILOT_MIN_CAPITAL_RESERVE_INR"]),
                                     risk.max_open_positions)
    return (capital, risk, float(env["INDIA_SYNTHETIC_PAPER_DAILY_LOSS_INR"]),
            float(env["INDIA_SYNTHETIC_PAPER_CUMULATIVE_LOSS_INR"]), int(env["MAX_POSITION_QUANTITY"]),
            MarketStatsSettings(lookback_days=int(env.get("MARKET_STATS_LOOKBACK_DAYS", 20)),
                                reference_order_notional=capital.per_trade))


def allocation_comparison(opportunities, frames, daily_history, as_of, *, cohort):
    capital, risk, loss_limit, cumulative_limit, max_qty, stats_settings = evaluation_profile()
    limits = risk.to_portfolio_limits()
    slippage = risk.max_slippage_bps / 10_000
    ordered = sorted(opportunities, key=lambda row: (row["entry"], row["symbol"], row["strategy"]))
    entries = {at: list(rows) for at, rows in groupby(ordered, key=lambda row: pd.Timestamp(row["entry"]))}
    start = as_of.replace(hour=9, minute=15, second=0, microsecond=0)
    symbols = {row["symbol"] for row in ordered}
    candles = {symbol: frame.loc[start:as_of - timedelta(minutes=1)].to_dict("index")
               for symbol, frame in frames.items() if symbol in symbols}
    instruments = {"XNSE:" + symbol: SimpleNamespace(
        symbol=symbol, instrument_id="XNSE:" + symbol, currency="INR", timezone="Asia/Kolkata",
    ) for symbol in candles}
    models = {}
    for name, sleeves in SLEEVES.items():
        caps = {key: capital.budget * weight for key, weight in sleeves}
        active, completed, accepted = {}, [], []
        rejected = Counter()
        realized = drawdown = exposure_minutes = 0.0
        peak = capital.allocated_capital
        eligible = minutes = 0

        def positions():
            return {"XNSE:" + symbol: SimpleNamespace(currency="INR", quantity=pos["quantity"],
                                                      last_price=pos["mark"])
                    for symbol, pos in active.items()}

        provider = MarketStatsProvider(
            market_data=SimpleNamespace(get_ohlcv=lambda instrument, interval, begin, end:
                                        daily_history(instrument.symbol, begin, end)),
            instruments=instruments, portfolio=SimpleNamespace(positions=positions, rate_to_base=lambda _: 1),
            settings=stats_settings, clock=lambda: at,
        )

        def trip(pos):
            return paper_round_trip(pos["quantity"], pos["entry_fill"], pos["mark"], buy=True,
                                    slippage=slippage, fee_estimator=fee)

        def marked_pnl():
            return sum(p["quantity"] * p["mark"] - p["committed"] for p in active.values())

        unrealized = 0.0
        for at in pd.date_range(start, as_of, freq="min", inclusive="left"):
            orders = 0
            for symbol, pos in list(active.items()):
                candle = candles[symbol].get(at)
                if not candle or not candle["volume"]:
                    continue
                pos["mark"] = candle["open"]
                reason = pos.pop("pending_exit", None)
                if pos["mark"] <= pos["stop"]:
                    reason = "STOP"
                elif reason is None and pos["mark"] >= pos["target"]:
                    reason = "TARGET"
                if at.time() >= SESSION.square_off and reason is None:
                    reason = "FLATTEN"
                if reason:
                    result = trip(pos)
                    pos["favorable_pct"] = max(pos["favorable_pct"], 100 * (
                        result["exit_fill_price"] / pos["entry_fill"] - 1))
                    realized += result["net_pnl"]
                    completed.append({**pos, **result, "exit": at.isoformat(), "reason": reason,
                                      "minutes": (at - pos["entered_at"]).total_seconds() / 60,
                                      "slippage_inr": pos["quantity"] * (
                                          pos["entry_fill"] - pos["entry_quote"] +
                                          pos["mark"] - result["exit_fill_price"])})
                    del active[symbol]
                    orders += 1
            unrealized = marked_pnl()
            equity = capital.allocated_capital + realized + unrealized
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            for row in entries.get(at, ()):
                band = "all" if name == "C" else price_band(row["entry_quote"])
                if band not in caps:
                    rejected["outside_price_sleeves"] += 1
                    continue
                eligible += 1
                symbol = row["symbol"]
                if (at.time() >= SESSION.entry_cutoff or len(active) >= capital.max_positions
                        or symbol in active or len(accepted) >= risk.max_trades_per_day
                        or realized + unrealized <= -loss_limit or equity <= capital.allocated_capital - cumulative_limit):
                    rejected["portfolio_limit"] += 1
                    continue
                notionals = {s: p["quantity"] * p["mark"] for s, p in active.items()}
                gross = sum(notionals.values())
                sectors = Counter()
                for held, notional in notionals.items():
                    sectors[active[held]["sector"]] += notional
                committed = sum(p["committed"] for p in active.values())
                sleeve_used = sum(p["committed"] for p in active.values() if p["sleeve"] == band)
                max_cost = min(capital.per_trade, caps[band] - sleeve_used,
                               capital.budget + realized - committed, capital.budget - committed,
                               risk.max_total_notional_pct * equity - gross,
                               risk.max_sector_exposure_pct * equity - sectors[row["sector"]],
                               risk.max_position_notional_pct * equity)
                fill, lot = row["entry_fill"], row["lot"]
                quantity = min(max_qty, int(max(0, max_cost) / fill)) // lot * lot
                if not quantity:
                    rejected["cash_or_exposure_size"] += 1
                    continue
                iid = "XNSE:" + symbol
                stats = provider(iid)
                state = PortfolioRiskState(
                    equity=equity, peak_equity=peak, daily_pnl=realized + unrealized,
                    gross_notional_exposure=gross, sector=row["sector"], sector_exposure=sectors,
                    orders_last_minute=orders, **{key: stats.get(key) for key in (
                        "correlated_exposure", "average_daily_traded_value", "expected_slippage_bps")},
                )
                while quantity:
                    costs = paper_entry_economics(
                        quantity, fill, row["target"], row["stop"], buy=True, slippage=slippage,
                        fee_estimator=fee, stop_stress_bps=40,
                    )
                    notional = fill * quantity
                    cash_cost = notional + costs["entry_fee"]
                    if (cash_cost <= max_cost and costs["net_pnl"] > 0
                            and costs["stressed_net_stop_loss"] <= min(
                                equity * risk.risk_per_trade_pct, loss_limit + realized + unrealized)):
                        break
                    quantity -= lot
                if not quantity:
                    rejected["cash_or_after_cost_risk"] += 1
                    continue
                order = Order(iid, symbol, OrderSide.BUY, quantity, OrderType.MARKET, at)
                violation = check_portfolio_limits(limits, state, order, reference_price=fill,
                                                   notional=notional, stop_loss=row["stop"])
                if violation:
                    rejected[violation[0]] += 1
                    continue
                active[symbol] = {**row, "quantity": quantity, "committed": cash_cost, "sleeve": band,
                                  "entered_at": at, "mark": row["entry_quote"], "favorable_pct": 0.0}
                accepted.append(active[symbol])
                orders += 1
            for symbol, pos in active.items():
                candle = candles[symbol].get(at)
                if not candle or not candle["volume"]:
                    continue
                if candle["low"] <= pos["stop"]:
                    pos["pending_exit"] = "STOP"
                else:
                    favorable = candle["high"] * (1 - slippage)
                    pos["favorable_pct"] = max(pos["favorable_pct"], 100 * (favorable / pos["entry_fill"] - 1))
                    if candle["high"] >= pos["target"]:
                        pos["pending_exit"] = "TARGET"
                pos["mark"] = candle["close"]
            unrealized = marked_pnl()
            equity = capital.allocated_capital + realized + unrealized
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            exposure_minutes += sum(p["quantity"] * p["mark"] for p in active.values())
            minutes += 1

        gains = sum(max(0, row["net_pnl"]) for row in completed)
        losses = -sum(min(0, row["net_pnl"]) for row in completed)
        bands = {}
        for band in ("low", "mid", "high", "outside"):
            moves = [row["favorable_pct"] for row in accepted if price_band(row["entry_quote"]) == band]
            bands[band] = {"entries": len(moves), "mean_executable_favorable_pct": round(mean(moves), 3) if moves else None}
        models[name] = {
            "sleeve_caps_inr": caps, "eligible": eligible, "entered": len(accepted), "closed": len(completed),
            "shares": sum(row["quantity"] for row in accepted), "open_at_cutoff": sorted(active),
            "unresolved_flatten": sorted(active) if as_of.time() > SESSION.square_off else [],
            "realized_net_inr": round(realized, 2), "unrealized_mark_to_market_inr": round(unrealized, 2),
            "unrealized_liquidation_net_inr": round(sum(trip(p)["net_pnl"] for p in active.values()), 2),
            "total_equity_inr": round(capital.allocated_capital + realized + unrealized, 2),
            "fees_booked_inr": round(sum(r["entry_fee"] + r["exit_fee"] for r in completed)
                                     + sum(trip(p)["entry_fee"] for p in active.values()), 2),
            "slippage_booked_inr": round(sum(r["slippage_inr"] for r in completed) + sum(
                p["quantity"] * (p["entry_fill"] - p["entry_quote"]) for p in active.values()), 2),
            "net_expectancy_inr": round(realized / len(completed), 2) if completed else None,
            "profit_factor": round(gains / losses, 3) if losses else None,
            "equity_drawdown_inr": round(drawdown, 2),
            "capital_utilization_pct": round(100 * exposure_minutes / (capital.budget * minutes), 2) if minutes else 0,
            "mean_closed_holding_minutes": round(mean(row["minutes"] for row in completed), 2) if completed else None,
            "exit_reasons": dict(Counter(row["reason"] for row in completed)),
            "price_band_movement": bands, "rejections": dict(rejected),
        }
    return {"cohort": cohort, "opportunities": len(ordered), "profile": capital.as_mapping(), "models": models}
