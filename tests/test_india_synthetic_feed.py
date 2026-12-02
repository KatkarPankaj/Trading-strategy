from datetime import datetime, timedelta, timezone

from stockmarket.core.data.mock import MockProvider
from stockmarket.core.models import AssetClass, Instrument


def test_india_synthetic_prices_and_bars_are_repeatable_and_bounded():
    now = datetime(2026, 12, 1, 6, 37, tzinfo=timezone.utc)
    instrument = Instrument("XNSE:TEST", "TEST", "XNSE", "IN", AssetClass.EQUITY,
                            "INR", "Asia/Kolkata", 0.05)
    provider = MockProvider({instrument.instrument_id: instrument}, clock=lambda: now,
                            synthetic_india=True)
    quote = provider.get_quote(instrument)
    assert quote == provider.get_quote(instrument)
    assert quote.provider == "mock"
    assert quote.volume > 0
    assert instrument.is_valid_price(quote.price)
    bars = provider.get_ohlcv(instrument, "5m", now - timedelta(hours=1), now)
    assert not bars.empty and bars.index.max() <= now
    assert (bars.high >= bars[["open", "close"]].max(axis=1)).all()
    assert (bars.low <= bars[["open", "close"]].min(axis=1)).all()
    assert (bars.volume > 0).all()
    for column in ("open", "high", "low", "close"):
        assert bars[column].map(instrument.is_valid_price).all()
