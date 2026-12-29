from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd

from scripts.india_historical_learning import (
    IST, compare_selectors, complete_days, five_minute_bars, membership, session_calendar,
)
from stockmarket.core.markets import default_markets


def test_resampling_and_coverage_reject_partial_candles_and_missing_sessions():
    day = date(2026, 12, 22)
    clock = pd.date_range("2026-12-22 09:15", periods=375, freq="min", tz=IST)
    frame = pd.DataFrame({key: 100.0 for key in ("open", "high", "low", "close", "volume")}, index=clock)
    calendar = default_markets().get("IN").calendar_for("XNSE")
    assert len(complete_days(five_minute_bars(frame), [day], calendar)[day]) == 75
    assert not complete_days(five_minute_bars(frame.drop(clock[2])), [day], calendar)
    days, gaps = session_calendar(date(2025, 12, 23), date(2025, 12, 26), calendar)
    assert days == [date(2025, 12, n) for n in (23, 24, 26)] and not gaps


def test_verified_index_change_is_applied_as_of_its_effective_day():
    before, after = date(2026, 9, 29), date(2026, 9, 30)
    assert membership("WIPRO", before) and not membership("WIPRO", after)
    assert not membership("BSE", before) and membership("BSE", after)


def test_selector_only_uses_available_at_and_compares_the_same_signal_pool():
    at = datetime(2026, 12, 24, 10, tzinfo=IST)
    common = {"decision_at": at.isoformat(), "session": str(at.date()),
              "strategy": "orb_vwap", "configuration": "reference", "direction": "LONG",
              "status": "CLOSED", "closed_at": (at + timedelta(minutes=10)).isoformat(),
              "notional": 1000}
    rows = [{**common, "symbol": "A", "score": .8, "net_pnl": -2},
            {**common, "symbol": "B", "score": .6, "net_pnl": 3}]
    research = [{"instrument_id": "XNSE:B", "direction": "LONG", "rank": 1,
                 "decision": "WATCH", "expires_at": (at + timedelta(minutes=20)).isoformat()}]
    assert compare_selectors(rows, [(at + timedelta(seconds=1), research)])["matched_strategy_slots"] == 0
    result = compare_selectors(rows, [(at - timedelta(seconds=1), research)], count=1)
    assert result["metrics"]["deterministic"][0]["net_inr"] == -2
    assert result["metrics"]["ai_assisted"][0]["net_inr"] == 3


def test_cached_complete_month_needs_no_historical_request(tmp_path):
    from scripts.upstox_historical_backfill import five_minute_cache

    old_cache = tmp_path / "old"
    old_cache.mkdir()
    clock = pd.date_range("2026-12-22 09:15", periods=375, freq="min", tz=IST)
    frame = pd.DataFrame({key: 100.0 for key in ("open", "high", "low", "close", "volume")}, index=clock)
    frame.to_csv(old_cache / "TEST-2026-12-01-2026-12-31.csv", index_label="timestamp")
    calendar = default_markets().get("IN").calendar_for("XNSE")
    result = five_minute_cache(SimpleNamespace(symbol="TEST"), [date(2026, 12, 22)],
                               calendar, tmp_path, None, old_cache=old_cache)
    assert result["complete"] == 1 and result["missing"] == []
