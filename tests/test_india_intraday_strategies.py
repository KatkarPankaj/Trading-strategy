from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from stockmarket.core.data.factory import create_market_data_provider
from stockmarket.core.market_session import MarketSession
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass, TradeIntent
from stockmarket.core.strategies.india_intraday import IndiaIntradayStrategy
from stockmarket.core.strategies.orb_vwap import OrbVwapConfig


def test_india_automatic_mock_feed_ignores_offline_gap_stress_flag():
    markets = default_markets()
    market = markets.get("IN")
    instruments = {symbol: market.instrument(symbol, mic="XNSE", asset_class=AssetClass.EQUITY,
                                             tick_size=0.05) for symbol in ("INFY", "TRENT")}
    env = {"INDIA_SYNTHETIC_PAPER": "true", "INDIA_SYNTHETIC_PAPER_STOP_GAP_STRESS": "true"}
    offline = create_market_data_provider("mock", instruments, markets=markets, env=env)
    automatic = create_market_data_provider(
        "mock", instruments, markets=markets, env={**env, "PAPER_AUTO_LOOP": "true"})
    before, after = pd.Timestamp("2026-12-08T05:07:00Z"), pd.Timestamp("2026-12-08T05:08:00Z")
    for inst in instruments.values():
        old, new = (offline._synthetic_sample(inst, tick)[0] for tick in (before, after))
        assert new / old < .985
        old, new = (automatic._synthetic_sample(inst, tick)[0] for tick in (before, after))
        assert abs(new / old - 1) < .005


def test_india_setup_families_produce_directional_signals_from_completed_bars():
    market = default_markets().get("IN")
    inst = market.instrument("TEST", mic="XNSE", asset_class=AssetClass.EQUITY,
                             tick_size=0.05, shortable=True)
    session = MarketSession("Asia/Kolkata", time(9, 15), time(9, 30), time(15), time(15, 20), time(15, 30))
    start = datetime(2026, 12, 7, 9, 15, tzinfo=ZoneInfo("Asia/Kolkata"))
    index = pd.date_range(start, periods=21, freq="5min")
    rising = [round(100 + k * .15, 2) for k in range(21)]
    falling = [round(100 - k * .15, 2) for k in range(21)]
    cases = (
        ("india_momentum", rising, TradeIntent.BUY),
        ("india_momentum", falling, TradeIntent.SHORT_SELL),
        ("india_trend_pullback", rising, TradeIntent.BUY),
        ("india_range_reversion", [99.5, 100.5] * 9 + [100.5, 97.0, 99.0], TradeIntent.BUY),
    )
    for name, closes, intent in cases:
        bars = pd.DataFrame({"open": closes, "high": [p + .05 for p in closes],
                             "low": [p - .05 for p in closes], "close": closes,
                             "volume": [100] * 20 + [200]}, index=index)
        if name == "india_trend_pullback":
            bars.loc[index[-2], "low"] -= .5
        strategy = IndiaIntradayStrategy(name, OrbVwapConfig(allow_short=True))
        at = index[-1].to_pydatetime()
        assert strategy.evaluate(inst, bars, session, as_of=at).intent is TradeIntent.NO_TRADE
        signal = strategy.evaluate(inst, bars, session, as_of=at + timedelta(minutes=5))
        assert signal.intent is intent, (name, signal.reasons)
        assert signal.strategy == name and signal.stop_loss and signal.take_profit
