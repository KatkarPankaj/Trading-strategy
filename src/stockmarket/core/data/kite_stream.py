"""In-memory Kite quote and order-event stream with bounded reconnects.

Market payloads are decoded into normalized objects and retained only in process memory.
The raw broker frames, authenticated URL, and token are never logged or persisted.
"""

from __future__ import annotations

import asyncio
import json
import math
import struct
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import urlencode
from .kite_client import parse_kite_timestamp

from ..models import OrderStatus
from ..brokers import BrokerOrderStatus


@dataclass(frozen=True, slots=True)
class KiteStreamQuote:
    instrument_token: int
    last_price: float
    timestamp: datetime
    received_at: datetime


@dataclass(frozen=True, slots=True)
class _OrderEvent:
    status: BrokerOrderStatus
    received_at: datetime


class KiteStreamingClient:
    """Streams a bounded instrument set, reconnects and reapplies subscriptions.

    `connect_factory` is injection-only for offline tests. Production uses the
    documented asyncio WebSocket implementation from the `websockets` package.
    """

    def __init__(self, *, url_factory: Callable[[], str], instrument_tokens: set[int],
                 reconnect_min_seconds: float = 1.0, reconnect_max_seconds: float = 30.0,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 connect_factory: Callable[..., Any] | None = None) -> None:
        if not instrument_tokens or len(instrument_tokens) > 3000 \
                or any(isinstance(value, bool) or not isinstance(value, int) or value <= 0
                       for value in instrument_tokens):
            raise ValueError("Kite stream requires 1 to 3000 positive instrument tokens")
        if not 0.1 <= reconnect_min_seconds <= reconnect_max_seconds <= 300:
            raise ValueError("Kite stream reconnect delays must be bounded in [0.1, 300]")
        self._url_factory = url_factory
        self._tokens = tuple(sorted(instrument_tokens))
        self._min_backoff = reconnect_min_seconds
        self._max_backoff = reconnect_max_seconds
        self._clock = clock
        self._connect_factory = connect_factory
        self._guard = threading.RLock()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self.order_updates = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._socket: Any = None
        self._quotes: dict[int, KiteStreamQuote] = {}
        self._orders: dict[str, _OrderEvent] = {}
        self._connected = False
        self._last_message_at: datetime | None = None
        self._last_error = ""
        self._reconnect_count = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._thread_main,
                                        name="kite-stream", daemon=True)
        self._thread.start()

    def wait_until_connected(self, timeout: float = 15.0) -> bool:
        return self._ready.wait(max(0.0, min(float(timeout), 60.0)))

    def stop(self, timeout: float = 10.0) -> bool:
        self._stop.set()
        loop, socket, thread = self._loop, self._socket, self._thread
        if loop and socket and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(socket.close(), loop).result(
                    timeout=max(0.1, min(timeout, 10.0)))
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=max(0.1, min(timeout, 15.0)))
            if thread.is_alive():
                return False
        with self._guard:
            self._thread = None
            self._connected = False
            self._socket = None
        return True

    def health(self) -> dict[str, Any]:
        now = self._now()
        with self._guard:
            last = self._last_message_at
            age = None if last is None else max(0.0, (now - last).total_seconds())
            healthy = self._connected and self._last_error == "" and any(
                0 <= (now - quote.timestamp).total_seconds() <= 30
                and 0 <= (now - quote.received_at).total_seconds() <= 30
                for quote in self._quotes.values())
            return {"connected": self._connected, "healthy": healthy,
                    "last_message_at": last.isoformat() if last else None,
                    "last_message_age_seconds": age,
                    "reconnect_count": self._reconnect_count,
                    "error": self._last_error or None,
                    "subscription_count": len(self._tokens)}

    def quote(self, instrument_token: int, *, max_age_seconds: float = 60.0) -> KiteStreamQuote | None:
        with self._guard:
            item = self._quotes.get(instrument_token)
        if item is None:
            return None
        now = self._now()
        return item if (0 <= (now - item.received_at).total_seconds() <= max_age_seconds
                        and 0 <= (now - item.timestamp).total_seconds() <= max_age_seconds) else None

    def order_status(self, broker_order_id: str, *, max_age_seconds: float = 15.0
                     ) -> BrokerOrderStatus | None:
        with self._guard:
            item = self._orders.get(str(broker_order_id))
        if item is None or not self.health()["connected"]:
            return None
        age = (self._now() - item.received_at).total_seconds()
        return item.status if 0 <= age <= max_age_seconds else None

    def process_message(self, message: bytes | str) -> None:
        """Parse one synthetic/real WebSocket event without retaining the frame."""
        received = self._now()
        if isinstance(message, bytes):
            if len(message) == 1:  # Kite heartbeat
                with self._guard:
                    self._last_message_at = received
                return
            quotes = self.parse_quote_frame(message, received_at=received)
            with self._guard:
                self._quotes.update({item.instrument_token: item for item in quotes
                                     if item.instrument_token in self._tokens})
                self._last_message_at = received
            if self.health()["healthy"]:
                self._ready.set()
            return
        if not isinstance(message, str) or len(message) > 256_000:
            raise ValueError("Kite stream text event is invalid")
        try:
            payload = json.loads(message)
        except json.JSONDecodeError:
            raise ValueError("Kite stream event is invalid JSON") from None
        if not isinstance(payload, dict):
            raise ValueError("Kite stream event must be an object")
        kind = payload.get("type")
        with self._guard:
            self._last_message_at = received
            if kind == "error":
                self._last_error = "KITE_STREAM_PROVIDER_ERROR"
                return
            if kind != "order":
                return
        row = payload.get("data")
        event = self._parse_order_event(row, received)
        with self._guard:
            self._orders[event.broker_order_id] = _OrderEvent(event, received)
            self.order_updates.set()

    @staticmethod
    def parse_quote_frame(frame: bytes, *, received_at: datetime) -> tuple[KiteStreamQuote, ...]:
        if not isinstance(frame, bytes) or len(frame) < 2:
            raise ValueError("Kite quote frame is too short")
        if received_at.tzinfo is None or received_at.utcoffset() is None:
            raise ValueError("receive timestamp must be timezone-aware")
        count = struct.unpack_from(">H", frame, 0)[0]
        offset = 2
        quotes = []
        for _ in range(count):
            if offset + 2 > len(frame):
                raise ValueError("Kite quote frame packet header is truncated")
            length = struct.unpack_from(">H", frame, offset)[0]
            offset += 2
            if length not in {8, 44, 184} or offset + length > len(frame):
                raise ValueError("Kite quote packet length is unsupported or truncated")
            packet = frame[offset:offset + length]
            offset += length
            token, last_raw = struct.unpack_from(">ii", packet, 0)
            if token <= 0 or last_raw < 0:
                raise ValueError("Kite quote packet identity or price is invalid")
            # A live execution quote must carry the exchange timestamp. LTP
            # and quote-mode packets omit it, and receipt time cannot replace it.
            if length != 184:
                continue
            epoch = struct.unpack_from(">I", packet, 60)[0]
            if not epoch:
                continue
            exchange_time = datetime.fromtimestamp(epoch, timezone.utc)
            last_price = last_raw / 100.0
            if not math.isfinite(last_price) or last_price <= 0:
                raise ValueError("Kite quote price is invalid")
            quotes.append(KiteStreamQuote(token, last_price, exchange_time, received_at))
        if offset != len(frame):
            raise ValueError("Kite quote frame has unexpected trailing bytes")
        return tuple(quotes)

    def _thread_main(self) -> None:
        asyncio.run(self._run())

    async def _run(self) -> None:
        backoff = self._min_backoff
        connected_before = False
        while not self._stop.is_set():
            try:
                factory = self._connect_factory
                if factory is None:
                    from websockets.asyncio.client import connect
                    factory = connect
                async with factory(self._url_factory(), open_timeout=10, close_timeout=5,
                                   ping_interval=10, ping_timeout=10, max_size=1_000_000) as ws:
                    self._loop = asyncio.get_running_loop()
                    self._socket = ws
                    await ws.send(json.dumps({"a": "subscribe", "v": list(self._tokens)}))
                    await ws.send(json.dumps({"a": "mode", "v": ["full", list(self._tokens)]}))
                    with self._guard:
                        self._connected = True
                        self._last_error = ""
                        self._last_message_at = None
                        self._quotes.clear()
                        self._orders.clear()
                        self._reconnect_count += int(connected_before)
                        connected_before = True
                    backoff = self._min_backoff
                    async for message in ws:
                        if self._stop.is_set():
                            break
                        self.process_message(message)
                    if not self._stop.is_set():
                        raise ConnectionError("KITE_STREAM_CLOSED")
            except Exception:
                with self._guard:
                    self._connected = False
                    # Do not retain library exceptions: they can contain the URL/token.
                    self._last_error = "KITE_STREAM_CONNECTION_FAILED"
                if not self._stop.is_set():
                    await asyncio.to_thread(self._stop.wait, backoff)
                    backoff = min(self._max_backoff, backoff * 2)
            finally:
                with self._guard:
                    self._connected = False
                    self._socket = None
                    self._ready.clear()
        with self._guard:
            self._connected = False

    @staticmethod
    def _parse_order_event(row: object, received_at: datetime) -> BrokerOrderStatus:
        if not isinstance(row, Mapping):
            raise ValueError("Kite order update is missing normalized fields")
        order_id = str(row.get("order_id") or "")
        client_id = str(row.get("tag") or "")
        quantity = row.get("quantity")
        filled = row.get("filled_quantity", 0)
        average = row.get("average_price")
        raw = str(row.get("status") or "").upper()
        statuses = {"OPEN": OrderStatus.ACCEPTED, "TRIGGER PENDING": OrderStatus.ACCEPTED,
                    "COMPLETE": OrderStatus.FILLED, "CANCELLED": OrderStatus.CANCELLED,
                    "CANCEL PENDING": OrderStatus.CANCEL_PENDING,
                    "REJECTED": OrderStatus.REJECTED}
        if not order_id or isinstance(quantity, bool) or not isinstance(quantity, int) \
                or quantity < 1 or isinstance(filled, bool) or not isinstance(filled, int) \
                or not 0 <= filled <= quantity:
            raise ValueError("Kite order update identity or quantities are invalid")
        if raw in {"CANCELLED", "REJECTED"}:
            status = statuses[raw]
        elif filled >= quantity:
            status = OrderStatus.FILLED
        elif filled > 0:
            status = OrderStatus.PARTIALLY_FILLED
        else:
            status = statuses.get(raw)
        if status is None:
            raise ValueError("Kite order update status is unsupported")
        if average is not None and (isinstance(average, bool) or not isinstance(average, (int, float))
                                    or not math.isfinite(float(average)) or average < 0):
            raise ValueError("Kite order update average price is invalid")
        return BrokerOrderStatus(order_id, client_id, status, quantity, filled,
                                 float(average) if average is not None else None,
                                 broker_state=raw, updated_at=parse_kite_timestamp(
                                     row.get("exchange_update_timestamp")
                                     or row.get("exchange_timestamp")
                                     or row.get("order_timestamp") or received_at))

    def _now(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Kite stream clock must return an aware datetime")
        return now.astimezone(timezone.utc)


def sandbox_stream_url(api_key: str, access_token: str, user_id: str) -> str:
    """Test helper documenting sandbox's separate host and required user_id."""
    if not all(isinstance(value, str) and value.strip()
               for value in (api_key, access_token, user_id)):
        raise ValueError("sandbox stream credentials are incomplete")
    return "wss://ws-sandbox.kite.trade/?" + urlencode({
        "api_key": api_key, "access_token": access_token, "user_id": user_id})
