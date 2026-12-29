from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from threading import Event
from urllib.error import HTTPError

import pytest

from stockmarket.core.data.alpaca import AlpacaProvider, alpaca_credentials
from stockmarket.core.data.provider import DataQualityError, DataUnavailable, RateLimited
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass


NOW = datetime(2026, 12, 18, 15, 22, tzinfo=timezone.utc)


def provider(**kwargs):
    markets = default_markets()
    us = markets.get("US")
    stocks = [us.instrument(s, mic="XNAS", asset_class=AssetClass.EQUITY, tick_size=.01)
              for s in ["AAPL", *(f"X{i}" for i in range(31))]]
    return AlpacaProvider({i.instrument_id: i for i in stocks}, "fixture-id", "fixture-secret",
                          markets=markets, clock=lambda: NOW, **kwargs), stocks


def book(at=NOW):
    return {"T": "q", "S": "AAPL", "bp": 100., "ap": 100.02, "bs": 20, "as": 10, "t": at.isoformat()}


def trade(at=NOW):
    return {"T": "t", "S": "AAPL", "p": 100.01, "t": at.isoformat()}


def bar(at):
    return {"T": "b", "S": "AAPL", "t": at.isoformat(),
            "o": 100., "h": 101., "l": 99., "c": 100.5, "v": 1000}


@pytest.mark.parametrize(("bbo", "last", "issue"), [
    (None, trade(), "MISSING_ALPACA_BOOK_OR_TRADE"),
    (book(NOW - timedelta(seconds=16)), trade(), "STALE_ALPACA_BOOK_OR_TRADE"),
    (book(), trade(NOW - timedelta(seconds=16)), "STALE_ALPACA_BOOK_OR_TRADE"),
    (book(), trade(NOW + timedelta(seconds=1)), "FUTURE_ALPACA_BOOK_OR_TRADE"),
    ({**book(), "bp": 101}, trade(), "INVALID_ALPACA_BOOK_OR_TRADE"),
])
def test_snapshot_rejects_missing_stale_future_and_crossed_book(bbo, last, issue):
    client, stocks = provider(opener=lambda request, timeout: BytesIO(json.dumps({
        "latestQuote": bbo, "latestTrade": last}).encode()))
    with pytest.raises(DataQualityError) as error:
        client.get_quote(stocks[0])
    assert error.value.issues == (issue,)


def test_rest_quota_backoff_after_429():
    attempts = []

    def unavailable(request, timeout):
        attempts.append(request)
        raise HTTPError(request.full_url, 429, "fixture", {"Retry-After": "10"}, None)

    client, stocks = provider(opener=unavailable)
    for _ in range(2):
        with pytest.raises(RateLimited) as error:
            client.get_quote(stocks[0])
        assert 0 < error.value.retry_after <= 10
    assert len(attempts) == 1


def test_rest_bars_paginate_and_skip_incomplete():
    completed = NOW - timedelta(minutes=1)
    pages = iter([{"bars": [bar(completed)], "next_page_token": "next"},
                  {"bars": [bar(NOW)], "next_page_token": None}])
    client, stocks = provider(opener=lambda request, timeout: BytesIO(json.dumps(next(pages)).encode()))
    frame = client.get_ohlcv(stocks[0], "1m", NOW - timedelta(minutes=2), NOW + timedelta(minutes=1))
    assert list(frame.index) == [completed]
    assert frame.iloc[0]["close"] == 100.5


def test_stream_reserves_capacity_for_protection():
    client, stocks = provider()
    selected = client.subscription_symbols(stocks[1:], stocks[:1], reserved_slots=3)
    assert "AAPL" in selected
    assert len(selected) == 13


def test_more_protection_symbols_displace_watch_only():
    client, stocks = provider()
    protected = stocks[:7]
    selected = client.subscription_symbols(stocks[7:], protected, reserved_slots=5)
    assert len(selected) == 15
    assert {item.symbol for item in protected} <= set(selected)
    assert stocks[-1].symbol not in selected


