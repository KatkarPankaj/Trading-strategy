"""Compare target economics for an illustrative NSE cash trade, entirely offline."""

from decimal import Decimal, ROUND_HALF_UP

from stockmarket.core.india_charges import cnc_leg_breakdown, stress_cnc_leg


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
    print("Production admission example: 50 shares at INR 100, exit INR 100.80, 20 bps per leg")
    buy_leg = cnc_leg_breakdown(50, 100.0, sell=False, delivery=True)
    sell_leg = cnc_leg_breakdown(50, 100.8, sell=True, delivery=True)
    for name, buy_amount in buy_leg.items():
        print(f"{name}: {buy_amount + sell_leg[name]:.8f}")
    fees = sum(buy_leg.values()) + sum(sell_leg.values())
    assert fees == Decimal(str(stress_cnc_leg(50, 100.0, sell=False))) + Decimal(
        str(stress_cnc_leg(50, 100.8, sell=True)))
    slippage = Decimal("20.08")
    print(f"fees={fees:.2f}, slippage={slippage:.2f}, extra buffer=0.00, total={fees + slippage:.2f}")
    print(f"gross=40.00, admission net={Decimal(40) - fees - slippage:.2f}")
    normal = estimated_charges(Decimal(5000), Decimal(5040), same_session=True)
    print(f"same-session normal fees={normal:.2f}, net after the same slippage={Decimal(40) - normal - slippage:.2f}")
    print()
    buy = Decimal(5000)
    print("Target | Gross | Same-day fees | Same-day net | Delivery stress fees | Delivery stress net")
    for percent in map(Decimal, ("0.8", "1.0", "1.2", "1.5", "2.0")):
        sell = buy * (1 + percent / 100)
        gross = sell - buy
        allowance = (buy + sell) * Decimal("0.002")
        same_day = estimated_charges(buy, sell, same_session=True)
        delivery = Decimal(str(stress_cnc_leg(50, 100.0, sell=False))) + Decimal(
            str(stress_cnc_leg(50, float(sell / 50), sell=True)))
        print(f"{percent}% | {gross:.2f} | {same_day:.2f} | {gross - allowance - same_day:.2f}"
              f" | {delivery:.2f} | {gross - allowance - delivery:.2f}")


if __name__ == "__main__":
    main()
