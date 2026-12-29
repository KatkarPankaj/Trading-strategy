from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from upstox_client.feeder.proto.MarketDataFeedV3_pb2 import FeedResponse

from stockmarket.core.data.provider import DataUnavailable
from stockmarket.core.data.upstox import UpstoxProvider
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass


NOW = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc)


def make_provider(**kwargs):
    markets = default_markets()
    instrument = markets.get("IN").instrument("LT", mic="XNSE", asset_class=AssetClass.EQUITY,
                                             tick_size=.1, provider_symbol="NSE_EQ|INE018A01030")
    return UpstoxProvider({instrument.instrument_id: instrument}, "fixture-token",
                          markets=markets, clock=lambda: NOW, **kwargs), instrument


def frame(instrument, at, price=4175.0):
    result = FeedResponse()
    market = result.feeds[instrument.provider_symbol].fullFeed.marketFF
    market.ltpc.ltt = int(at.timestamp() * 1000)
    market.ltpc.ltp = price
    market.marketLevel.bidAskQuote.add(bidP=4174.8, askP=4176.1)
    market.marketOHLC.ohlc.add(interval="I1", ts=market.ltpc.ltt, open=4175, high=4176,
                              low=4174, close=4175, vol=100)
    market.vtt = 1000
    return result


def test_websocket_book_fails_closed_when_stale_or_disconnected(monkeypatch):
    provider, instrument = make_provider()
    monkeypatch.setattr(provider, "start", lambda: None)
    provider._connected = True
    provider._ingest(frame(instrument, NOW - timedelta(seconds=61)))
    with pytest.raises(DataUnavailable, match="UPSTOX_WEBSOCKET_TRADE_STALE"):
        provider.get_quote(instrument)
    provider._ingest(frame(instrument, NOW))
    provider._ingest(frame(instrument, NOW - timedelta(seconds=2), 4175.1))
    assert provider.get_quote(instrument).price == 4175
    assert provider.execution_book(instrument.instrument_id) == (4174.8, 4176.1)
    assert provider.status()["stream_candles"] == 1
    provider._connected = False
    assert provider.execution_book(instrument.instrument_id) is None


def test_future_exchange_timestamp_is_reported_and_never_retimestamped(monkeypatch):
    provider, instrument = make_provider()
    monkeypatch.setattr(provider, "start", lambda: None)
    provider._connected = True
    stamp = NOW + timedelta(seconds=1)
    provider._ingest(frame(instrument, stamp))
    with pytest.raises(DataUnavailable, match="UPSTOX_WEBSOCKET_TRADE_TIMESTAMP_IN_FUTURE"):
        provider.get_quote(instrument)
    row = provider.status()["quotes"][0]
    assert row["timestamp"] == stamp.isoformat()
    assert row["received_at"] == NOW.isoformat()
    provider._now = lambda: stamp
    assert provider.get_quote(instrument).timestamp == stamp


def test_missing_candles_do_not_generate_a_fallback(monkeypatch):
    provider, instrument = make_provider()
    monkeypatch.setattr(provider, "_get", lambda *args: {"candles": []})
    with pytest.raises(DataUnavailable, match="no candles"):
        provider.get_ohlcv(instrument, "5m", NOW - timedelta(hours=1), NOW)


def test_reconnect_clears_stale_book_and_resubscribes(monkeypatch):
    seen = Event()
    subscriptions = []
    calls = []
    provider, instrument = make_provider(socket=lambda *args, **kwargs: next_session())

    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def send(self, message):
            subscriptions.append(message)

        def recv(self, **kwargs):
            if not self.sent:
                self.sent = True
                return frame(instrument, NOW).SerializeToString()
            if len(calls) == 2:
                seen.set()
                provider._stop.set()
            raise OSError("fixture disconnect")

    def next_session():
        calls.append(provider.status()["quotes"])
        session = Socket()
        session.sent = False
        return session

    monkeypatch.setattr(provider, "_get", lambda *args: {
        "authorized_redirect_uri": "wss://example.upstox.com/fixture"})
    try:
        provider.start()
        assert seen.wait(5)
    finally:
        provider.close()
    assert calls == [[], []]
    assert len(subscriptions) == 2
    assert not provider.status()["connected"]
