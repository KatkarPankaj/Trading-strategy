from datetime import datetime

import pandas as pd

from scripts.upstox_entry_economics_shadow import IST, scores, simulate


def candles(rows):
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"],
                        index=pd.date_range("2026-12-15 12:00", periods=len(rows), freq="min", tz=IST))


def test_conflicting_bar_exits_at_next_open_with_bid_adjustment():
    frame = candles([(100, 102, 98, 100), (98, 98, 98, 98)])
    at, outcome = simulate(frame, frame.index[0], 100, 99, 101, 10, .0005)
    assert datetime.fromisoformat(at) == frame.index[1]
    assert outcome["exit_fill_price"] == 98 * (1 - .0005) * (1 - .002)


def test_limit_entry_does_not_claim_target_on_fill_bar():
    frame = candles([(100, 102, 99.5, 100), (100, 100, 100, 100), (100, 100, 100, 100)])
    assert simulate(frame, frame.index[0], 100, 99, 101, 10, 0, minutes=2, limit=True)[0] == (
        frame.index[2].isoformat())


def test_filter_accounts_for_missed_winners_and_avoided_losers():
    exit_at = "2026-12-15T12:00:00+05:30"
    rows = [{"results": {"baseline": (exit_at, {"net_pnl": pnl}), "variant": None}} for pnl in (10, -20)]
    stats = scores(rows, "variant")
    assert stats["trades"] == 0
    assert stats["rejected_winners"] == stats["avoided_losers"] == 1
