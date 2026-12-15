from datetime import datetime
from math import sin

import pandas as pd

from scripts.india_price_allocation_shadow import allocation_comparison, evaluation_profile, price_band


def when(clock):
    return datetime.fromisoformat(f"2026-12-10T{clock}:00+05:30")


def history(symbol, start, end):
    index = pd.date_range(end - pd.Timedelta(days=31), periods=30, freq="D")
    return pd.DataFrame({"close": [100 + index / 10 + sin(index) for index in range(30)],
                         "volume": 1_000_000}, index=index)


def opportunity(symbol, price, clock="10:00"):
    return dict(symbol=symbol, strategy="orb_vwap", sector=symbol, lot=1,
                entry=when(clock).isoformat(), entry_quote=price, entry_fill=price * 1.002,
                target=price * 1.02, stop=price * .996)


def frame(price):
    return pd.DataFrame({"open": price, "high": price * 1.01, "low": price,
                         "close": price * 1.005, "volume": 1000},
                        index=pd.date_range(when("09:15"), when("15:29"), freq="min"))


def test_evaluation_profile_and_price_sleeve_boundaries():
    capital, risk, daily, cumulative, _, _ = evaluation_profile()
    assert (capital.allocated_capital, capital.budget, capital.per_trade) == (100_000, 95_000, 31666.66)
    assert (risk.max_total_notional_pct, risk.max_correlated_exposure_pct, daily, cumulative) == (
        .75, .40, 2000, 2000)
    assert [price_band(price) for price in (199, 200, 500, 1000, 3000, 3001)] == [
        "outside", "low", "mid", "high", "high", "outside",
    ]


def test_positions_survive_audit_window_and_flatten_on_schedule():
    rows = [opportunity("LOW", 350), opportunity("MID", 950)]
    frames = {"LOW": frame(350), "MID": frame(950)}
    midday = allocation_comparison(rows, frames, history, when("11:15"), cohort="TEST")["models"]
    close = allocation_comparison(rows, frames, history, when("15:30"), cohort="TEST")["models"]
    assert midday["B"]["sleeve_caps_inr"] == {"low": 57000, "mid": 14250, "high": 23750}
    assert midday["B"]["open_at_cutoff"] == ["LOW", "MID"]
    assert midday["B"]["realized_net_inr"] == 0
    assert midday["B"]["unrealized_liquidation_net_inr"] != 0
    assert close["B"]["open_at_cutoff"] == []
    assert close["B"]["closed"] == 2
    assert close["B"]["mean_closed_holding_minutes"] == 320
    assert close["B"]["fees_booked_inr"] > 0


def test_runtime_correlation_and_missing_history_fail_closed():
    rows = [opportunity("AAA", 350), opportunity("BBB", 350)]
    frames = {"AAA": frame(350), "BBB": frame(350)}
    result = allocation_comparison(rows, frames, history, when("10:30"), cohort="TEST")["models"]["C"]
    assert result["entered"] == 1
    assert result["rejections"]["MAX_CORRELATED_EXPOSURE_EXCEEDED"] == 1
    missing = allocation_comparison(rows, frames, lambda *a: None,
                                    when("10:30"), cohort="TEST")["models"]["C"]
    assert missing["entered"] == 0
    assert missing["rejections"]["CORRELATED_EXPOSURE_UNKNOWN"] == 2


def test_existing_exit_priority_resolves_stop_before_target_on_same_bar():
    candles = frame(350)
    candles.loc[when("10:05"), ["high", "low"]] = [365, 340]
    candles.loc[when("10:06"), "open"] = 345
    model = allocation_comparison(
        [opportunity("LOW", 350)], {"LOW": candles}, history, when("11:15"), cohort="TEST",
    )["models"]["C"]
    assert model["closed"] == 1
    assert model["mean_closed_holding_minutes"] == 6
    assert model["realized_net_inr"] < 0
    assert model["total_equity_inr"] == round(100_000 + model["realized_net_inr"], 2)
