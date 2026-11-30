"""Compare target economics for an illustrative NSE cash trade, entirely offline."""

from decimal import Decimal, ROUND_HALF_UP


def estimated_charges(buy: Decimal, sell: Decimal, *, same_session: bool) -> Decimal:
    """Estimate one standard resident retail CNC buy and one sell for one scrip."""
    turnover = buy + sell
    brokerage = sum(min(value * Decimal("0.0003"), Decimal(20)) for value in (buy, sell)) \
        if same_session else Decimal(0)
    gst_base = brokerage + turnover * Decimal("0.000031701")  # NSE, SEBI and IPFT
    stt_base = sell * Decimal("0.00025") if same_session else turnover * Decimal("0.001")
    stt = stt_base.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    stamp = buy * (Decimal("0.00003") if same_session else Decimal("0.00015"))
    dp = Decimal(0) if same_session else Decimal("15.34")
    return (gst_base * Decimal("1.18") + stt + stamp + dp).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)


def main() -> None:
    buy = Decimal(5000)
    adverse_slippage = Decimal("0.0005")  # Illustrative 5 bps per leg
    print("Target | Gross | Same-day fees | Same-day net | Delivery fees | Delivery net")
    for percent in map(Decimal, ("0.8", "1.0", "1.2", "1.5", "2.0")):
        sell = buy * (1 + percent / 100)
        gross = sell - buy
        slipped_buy = buy * (1 + adverse_slippage)
        slipped_sell = sell * (1 - adverse_slippage)
        same_day = estimated_charges(slipped_buy, slipped_sell, same_session=True)
        delivery = estimated_charges(slipped_buy, slipped_sell, same_session=False)
        print(f"{percent}% | {gross:.2f} | {same_day:.2f} | {slipped_sell - slipped_buy - same_day:.2f}"
              f" | {delivery:.2f} | {slipped_sell - slipped_buy - delivery:.2f}")


if __name__ == "__main__":
    main()
