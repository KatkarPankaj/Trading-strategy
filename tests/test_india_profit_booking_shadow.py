from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from scripts.india_profit_booking_shadow import conservative_quantity, profit_booking_replay


def test_profit_booking_uses_net_and_retains_original_bracket():
    start = datetime(2026, 12, 10, 10, tzinfo=ZoneInfo("Asia/Kolkata"))
    quotes = [(start + timedelta(minutes=i), price) for i, price in enumerate((106, 108, 103, 95))]
    result = profit_booking_replay(quotes, entry=100, quantity=10, entry_fee=5,
                                   buy=True, lot=1, stop=96, target=115,
                                   fee=lambda *_: 5, slippage=.002)
    assert result["net_inr_50"]["at"] == quotes[1][0].isoformat()
    assert result["net_inr_50"]["net_inr"] == pytest.approx(67.84)
    assert result["net_inr_100"]["status"] == "STOP"
    assert result["trailing"]["status"] == "TRAIL_25_AFTER_NET_50"
    assert result["partial"]["partial_quantity"] == 5
    assert result["partial"]["status"] == "STOP"


def test_quantity_respects_original_approval_and_stressed_costs():
    cases = {"entry": 100, "stop": 95, "approved": 10, "lot": 1, "buy": True}
    assert conservative_quantity(**cases, risk_budget=1000) == 10
    assert 0 < conservative_quantity(**cases, risk_budget=25) < 10
    assert conservative_quantity(**cases, risk_budget=1) == 0


def test_shadow_reward_uses_stressed_loss_and_tracks_forgone_wins():
    from scripts.india_loss_asymmetry_shadow import missed, stressed_ratio

    assert stressed_ratio({"net_pnl": 75, "net_stop_loss": 50, "stressed_net_stop_loss": 150}) == .5
    winner = dict(instrument_id="A", strategy="orb_vwap", side="LONG", bar_at="10:00",
                  entry_at="10:01", net=20)
    loser = dict(winner, instrument_id="B", net=-40)
    comparison = missed({"executions": [winner, loser]}, {"entries": [loser]})
    assert comparison["profitable_baseline_trades_absent"] == [winner]
    assert comparison["losing_baseline_trades_absent"] == []
