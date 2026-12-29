"""Read-only Upstox NSE equity data for private paper execution."""

import json
import logging
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd
from websockets.sync.client import connect

from ..brokers import MarketStatus
from .provider import DataUnavailable, MarketDataProvider, Quote, UnsupportedInterval, UnsupportedSymbol

_IST = ZoneInfo("Asia/Kolkata")
_OHLCV = ["open", "high", "low", "close", "volume"]
_LOG = logging.getLogger(__name__)


class UpstoxProvider(MarketDataProvider):
    name = "upstox"
    research_only = True

    def __init__(self, instruments, token, *, markets, clock=None, socket=connect):
        self._instruments = {iid: item for iid, item in instruments.items() if item.market == "IN"}
        by_key = {item.provider_symbol: item for item in self._instruments.values()}
        if (not by_key or len(by_key) != len(self._instruments)
                or any(not key or not key.startswith("NSE_EQ|") for key in by_key)):
            raise ValueError("Upstox needs unique reviewed NSE equity keys")
        self._by_key = by_key
        self._token = token
        self._markets = markets
        self._now = clock or (lambda: datetime.now(timezone.utc))
        self._socket = socket
        self._lock = Lock()
        self._stop = Event()
        self._thread = None
        self._quotes = {}
        self._received = {}
        self._seen = set()
        self._candles = {}
        self._history = {}
        self._connected = False
        self._disconnects = 0
        self._error = None

    def _get(self, path, params=None):
        req = Request("https://api.upstox.com" + path + ("?" + urlencode(params) if params else ""),
                      headers={"Authorization": "Bearer " + self._token, "Accept": "application/json",
                               "User-Agent": "Mozilla/5.0"})
        try:
            with urlopen(req, timeout=10) as response:
                payload = json.load(response)
            if payload.get("status") == "success" and isinstance(payload.get("data"), dict):
                return payload["data"]
        except HTTPError as exc:
            raise DataUnavailable(f"Upstox market data HTTP {exc.code}") from None
        except (URLError, OSError, ValueError):
            pass
        raise DataUnavailable("Upstox market data request failed")

    def rest_quote(self, instrument):
        """Acceptance probe only. Execution quotes are WebSocket-only."""
        return self.rest_quotes([instrument])[instrument.instrument_id]

    def rest_quotes(self, instruments):
        """Fetch private research snapshots with depth in one read-only request."""
        instruments = tuple(instruments)
        if not 1 <= len(instruments) <= 500:
            raise ValueError("Upstox full quote requires 1–500 instruments")
        data = self._get("/v2/market-quote/quotes", {
            "instrument_key": ",".join(item.provider_symbol for item in instruments)})
        rows = {}
        for instrument in instruments:
            row = data.get(f"NSE_EQ:{instrument.symbol}")
            if not row or row.get("instrument_token") != instrument.provider_symbol:
                raise DataUnavailable("Upstox quote identity mismatch")
            rows[instrument.instrument_id] = row
        return rows

    def start(self):
        with self._lock:
            if self._thread is None and not self._stop.is_set():
                self._thread = Thread(target=self._stream, name="upstox-feed", daemon=True)
                self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _stream(self):
        from upstox_client.feeder.proto.MarketDataFeedV3_pb2 import FeedResponse

        delay = 1
        while not self._stop.is_set():
            try:
                url = self._get("/v3/feed/market-data-feed/authorize")["authorized_redirect_uri"]
                destination = urlsplit(url)
                if (destination.scheme != "wss" or not destination.hostname
                        or not destination.hostname.endswith(".upstox.com")
                        or destination.username or destination.password):
                    raise DataUnavailable("Unexpected Upstox feed destination")
                with self._socket(url, open_timeout=8, close_timeout=1, max_size=4 * 1024 * 1024) as stream:
                    stream.send(json.dumps({"guid": uuid4().hex, "method": "sub",
                                            "data": {"mode": "full", "instrumentKeys": list(self._by_key)}}).encode())
                    with self._lock:
                        self._connected = True
                        self._error = None
                    while not self._stop.is_set():
                        data = stream.recv(timeout=30)
                        if not isinstance(data, bytes):
                            raise DataUnavailable("Unexpected Upstox feed frame")
                        self._ingest(FeedResponse.FromString(data))
                        delay = 1
            except Exception as exc:
                # Connection exceptions can contain the one-use authorized URL.
                with self._lock:
                    code = getattr(getattr(exc, "response", None), "status_code", None)
                    self._error = f"{type(exc).__name__} HTTP {code}" if isinstance(code, int) else type(exc).__name__
                    self._disconnects += 1
                _LOG.warning("Upstox feed reconnecting (%s)", type(exc).__name__)
            finally:
                with self._lock:
                    self._connected = False
                    self._quotes.clear()
                    self._received.clear()
                    self._seen.clear()
            self._stop.wait(delay)
            delay = min(30, delay * 2)

    def _ingest(self, response):
        received_at = self._now()
        with self._lock:
            for key, feed in response.feeds.items():
                instrument = self._by_key.get(key)
                if instrument is not None:
                    self._seen.add(instrument.instrument_id)
                if instrument is None or not feed.HasField("fullFeed"):
                    continue
                market = feed.fullFeed.marketFF
                trade = market.ltpc
                iid = instrument.instrument_id
                if trade.ltt > 0 and instrument.is_valid_price(trade.ltp):
                    stamp = datetime.fromtimestamp(trade.ltt / 1000, timezone.utc)
                    depth = market.marketLevel.bidAskQuote
                    bid, ask = (depth[0].bidP, depth[0].askP) if depth else (None, None)
                    if (bid is not None and ask is not None and bid <= ask
                            and instrument.is_valid_price(bid) and instrument.is_valid_price(ask)):
                        previous = self._quotes.get(iid)
                        if previous is None or stamp >= previous.timestamp:
                            self._quotes[iid] = Quote(iid, trade.ltp, stamp, self.name, bid, ask, market.vtt)
                            self._received[iid] = received_at
                for candle in market.marketOHLC.ohlc:
                    if candle.interval in {"I1", "I30", "1d", "I1440"} and candle.ts > 0:
                        self._candles[(iid, candle.interval)] = {
                            "timestamp": datetime.fromtimestamp(candle.ts / 1000, timezone.utc),
                            "open": candle.open, "high": candle.high, "low": candle.low,
                            "close": candle.close, "volume": candle.vol,
                        }

    def status(self):
        with self._lock:
            now = self._now()
            rows = [{"instrument_id": row.instrument_id, "price": row.price, "bid": row.bid, "ask": row.ask,
                     "volume": row.volume, "timestamp": row.timestamp.isoformat(),
                     "received_at": self._received[row.instrument_id].isoformat()
                     if row.instrument_id in self._received else None,
                     "blocker": self._quote_blocker(row, now),
                     "age_seconds": round((now - row.timestamp).total_seconds(), 2)}
                    for row in sorted(self._quotes.values(), key=lambda x: x.instrument_id)]
            return {"provider": self.name, "data_kind": "ACTUAL_MARKET_WEBSOCKET",
                    "connected": self._connected, "reconnects": self._disconnects,
                    "last_error": self._error, "subscribed": len(self._by_key), "quotes": rows,
                    "observed_instruments": sorted(self._seen),
                    "stream_candles": len(self._candles)}

    def get_instrument(self, symbol, market=None):
        for item in self._instruments.values():
            if symbol in {item.symbol, item.instrument_id} and market in {None, "IN"}:
                return item
        raise UnsupportedSymbol("Unknown Upstox NSE equity")

    def get_quote(self, instrument):
        self.start()
        with self._lock:
            quote_row = self._quotes.get(instrument.instrument_id) if self._connected else None
            blocker = self._quote_blocker(quote_row, self._now())
        if blocker:
            raise DataUnavailable(f"{blocker}: {instrument.instrument_id}")
        return quote_row

    @staticmethod
    def _quote_blocker(row, now):
        if row is None:
            return "UPSTOX_WEBSOCKET_BOOK_MISSING"
        if row.timestamp > now:
            return "UPSTOX_WEBSOCKET_TRADE_TIMESTAMP_IN_FUTURE"
        if now - row.timestamp > timedelta(seconds=60):
            return "UPSTOX_WEBSOCKET_TRADE_STALE"
        return None

    def execution_book(self, instrument_id):
        try:
            latest = self.get_quote(self._instruments[instrument_id])
        except DataUnavailable:
            return None
        if latest.bid is None or latest.ask is None or not 0 < latest.bid <= latest.ask < float("inf"):
            return None
        return latest.bid, latest.ask

    def _cached_candles(self, path, ttl):
        now = monotonic()
        with self._lock:
            cached = self._history.get(path)
        if cached is not None and now - cached[0] < ttl:
            return cached[1]
        candles = self._get(path).get("candles")
        if not isinstance(candles, list):
            raise DataUnavailable("Upstox candles unavailable")
        with self._lock:
            if len(self._history) >= 512:
                self._history.pop(next(iter(self._history)))
            self._history[path] = (now, candles)
        return candles

    def get_ohlcv(self, instrument, interval, start, end):
        group = {"1m": ("minutes", 1), "5m": ("minutes", 5), "15m": ("minutes", 15),
                 "30m": ("minutes", 30), "1h": ("hours", 1), "1d": ("days", 1)}.get(interval)
        if group is None:
            raise UnsupportedInterval("Upstox interval is not supported")
        key = quote(instrument.provider_symbol, safe="")
        first, last = (at.astimezone(_IST).date() for at in (start, end))
        today = self._now().astimezone(_IST).date()
        root = "/v3/historical-candle"
        suffix = f"{key}/{group[0]}/{group[1]}"
        historic_end = min(last, today - timedelta(days=1))
        candles = []
        if first <= historic_end:
            candles.extend(self._cached_candles(f"{root}/{suffix}/{historic_end}/{first}", 3600))
        if first <= today <= last:
            candles.extend(self._cached_candles(f"{root}/intraday/{suffix}", 25))
        if not candles:
            raise DataUnavailable("Upstox returned no candles in the requested window")
        try:
            frame = pd.DataFrame([row[:6] for row in candles], columns=["timestamp", *_OHLCV])
            frame = frame.set_index(pd.to_datetime(frame.pop("timestamp"), utc=True)).astype(float).sort_index()
        except (TypeError, ValueError):
            raise DataUnavailable("Malformed Upstox candles") from None
        return frame.loc[(frame.index >= start) & (frame.index <= end)]

    def get_market_status(self, market):
        now = self._now()
        phase = self._markets.phase(market, now)
        return MarketStatus(market, phase.value == "REGULAR", now, phase.value)
