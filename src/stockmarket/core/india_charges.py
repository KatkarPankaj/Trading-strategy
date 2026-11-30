"""Estimated Zerodha resident-retail CNC charges for NSE cash equity."""

from decimal import Decimal, ROUND_CEILING


def estimate_cnc_leg(quantity: int, price: float, *, sell: bool, delivery: bool) -> float:
    """Round each leg conservatively for risk admission, including applicable DP."""
    turnover = Decimal(str(price)) * quantity
    brokerage = Decimal(0) if delivery else min(Decimal(20), turnover * Decimal("0.0003"))
    stt_rate = Decimal("0.001") if delivery else Decimal("0.00025") if sell else Decimal(0)
    stt = (turnover * stt_rate).to_integral_value(rounding=ROUND_CEILING)
    stamp = Decimal(0) if sell else turnover * (Decimal("0.00015") if delivery else Decimal("0.00003"))
    dp = Decimal("15.34") if delivery and sell else Decimal(0)
    taxable = brokerage + turnover * Decimal("0.000031701")  # NSE, SEBI and IPFT
    return float((taxable * Decimal("1.18") + stt + stamp + dp).quantize(
        Decimal("0.01"), rounding=ROUND_CEILING))


def stress_cnc_leg(quantity: int, price: float, *, sell: bool) -> float:
    """Use the higher settlement estimate while the eventual classification is unknown."""
    return max(estimate_cnc_leg(quantity, price, sell=sell, delivery=delivery)
               for delivery in (False, True))
