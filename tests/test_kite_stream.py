from __future__ import annotations

import asyncio
import json
import struct
import time
from datetime import datetime, timezone

from stockmarket.core.data.kite_stream import KiteStreamingClient
from stockmarket.core.models import OrderStatus


NOW = datetime(2026, 11, 27, 5, 0, tzinfo=timezone.utc)


def test_parses_kite_full_quote_packet_timestamp_and_heartbeat():
    packet = bytearray(184)
    struct.pack_into(">ii", packet, 0, 1234, 12_345)  # token, paise price
    struct.pack_into(">I", packet, 60, int(NOW.timestamp()))
    frame = struct.pack(">HH", 1, len(packet)) + packet
    parsed = KiteStreamingClient.parse_quote_frame(frame, received_at=NOW)
    assert len(parsed) == 1
    assert parsed[0].instrument_token == 1234
    assert parsed[0].last_price == 123.45
    assert parsed[0].timestamp == NOW
    ltp = struct.pack(">ii", 1234, 12_345)
    assert KiteStreamingClient.parse_quote_frame(
        struct.pack(">HH", 1, len(ltp)) + ltp, received_at=NOW) == ()


def test_parses_order_events_and_does_not_retain_provider_error_text():
    stream = KiteStreamingClient(url_factory=lambda: "wss://synthetic.invalid/?token=secret",
                                 instrument_tokens={1}, clock=lambda: NOW)
    stream._connected = True
    stream.process_message(json.dumps({"type": "order", "data": {
        "order_id": "42", "tag": "managed-entry", "quantity": 4,
        "filled_quantity": 2, "average_price": 10.5, "status": "OPEN"}}))
    status = stream.order_status("42")
    assert status is not None
    assert status.status is OrderStatus.PARTIALLY_FILLED
    assert status.filled_quantity == 2
    stream.process_message(json.dumps({"type": "order", "data": {
        "order_id": "43", "tag": "managed-entry", "quantity": 4,
        "filled_quantity": 4, "average_price": 10.5, "status": "OPEN"}}))
    complete = stream.order_status("43")
    assert complete is not None and complete.status is OrderStatus.FILLED

    stream.process_message(json.dumps({"type": "error", "data": "secret-token-value"}))
    assert "secret-token-value" not in json.dumps(stream.health())


def test_reconnect_resubscribes_and_never_exposes_socket_url():
    class FakeSocket:
        def __init__(self, *, drop_after_heartbeat=False):
            self.closed = asyncio.Event()
            self.sent = []
            self.first = True
            self.drop_after_heartbeat = drop_after_heartbeat

        async def send(self, value):
            self.sent.append(json.loads(value))

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.first:
                self.first = False
                packet = bytearray(184)
                struct.pack_into(">ii", packet, 0, 1, 12_345)
                struct.pack_into(">I", packet, 60, int(time.time()))
                return struct.pack(">HH", 1, len(packet)) + packet
            if self.drop_after_heartbeat:
                self.drop_after_heartbeat = False
                await asyncio.sleep(0.02)
                raise StopAsyncIteration
            await self.closed.wait()
            raise StopAsyncIteration

        async def close(self):
            self.closed.set()

    attempts = []
    sockets = []

    class Context:
        def __init__(self, socket):
            self.socket = socket

        async def __aenter__(self):
            if not attempts:
                attempts.append("failed")
                raise RuntimeError("wss://ws.kite.trade/?access_token=secret")
            return self.socket

        async def __aexit__(self, *_):
            return False

    def fake_connect(url, **kwargs):
        assert "secret-token" in url
        assert kwargs["ping_interval"] == 10
        attempts.append("connected")
        socket = FakeSocket(drop_after_heartbeat=len(sockets) == 0)
        sockets.append(socket)
        return Context(socket)

    stream = KiteStreamingClient(
        url_factory=lambda: "wss://ws.kite.trade/?access_token=secret-token",
        instrument_tokens={1, 2}, reconnect_min_seconds=0.1,
        reconnect_max_seconds=0.2, connect_factory=fake_connect)
    stream.start()
    assert stream.wait_until_connected(timeout=2)
    deadline = time.monotonic() + 2
    while (stream.health()["reconnect_count"] < 1 or not stream.health()["healthy"]) \
            and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stream.health()["healthy"] is True
    expected_subscription = [
        {"a": "subscribe", "v": [1, 2]},
        {"a": "mode", "v": ["full", [1, 2]]},
    ]
    assert len(sockets) >= 2
    assert all(socket.sent == expected_subscription for socket in sockets[:2])
    assert stream.stop()
    health_json = json.dumps(stream.health())
    assert "secret-token" not in health_json
    assert "access_token=secret" not in health_json


def test_heartbeat_and_stale_ticks_do_not_make_stream_ready():
    stream = KiteStreamingClient(url_factory=lambda: "wss://synthetic.invalid",
                                 instrument_tokens={1}, clock=lambda: NOW)
    stream._connected = True
    stream.process_message(b"\x00")
    packet = bytearray(184)
    struct.pack_into(">ii", packet, 0, 1, 12_345)
    struct.pack_into(">I", packet, 60, int(NOW.timestamp()) - 31)
    stream.process_message(struct.pack(">HH", 1, len(packet)) + packet)
    assert not stream.health()["healthy"]
    assert not stream.wait_until_connected(timeout=0)
    struct.pack_into(">I", packet, 60, int(NOW.timestamp()))
    stream.process_message(struct.pack(">HH", 1, len(packet)) + packet)
    assert stream.health()["healthy"]
    assert stream.wait_until_connected(timeout=0)