def test_iex_rotation_covers_25_research_candidates_and_keeps_protected_symbols():
    client, stocks = provider()
    protected = stocks[:6]
    candidates = stocks[6:31]
    now = [NOW]
    client._clock = lambda: now[0]
    client.configure_paper_stream(lambda: [item.instrument_id for item in candidates],
                                  lambda: {item.instrument_id for item in protected},
                                  stocks[0], lambda: {})
    seen = set()
    for _ in range(3):
        active = set(client._desired())
        assert len(active) <= 15
        assert {item.symbol for item in protected} <= active
        seen.update(active)
        now[0] += timedelta(minutes=1)
    assert {item.symbol for item in candidates} <= seen


def test_private_alpaca_file_is_parsed_without_shell_evaluation(tmp_path):
    file = tmp_path / "private"
    file.write_text("ALPACA_API_KEY_ID=fixture-key\nALPACA_API_SECRET_KEY=fixture-secret\n")
    env = {"ALPACA_CREDENTIALS_FILE": str(file)}
    assert alpaca_credentials(env) == ("fixture-key", "fixture-secret")
    file.write_text("ALPACA_API_KEY_ID=fixture-key\nALPACA_API_SECRET_KEY=fixture-secret\n$x = 'ignored'\n")
    with pytest.raises(ValueError, match="exactly two Alpaca assignments") as error:
        alpaca_credentials(env)
    assert "fixture-secret" not in str(error.value)


def test_ineligible_trade_keeps_original_timestamp_and_never_masks_staleness():
    client, stocks = provider()
    client._stream_event({"T": "subscription", "quotes": ["AAPL"], "trades": ["AAPL"],
                          "bars": ["AAPL"]}, {"AAPL"})
    original = NOW - timedelta(seconds=10)
    client._stream_event(trade(original), {"AAPL"})
    client._stream_event({**trade(), "p": 100.0125}, {"AAPL"})
    client._stream_event(book(), {"AAPL"})
    quote = client.get_stream_quote(stocks[0])
    assert quote.price == 100.01 and quote.trade_timestamp == original
    assert quote.book_timestamp == NOW
    with pytest.raises(DataQualityError, match="STALE"):
        client.get_stream_quote(stocks[0], max_age=timedelta(seconds=5))


def test_stream_clears_disconnected_book_and_reconnect_requires_fresh_book():
    session = Event()
    acknowledgements = [{"T": "success", "msg": "authenticated"},
                        {"T": "subscription", "quotes": ["AAPL"], "trades": ["AAPL"], "bars": ["AAPL"]}]
    completed = NOW - timedelta(minutes=1)
    script = iter([acknowledgements + [book(completed), book(), book(completed), trade(),
                                       bar(completed), bar(NOW)],
                   acknowledgements + [trade()]])
    observed = []

    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def send(self, message):
            assert json.loads(message)["action"] in {"auth", "subscribe"}

        def recv(self, timeout):
            if self.events is not None:
                events, self.events = self.events, None
                return json.dumps(events)
            if not observed:
                quote = client.check_entry_spread(stocks[0], max_spread_bps=5, max_age=timedelta(seconds=2))
                observed.append(quote)
                assert quote.bid == 100. and quote.ask == 100.02
                assert quote.book_timestamp == quote.trade_timestamp == NOW
                assert list(client.get_completed_stream_bars(stocks[0], completed, NOW).index) == [completed]
                with pytest.raises(DataQualityError, match="SPREAD"):
                    client.check_entry_spread(stocks[0], max_spread_bps=1, max_age=timedelta(seconds=2))
            else:
                with pytest.raises(DataQualityError, match="MISSING"):
                    client.get_stream_quote(stocks[0])
            raise OSError("disconnect")

    def connector(*args, **kwargs):
        socket = Socket()
        socket.events = next(script)
        return socket

    client, stocks = provider(connector=connector)
    for _ in range(2):
        with pytest.raises(OSError, match="disconnect"):
            client.stream_once(["AAPL"], session)
        with pytest.raises(DataUnavailable):
            client.get_stream_quote(stocks[0])
