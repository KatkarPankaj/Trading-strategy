"""Read-only Alpaca stock data for isolated US paper validation."""

from __future__ import annotations

import json
import math
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote as url_quote, urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import pandas as pd
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from ..brokers import MarketStatus
from ..persistence.database import DatabaseError
from ..security import get_secret
from .provider import (
    OHLCV, DataQualityError, DataUnavailable, EntitlementMissing,
    MarketDataProvider, ProviderAuthenticationFailed, ProviderTimeout, Quote,
    RateLimited, UnsupportedInterval, UnsupportedMarket, UnsupportedSymbol, interval_delta,
)

_BAR_FIELDS = ("o", "h", "l", "c", "v")
_TIMEFRAMES = {"1m": "1Min", "5m": "5Min", "15m": "15Min", "30m": "30Min", "1h": "1Hour", "1d": "1Day"}
_CREDENTIAL_NAMES = {"ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"}
_IEX_PRICE_CHANNELS = 30
_IEX_PAIRED_SLOTS = _IEX_PRICE_CHANNELS // 2


class AlpacaStreamRejected(DataUnavailable):
    def __init__(self, provider_code):
        self.code = f"ALPACA_STREAM_{provider_code}" if isinstance(provider_code, int) else "ALPACA_STREAM_ERROR"
        super().__init__(self.code)


