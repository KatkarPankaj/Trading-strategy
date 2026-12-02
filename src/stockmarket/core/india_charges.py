"""Estimated Zerodha resident-retail CNC charges for NSE cash equity."""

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
