"""Modeled US listed-equity intraday paper execution costs in USD."""
from decimal import Decimal, ROUND_CEILING


# Conservative proxy for liquid equities. The quote is treated as the midpoint.
US_PAPER_HALF_SPREAD_BPS = 2
US_PAPER_EXECUTION_SLIPPAGE_BPS = 3
US_PAPER_FRICTION_BPS = US_PAPER_HALF_SPREAD_BPS + US_PAPER_EXECUTION_SLIPPAGE_BPS


def us_paper_fee(quantity: int, price: float, sell: bool) -> float:
    """Model zero retail commission with 2026 SEC and FINRA sell-side fees."""
    if not sell:
        return 0.0
    section_31 = Decimal(str(price)) * quantity * Decimal("0.0000206")
    activity_fee = min(Decimal("9.79"), Decimal("0.000195") * quantity)
    return float((section_31 + activity_fee).quantize(Decimal("0.01"), rounding=ROUND_CEILING))