def alpaca_credentials(env):
    """Read the two assignments as data. Never execute or log the credential file."""
    source = env.get("ALPACA_CREDENTIALS_FILE")
    if not source:
        return tuple(get_secret(name, env).reveal()
                     for name in ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"))
    if any(env.get(name) or env.get(f"{name}_FILE") for name in _CREDENTIAL_NAMES):
        raise ValueError("Alpaca credential sources must not be mixed")
    values = {}
    try:
        with Path(source).open(encoding="utf-8-sig") as handle:
            content = handle.read(4097)
        if len(content) > 4096:
            raise ValueError
        for line in content.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            match = re.fullmatch(r"\s*(ALPACA_API_KEY_ID|ALPACA_API_SECRET_KEY)\s*=\s*([^\s]+)\s*", line)
            if not match or match[1] in values:
                raise ValueError
            values[match[1]] = match[2]
        if values.keys() != _CREDENTIAL_NAMES:
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("Alpaca credential file must contain exactly two Alpaca assignments") from None
    return values["ALPACA_API_KEY_ID"], values["ALPACA_API_SECRET_KEY"]


def _utc(value):
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        raise ValueError("missing exchange timestamp")
    return stamp.tz_convert("UTC")


class AlpacaProvider(MarketDataProvider):
    name = "alpaca"
    research_only = True

    def __init__(self, instruments, key_id, secret, *, markets, feed="iex",
                 symbol_map=None, clock=None, opener=urlopen, connector=connect):
        if feed not in {"iex", "sip"} or not key_id.strip() or not secret.strip():
            raise ValueError("Alpaca requires credentials and an iex or sip feed")
        self._instruments = {iid: item for iid, item in instruments.items() if item.market == "US"}
        self._markets = markets
        self.feed = feed
        self._symbols = {iid: (symbol_map or {}).get(iid, item.symbol)
                         for iid, item in self._instruments.items()}
        if len(set(self._symbols.values())) != len(self._symbols):
            raise ValueError("Alpaca symbol mappings must be unique")
        self._by_symbol = {symbol: self._instruments[iid] for iid, symbol in self._symbols.items()}
        self._key_id, self._secret = key_id, secret
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._opener, self._connector = opener, connector
        self._lock = Lock()
        self._stream_lock = Lock()
        self._requests = deque()
        self._retry_until = 0.
        self._quotes, self._trades, self._bars = {}, {}, {}
        self._subscribed = set()
        self._connected = False
        self._advances = {}
        self._off_tick_trades = 0
        self._desired = None
        self._required = None
        self._probe = None
        self._monitor = lambda: {}
        self._stream_error = None
        self._reconnect_attempts = 0
        self._stop = Event()
        self._thread = None
        self._recent_bars = {}

    def configure_paper_stream(self, candidates, required, probe, monitor):
        self._required, self._probe, self._monitor = required, probe, monitor

        def desired():
            protected = [self._instruments[iid] for iid in required()]
            watch = [self._instruments[iid] for iid in list(candidates())[:25]]
            protected = protected or [probe]
            slots = max(0, _IEX_PAIRED_SLOTS - max(5, len(protected)))
            protected_symbols = {item.instrument_id for item in protected}
            watch = [item for item in watch if item.instrument_id not in protected_symbols]
            if slots and len(watch) > slots:
                # Reconcile after the minute tick. The next tick sees a warmed batch.
                rotation = int((self._clock().timestamp() - 15) // 60)
                start = (rotation % math.ceil(len(watch) / slots)) * slots
                watch = watch[start:start + slots]
            return self.subscription_symbols(watch, protected, reserved_slots=5)

        self._desired = desired

    def start(self):
        if self._desired and (not self._thread or not self._thread.is_alive()):
            self._stop.clear()
            self._thread = Thread(target=self.run_stream, args=(self._desired, self._stop),
                                  name="alpaca-paper-data", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def execution_book(self, instrument_id):
        try:
            quote = self.get_stream_quote(self._instruments[instrument_id])
        except (DataQualityError, DataUnavailable, KeyError):
            return None
        return quote.bid, quote.ask

    def watch_blocker(self, instrument_id):
        item = self._instruments.get(instrument_id)
        if item is None:
            return "US_IEX_UNKNOWN_INSTRUMENT"
        with self._lock:
            if not self._connected or self._symbol(item) not in self._subscribed:
                return "US_IEX_WAITING_FOR_SUBSCRIPTION_CAPACITY"
        try:
            self.get_stream_quote(item)
        except (DataUnavailable, DataQualityError):
            return "US_IEX_WAITING_FOR_FRESH_BOOK"
        return None

    def entry_book(self, instrument, *, buy, quantity):
        quote = self.check_entry_spread(instrument, max_spread_bps=10, max_age=timedelta(seconds=15))
        # A round lot contains at least one share. Without symbol-specific lot data, use
        # that lower bound instead of assuming each displayed lot represents 100 shares.
        if (quote.ask_size if buy else quote.bid_size) < quantity:
            raise DataQualityError(("ALPACA_INSUFFICIENT_DISPLAYED_LIQUIDITY",))
        return quote

    def status(self):
        now = self._clock()
        monitor = self._monitor()
        blockers = []
        try:
            required = set(self._required()) if self._required else set()
        except (RuntimeError, TimeoutError, ValueError, DatabaseError):
            required = set()
            blockers.append("US_PROTECTION_SUBSCRIPTION_STATE_UNAVAILABLE")
        checks = required or ({self._probe.instrument_id} if self._probe else set())
        rows = []
        for iid in sorted(checks):
            item = self._instruments.get(iid)
            try:
                quote = self.get_stream_quote(item) if item is not None else None
            except (DataUnavailable, DataQualityError):
                quote = None
            with self._lock:
                count = self._advances.get(self._symbols.get(iid), 0)
            if quote is None or count < 2:
                blockers.append("US_FEED_CONTINUITY_NOT_OBSERVED")
            if quote is not None:
                rows.append({"instrument_id": iid, "source_timestamp": quote.timestamp.isoformat(),
                             "quote_age_seconds": (now - quote.timestamp).total_seconds()})
        with self._lock:
            connected, subscriptions, error = self._connected, sorted(self._subscribed), self._stream_error
        if not connected or error:
            blockers.append("US_ALPACA_STREAM_UNAVAILABLE")
        if not monitor.get("entry_ready") or monitor.get("consecutive_successes", 0) < 2:
            blockers.append("US_PROTECTIVE_MONITOR_NOT_ESTABLISHED")
        if not self._markets.is_regular_session("US", now):
            blockers.append("NO_REGULAR_US_SESSION")
        newest = max(rows, key=lambda row: row["source_timestamp"], default={})
        return {"provider": self.name, "feed": self.feed, "trading_mode": "PAPER",
                "data_kind": "ACTUAL_MARKET_BID_ASK", "monitoring_mode": "STREAM",
                "monitoring_capacity_verified": not blockers, "protection_assured": not blockers,
                "latest_source_timestamp": newest.get("source_timestamp"),
                "latest_source_age_seconds": newest.get("quote_age_seconds"),
                "last_error": error, "off_tick_trades_filtered": self._off_tick_trades,
                "protective_monitor": monitor,
                "blockers": sorted(set(blockers)), "positions_and_pending_orders": rows,
                "streaming": {"supported": True, "connection": "CONNECTED" if connected else "DISCONNECTED",
                              "entitlement": "VERIFIED" if connected else "UNCONFIRMED",
                              "subscriptions": subscriptions, "price_channel_limit": _IEX_PRICE_CHANNELS,
                              "symbol_limit": _IEX_PAIRED_SLOTS, "research_candidate_limit": 25,
                              "protective_slots": 5, "reconnect_attempts": self._reconnect_attempts}}

    def entry_blocker(self):
        blockers = self.status()["blockers"]
        return "US_MONITORING_CAPACITY: " + ", ".join(blockers) if blockers else None

    def get_instrument(self, symbol, market=None):
        if market is not None and market.upper() != "US":
            raise UnsupportedMarket("Alpaca adapter serves US stocks only")
        for item in self._instruments.values():
            if symbol in (item.symbol, item.instrument_id):
                return item
        raise UnsupportedSymbol("unknown Alpaca instrument")

    def _symbol(self, instrument):
        if instrument.market != "US":
            raise UnsupportedMarket("Alpaca adapter serves US stocks only")
        try:
            return self._symbols[instrument.instrument_id]
        except KeyError:
            raise UnsupportedSymbol("unknown Alpaca instrument") from None

    def get_market_status(self, market):
        if market.upper() != "US":
            raise UnsupportedMarket("Alpaca adapter serves US stocks only")
        now = self._clock()
        phase = self._markets.phase("US", now)
        return MarketStatus("US", phase.value == "REGULAR", now, phase.value)

    def _request(self, symbol, endpoint, **params):
        now = monotonic()
        with self._lock:
            while self._requests and self._requests[0] <= now - 60:
                self._requests.popleft()
            if now < self._retry_until:
                raise RateLimited(self._retry_until - now)
            # Leave account headroom. Streaming protection does not share the REST queue.
            if len(self._requests) >= (180 if self.feed == "iex" else 9000):
                raise RateLimited(max(0.01, 60 - (now - self._requests[0])))
            self._requests.append(now)
        url = (f"https://data.alpaca.markets/v2/stocks/{url_quote(symbol, safe='')}/{endpoint}?"
               + urlencode({"feed": self.feed, **params}))
        request = Request(url, headers={"APCA-API-KEY-ID": self._key_id,
                                        "APCA-API-SECRET-KEY": self._secret})
        try:
            with self._opener(request, timeout=5.) as response:
                return json.loads(response.read(8 * 1024 * 1024))
        except HTTPError as exc:
            if exc.code == 401:
                raise ProviderAuthenticationFailed("Alpaca rejected market data credentials") from None
            if exc.code == 403:
                raise EntitlementMissing("Alpaca denied the selected market data feed") from None
            if exc.code == 429:
                retry = exc.headers.get("Retry-After", "") if exc.headers else ""
                delay = max(1., float(retry)) if retry.isdigit() else 60.
                with self._lock:
                    self._retry_until = max(self._retry_until, monotonic() + delay)
                raise RateLimited(delay) from None
            raise DataUnavailable(f"Alpaca data HTTP status {exc.code}") from None
        except TimeoutError:
            raise ProviderTimeout("Alpaca data timed out") from None
        except (URLError, OSError, ValueError):
            raise DataUnavailable("Alpaca market data response unavailable") from None

    def _normalize_quote(self, instrument, book, trade, max_age):
        try:
            bid, ask = float(book["bp"]), float(book["ap"])
            bid_size, ask_size = float(book["bs"]), float(book["as"])
            last = float(trade["p"])
            book_at, trade_at = _utc(book["t"]), _utc(trade["t"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise DataQualityError(("MISSING_ALPACA_BOOK_OR_TRADE",)) from None
        if not all(math.isfinite(p) and p > 0 for p in (bid, ask, last, bid_size, ask_size)) or ask < bid:
            raise DataQualityError(("INVALID_ALPACA_BOOK_OR_TRADE",))
        if not all(instrument.is_valid_price(price) for price in (bid, ask, last)):
            raise DataQualityError(("PRICE_OFF_TICK",))
        now = _utc(self._clock())
        if max(book_at, trade_at) > now:
            raise DataQualityError(("FUTURE_ALPACA_BOOK_OR_TRADE",))
        if now - min(book_at, trade_at) > max_age:
            raise DataQualityError(("STALE_ALPACA_BOOK_OR_TRADE",))
        return Quote(instrument.instrument_id, last, min(book_at, trade_at), self.name,
                     bid=bid, ask=ask, book_timestamp=book_at, trade_timestamp=trade_at,
                     bid_size=bid_size, ask_size=ask_size, size_unit="ROUND_LOTS", feed=self.feed)

    def get_quote(self, instrument):
        if self._desired is not None:
            return self.get_stream_quote(instrument)
        symbol = self._symbol(instrument)
        snapshot = self._request(symbol, "snapshot")
        if not isinstance(snapshot, dict):
            raise DataUnavailable("invalid Alpaca snapshot")
        return self._normalize_quote(instrument, snapshot.get("latestQuote"),
                                     snapshot.get("latestTrade"), timedelta(seconds=15))

    def get_stream_quote(self, instrument, *, max_age=timedelta(seconds=15)):
        symbol = self._symbol(instrument)
        with self._lock:
            if not self._connected or symbol not in self._subscribed:
                raise DataUnavailable("Alpaca stream subscription unavailable")
            return self._normalize_quote(instrument, self._quotes.get(symbol),
                                         self._trades.get(symbol), max_age)

    def check_entry_spread(self, instrument, *, max_spread_bps, max_age):
        """Screen an observed book. Position sizing and slippage belong to the engine."""
        quote = self.get_stream_quote(instrument, max_age=max_age)
        mid = (quote.bid + quote.ask) / 2
        if (quote.ask - quote.bid) / mid * 10_000 > max_spread_bps:
            raise DataQualityError(("ALPACA_SPREAD_EXCEEDS_LIMIT",))
        return quote

    def get_ohlcv(self, instrument, interval, start, end):
        if interval not in _TIMEFRAMES:
            raise UnsupportedInterval("unsupported Alpaca stock bar interval")
        start, end = _utc(start), _utc(end)
        if end <= start:
            raise ValueError("end must follow start")
        symbol = self._symbol(instrument)
        cutoff = min(end, _utc(self._clock()))
        if self._desired is not None and interval == "5m":
            return self._watch_bars(instrument, symbol, start, cutoff)
        return self._rest_bars(instrument, symbol, interval, start, cutoff)

    def _watch_bars(self, instrument, symbol, start, cutoff):
        floor, ceiling = start.floor("5min"), cutoff.floor("5min")
        cache_key = (symbol, floor, ceiling)
        with self._lock:
            historical = self._recent_bars.get(cache_key)
        if historical is None:
            historical = self._rest_bars(instrument, symbol, "5m", floor, ceiling)
            with self._lock:
                self._recent_bars = {key: frame for key, frame in self._recent_bars.items()
                                     if key[2] >= ceiling - timedelta(minutes=5)}
                self._recent_bars[cache_key] = historical
        try:
            minute = self.get_completed_stream_bars(instrument, floor, ceiling)
        except DataUnavailable:
            return historical.loc[historical.index >= start].copy()
        grouped = minute.resample("5min")
        streamed = grouped.agg({"open": "first", "high": "max", "low": "min",
                                "close": "last", "volume": "sum"})
        streamed = streamed.loc[grouped.size() == 5]
        combined = pd.concat([historical, streamed])
        return combined.loc[(combined.index >= start) & ~combined.index.duplicated(keep="last")].sort_index()

    def _rest_bars(self, instrument, symbol, interval, start, cutoff):
        token = None
        seen = set()
        rows = {}
        while True:
            cursor = {"page_token": token} if token else {}
            payload = self._request(symbol, "bars", timeframe=_TIMEFRAMES[interval],
                                    start=start.isoformat(), end=cutoff.isoformat(),
                                    adjustment="raw", limit=10000, **cursor)
            if not isinstance(payload, dict):
                raise DataUnavailable("invalid Alpaca bars response")
            calendar = self._markets.get("US").calendar_for(instrument.exchange)
            self._collect_bars(rows, payload.get("bars") or [], start, cutoff, interval_delta(interval),
                               calendar=calendar if interval == "1d" else None)
            token = payload.get("next_page_token")
            if not token:
                return self._frame(rows)
            if token in seen:
                raise DataUnavailable("Alpaca repeated the pagination cursor")
            seen.add(token)

    @staticmethod
    def _collect_bars(rows, events, start, end, duration, *, calendar=None):
        for event in events:
            try:
                stamp = _utc(event["t"])
                values = [float(event[field]) for field in _BAR_FIELDS]
            except (KeyError, TypeError, ValueError, OverflowError):
                raise DataQualityError(("INVALID_ALPACA_BAR",)) from None
            if not all(math.isfinite(value) and value >= 0 for value in values):
                raise DataQualityError(("INVALID_ALPACA_BAR",))
            completed_at = stamp + duration
            if calendar is not None:
                local = stamp.tz_convert(ZoneInfo("America/New_York"))
                completed_at = datetime.combine(local.date(), calendar.close_time_on(local.date()), local.tzinfo)
            if start <= stamp and completed_at <= end:
                rows[stamp] = values

    @staticmethod
    def _frame(rows):
        return pd.DataFrame(list(rows.values()), columns=OHLCV,
                            index=pd.DatetimeIndex(list(rows), tz="UTC")).sort_index()

    def get_completed_stream_bars(self, instrument, start, end):
        symbol = self._symbol(instrument)
        with self._lock:
            if not self._connected or symbol not in self._subscribed:
                raise DataUnavailable("Alpaca stream subscription unavailable")
            events = list(self._bars.get(symbol, {}).values())
        rows = {}
        self._collect_bars(rows, events, _utc(start), min(_utc(end), _utc(self._clock())),
                           timedelta(minutes=1))
        return self._frame(rows)

    def subscription_symbols(self, candidates, protected, *, reserved_slots):
        protected_symbols = {self._symbol(item) for item in protected}
        limit = _IEX_PAIRED_SLOTS if self.feed == "iex" else math.inf
        if reserved_slots < 1 or max(reserved_slots, len(protected_symbols)) > limit:
            raise EntitlementMissing("Alpaca stream cannot fit protective subscriptions")
        available = limit - max(reserved_slots, len(protected_symbols))
        symbols = set(protected_symbols)
        for instrument in candidates:
            symbol = self._symbol(instrument)
            if symbol not in symbols and available > 0:
                symbols.add(symbol)
                available -= 1
        return sorted(symbols)

    def run_stream(self, subscriptions, stop):
        """Run one connection with reconnect backoff. The owner supplies desired symbols."""
        delay = 1.
        while not stop.is_set():
            try:
                self.stream_once(subscriptions(), stop, desired=subscriptions)
                delay = 1.
            except (OSError, WebSocketException, DataUnavailable, DataQualityError,
                    ValueError, RuntimeError, DatabaseError) as exc:
                with self._lock:
                    self._stream_error = getattr(exc, "code", type(exc).__name__)
                    self._reconnect_attempts += 1
                if stop.wait(delay):
                    break
                delay = min(30., delay * 2)

    def stream_once(self, symbols, stop, *, desired=None):
        if not self._stream_lock.acquire(blocking=False):
            raise DataUnavailable("Alpaca stream already in use")
        try:
            if not symbols or not set(symbols) <= set(self._symbols.values()):
                raise ValueError("Alpaca stream requires known stock symbols")
            if self.feed == "iex" and len(set(symbols)) > _IEX_PAIRED_SLOTS:
                raise EntitlementMissing("Alpaca IEX quote and trade channels exceed account capacity")
            url = f"wss://stream.data.alpaca.markets/v2/{self.feed}"
            with self._connector(url, open_timeout=5, close_timeout=2) as socket:
                socket.send(json.dumps({"action": "auth", "key": self._key_id,
                                        "secret": self._secret}))
                expected = set(symbols)
                pending = True
                ack_deadline = monotonic() + 8
                next_sync = 0.
                while not stop.is_set():
                    if pending and monotonic() >= ack_deadline:
                        raise ProviderTimeout("Alpaca subscription acknowledgement timed out")
                    if desired is not None and not pending and monotonic() >= next_sync:
                        next_sync = monotonic() + 1
                        try:
                            latest = set(desired())
                        except (DataUnavailable, DatabaseError, TimeoutError):
                            # A transient refresh failure must not drop existing protected subscriptions.
                            with self._lock:
                                self._stream_error = "ALPACA_SUBSCRIPTION_REFRESH_FAILED"
                            next_sync = monotonic() + 5
                            continue
                        with self._lock:
                            if self._stream_error == "ALPACA_SUBSCRIPTION_REFRESH_FAILED":
                                self._stream_error = None
                        removed, added = expected - latest, latest - expected
                        if not removed and not added:
                            with self._lock:
                                if self._stream_error == "ALPACA_STREAM_405":
                                    self._stream_error = None
                        if removed or added:
                            # Remove displaced research first, retaining all existing protected symbols.
                            action, change = ("unsubscribe", removed) if removed else ("subscribe", added)
                            expected = expected - change if removed else expected | change
                            self._send_subscription(socket, action, sorted(change))
                            pending, ack_deadline = True, monotonic() + 8
                    try:
                        events = json.loads(socket.recv(timeout=2))
                    except TimeoutError:
                        if not self._connected:
                            raise ProviderTimeout("Alpaca did not acknowledge the subscription") from None
                        continue
                    if not isinstance(events, list) or any(not isinstance(item, dict) for item in events):
                        raise DataUnavailable("malformed Alpaca stream message")
                    for event in events:
                        if event.get("T") == "success" and event.get("msg") == "authenticated":
                            self._send_subscription(socket, "subscribe", symbols)
                        elif event.get("T") == "error" and event.get("code") == 405 and self._connected:
                            # Alpaca leaves the previous subscription intact on a rejected change.
                            with self._lock:
                                expected = set(self._subscribed)
                                self._stream_error = "ALPACA_STREAM_405"
                            pending, next_sync = False, monotonic() + 30
                        else:
                            self._stream_event(event, expected)
                            if event.get("T") == "subscription":
                                pending = False
        finally:
            with self._lock:
                self._connected = False
                self._subscribed.clear()
                self._quotes.clear()
                self._trades.clear()
                self._bars.clear()
                self._advances.clear()
            self._stream_lock.release()

    @staticmethod
    def _send_subscription(socket, action, symbols):
        socket.send(json.dumps({"action": action, "quotes": symbols, "trades": symbols,
                                "bars": symbols, "updatedBars": symbols}))

    def _stream_event(self, event, requested):
        kind, symbol = event.get("T"), event.get("S")
        if kind == "error":
            raise AlpacaStreamRejected(event.get("code"))
        with self._lock:
            if kind == "subscription":
                observed = (set(event.get("quotes", [])) & set(event.get("trades", []))
                            & set(event.get("bars", [])))
                if observed != requested:
                    raise EntitlementMissing("Alpaca did not acknowledge all required channels")
                for symbol in self._subscribed - observed:
                    for cache in (self._quotes, self._trades, self._bars, self._advances):
                        cache.pop(symbol, None)
                self._subscribed = observed
                self._connected = True
                self._stream_error = None
            elif self._connected and symbol in self._subscribed and kind in {"q", "t", "b", "u"}:
                try:
                    stamp = _utc(event.get("t"))
                except (TypeError, ValueError, OverflowError):
                    raise DataQualityError(("INVALID_ALPACA_STREAM_TIMESTAMP",)) from None
                if kind in {"b", "u"}:
                    bars = self._bars.setdefault(symbol, {})
                    bars[stamp] = event
                    while len(bars) > 480:
                        del bars[min(bars)]
                else:
                    cache = self._quotes if kind == "q" else self._trades
                    if kind == "t":
                        try:
                            trade_price = float(event["p"])
                        except (KeyError, TypeError, ValueError, OverflowError):
                            raise DataQualityError(("INVALID_ALPACA_STREAM_TRADE",)) from None
                        if not self._by_symbol[symbol].is_valid_price(trade_price):
                            # A valid market print can occur between order ticks. Keep only the
                            # most recent eligible print and its original exchange timestamp.
                            self._off_tick_trades += 1
                            return
                    previous = cache.get(symbol)
                    if previous is None or stamp >= _utc(previous["t"]):
                        cache[symbol] = event
                        if kind == "q" and (previous is None or stamp > _utc(previous["t"])):
                            self._advances[symbol] = self._advances.get(symbol, 0) + 1
