"""Estimated Zerodha resident-retail CNC charges for NSE cash equity."""

from collections.abc import Callable
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP


def cnc_leg_breakdown(quantity: int, price: float, *, sell: bool, delivery: bool,
                      conservative: bool = True) -> dict[str, Decimal]:
    """Return the components of the existing conservative per-leg estimate."""
    turnover = Decimal(str(price)) * quantity
    brokerage = Decimal(0) if delivery else min(Decimal(20), turnover * Decimal("0.0003"))
    stt_rate = Decimal("0.001") if delivery else Decimal("0.00025") if sell else Decimal(0)
    stt = (turnover * stt_rate).to_integral_value(
        rounding=ROUND_CEILING if conservative else ROUND_HALF_UP)
    stamp = Decimal(0) if sell else turnover * (Decimal("0.00015") if delivery else Decimal("0.00003"))
    dp = Decimal("15.34") if delivery and sell else Decimal(0)
    exchange = turnover * Decimal("0.0000307")
    sebi = turnover * Decimal("0.000001")
    ipft = turnover * Decimal("0.000000001")
    gst = (brokerage + exchange + sebi + ipft) * Decimal("0.18")
    parts = {"brokerage": brokerage, "stt": stt, "exchange": exchange, "sebi": sebi,
             "ipft": ipft, "gst": gst, "stamp": stamp, "dp": dp}
    pre_rounding = sum(parts.values(), Decimal(0))
    parts["paise_rounding"] = pre_rounding.quantize(Decimal("0.01"), rounding=ROUND_CEILING) - pre_rounding
    return parts


def estimate_cnc_leg(quantity: int, price: float, *, sell: bool, delivery: bool,
                     conservative: bool = True) -> float:
    """Round each leg conservatively for risk admission, including applicable DP."""
    return float(sum(cnc_leg_breakdown(
        quantity, price, sell=sell, delivery=delivery, conservative=conservative).values()))


def stress_cnc_leg(quantity: int, price: float, *, sell: bool) -> float:
    """Use the higher settlement estimate while the eventual classification is unknown."""
    return max(estimate_cnc_leg(quantity, price, sell=sell, delivery=delivery)
               for delivery in (False, True))


def paper_round_trip(
    quantity: int, entry_fill: float, target_quote: float, *, buy: bool,
    slippage: float, fee_estimator: Callable[[int, float, bool], float],
) -> dict[str, float]:
    """Estimate net P&L using executable leg prices and fees on each fill."""
    exit_fill = target_quote * (1 - slippage if buy else 1 + slippage)
    entry_fee = fee_estimator(quantity, entry_fill, not buy)
    exit_fee = fee_estimator(quantity, exit_fill, buy)
    gross = (exit_fill - entry_fill if buy else entry_fill - exit_fill) * quantity
    return {
        "entry_fill_price": entry_fill,
        "exit_fill_price": exit_fill,
        "entry_fee": entry_fee,
        "exit_fee": exit_fee,
        "gross_pnl_after_slippage": gross,
        "net_pnl": gross - entry_fee - exit_fee,
    }


def paper_entry_economics(
    quantity: int, entry_fill: float, target: float, stop: float, *, buy: bool,
    slippage: float, fee_estimator: Callable[[int, float, bool], float],
    stop_stress_bps: float = 0.0,
) -> dict[str, float]:
    inputs = {"buy": buy, "slippage": slippage, "fee_estimator": fee_estimator}
    reward = paper_round_trip(quantity, entry_fill, target, **inputs)
    loss = -paper_round_trip(quantity, entry_fill, stop, **inputs)["net_pnl"]
    stressed_stop = stop * (1 - stop_stress_bps / 10_000 * (1 if buy else -1))
    stressed_loss = -paper_round_trip(quantity, entry_fill, stressed_stop, **inputs)["net_pnl"]
    return {**reward, "net_stop_loss": loss, "stressed_net_stop_loss": stressed_loss,
            "net_reward_risk": reward["net_pnl"] / loss if loss > 0 else 0.0,
            "stressed_net_reward_risk": reward["net_pnl"] / stressed_loss if stressed_loss > 0 else 0.0}


def paper_stop_economics(quantity, entry_fill, stop, *, buy, slippage, fee_estimator, stop_stress_bps):
    stressed_stop = stop * (1 - stop_stress_bps / 10_000 * (1 if buy else -1))
    costs = paper_round_trip(quantity, entry_fill, stressed_stop, buy=buy,
                            slippage=slippage, fee_estimator=fee_estimator)
    return {"entry_fee": costs["entry_fee"], "stressed_net_stop_loss": -costs["net_pnl"]}
