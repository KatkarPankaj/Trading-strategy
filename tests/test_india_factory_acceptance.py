"""India factory acceptance using fake market, AI, HTTP and WebSocket transports."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import struct
from threading import RLock
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import pandas as pd
import pytest

from stockmarket.api.app import create_app
from stockmarket.api.bootstrap import build_context
from stockmarket.core.ai import AIAnalyst
from stockmarket.core.data.provider import Quote
from stockmarket.core.market_profiles import default_research_sessions
from stockmarket.core.markets import default_markets
from stockmarket.core.settings import load_settings
from test_personal_research import AdvisoryAI, ResearchData


class IndiaData(ResearchData):
    research_only = False

    def __init__(self, clock, *, breakout):
        super().__init__(breakout=breakout)
        self.clock = clock
        self.daily.index = pd.date_range(
            end="2026-11-25 15:30", periods=len(self.daily), freq="B", tz="Asia/Kolkata")
        self.intraday.index = pd.date_range(
            start="2026-11-26 09:15", periods=len(self.intraday), freq="5min", tz="Asia/Kolkata")

    def get_quote(self, instrument):
        return Quote(instrument.instrument_id, 102.0, self.clock(), self.name)


@pytest.fixture
def india_factory(tmp_path, monkeypatch):
    from stockmarket.core.data import kite_client
    from websockets.asyncio import client as socket_module

    moment = [datetime(2026, 11, 26, 6, 15, tzinfo=timezone.utc)]
    counters = Counter()
    request_times = []
    instruments = [f"TEST{index:02d}" for index in range(50)]

    def fixture_text(name, content):
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        return str(path), sha256(path.read_bytes()).hexdigest()

    env = {
        "APP_ENV": "test", "MARKETS": "IN", "BASE_CURRENCY": "INR",
        "PAPER_EXECUTION_MARKET": "IN", "PAPER_STARTING_CASH": "20000",
        "DATA_PROVIDER": "mock", "INSTRUMENT_BOOTSTRAP": "none",
        "ENTRY_WINDOW_START": "09:45", "ENTRY_WINDOW_END": "15:00",
        "MAX_POSITION_QUANTITY": "100", "MAX_ORDER_NOTIONAL": "5000",
        "DATABASE_URL": f"sqlite:///{(tmp_path / 'paper.db').as_posix()}",
        "INDIA_LIVE_DATABASE_URL": f"sqlite:///{(tmp_path / 'india.db').as_posix()}",
        "INDIA_EXECUTION_MODE": "LIVE_MANUAL", "LIVE_TRADING_ENABLED": "false",
        "LIVE_AUTO_ENABLED": "false", "INDIA_LIVE_ENTRIES_PAUSED": "true",
        "KITE_BROKER_ENABLED": "true", "KITE_ENVIRONMENT": "production",
        "KITE_API_KEY": "fixture-key", "API_TOKEN": "fixture-token",
        "KITE_LIVE_MARKET_DATA_PERMISSION_CONFIRMED": "true",
        "KITE_DATA_RETENTION_PERMISSION_CONFIRMED": "true",
        "KITE_EXTERNAL_AI_DATA_PERMISSION_CONFIRMED": "true",
        "KITE_MONTHLY_CREDIT_BUDGET": "50000", "KITE_HARD_STOP_PERCENT": "80",
        "KITE_RESERVE_PERCENT": "20", "INDIA_LIVE_RECONCILIATION_INTERVAL_SECONDS": "900",
        "INDIA_RESEARCH_INTERVAL_SECONDS": "900", "INDIA_LIVE_EOD_EXIT_MINUTES": "10",
    }
    env["INDIA_NIFTY50_CONSTITUENTS_FILE"], env["INDIA_NIFTY50_CONSTITUENTS_SHA256"] = fixture_text(
        "nifty.csv", "Company Name,Industry,Symbol,Series\n" +
        "".join(f"{symbol},Technology,{symbol},EQ\n" for symbol in instruments))
    env["INDIA_KITE_INSTRUMENT_MASTER_FILE"], env["INDIA_KITE_INSTRUMENT_MASTER_SHA256"] = fixture_text(
        "kite.csv", "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange\n" +
        "".join(f"{257 + index * 256},{index + 1},{symbol},{symbol},0,,0,0.05,1,EQ,NSE,NSE\n"
                for index, symbol in enumerate(instruments)))
    env["INDIA_NSE_CUTOFFS_FILE"], env["INDIA_NSE_CUTOFFS_SHA256"] = fixture_text(
        "cutoffs.json", json.dumps({
            "valid_from": "2026-11-26", "valid_through": "2026-11-27",
            "source": "https://www.nseindia.com/static/products-services/closing-auction-session",
            "continuous_close_ist": {symbol: "15:15" for symbol in instruments},
        }))
    env["KITE_ACCESS_TOKEN_FILE"], fingerprint = fixture_text("token", "fixture-credential")
    fixture_text("token.metadata.json", json.dumps({
        "expires_at": "2099-01-01T00:00:00+00:00", "token_sha256": fingerprint}))

    class Reply:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def getcode(self):
            return 200

        def read(self, _size):
            return json.dumps({"status": "success", "data": self.payload}).encode()

    class Transport:
        def open(self, request, timeout):
            url = urlsplit(request.full_url)
            assert url.hostname == "api.kite.trade"
            assert request.method == "GET", "paused application must never submit external orders"
            counters[(request.method, url.path)] += 1
            request_times.append(monotonic())
            return Reply({
                "/user/profile": {"user_id": "OFFLINE"},
                "/user/margins/equity": {"available": {"cash": 20000}, "net": 20000},
                "/portfolio/positions": {"net": []}, "/portfolio/holdings": [],
                "/orders": [], "/trades": [],
            }[url.path])

    class Socket:
        finished = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def send(self, _payload):
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(0.02)
            if self.finished:
                raise StopAsyncIteration
            packets = []
            for index in range(50):
                packet = bytearray(184)
                price = getattr(self, "price_paise", 10_250)
                if getattr(self, "symbol_index", index) != index:
                    price = 10_000
                struct.pack_into(">ii", packet, 0, 257 + index * 256,
                                 price)
                struct.pack_into(">I", packet, 60, int(moment[0].timestamp()))
                packets.append(struct.pack(">H", len(packet)) + packet)
            return struct.pack(">H", len(packets)) + b"".join(packets)

        async def close(self):
            self.finished = True

    monkeypatch.setattr(kite_client, "build_opener", lambda *_: Transport())
    monkeypatch.setattr(socket_module, "connect", lambda *_args, **_kwargs: Socket())

    contexts = []

    def app(*, breakout, start_schedule=False, reviewed_sectors=False, broker=None,
            execution_target=None, stop_reprice_bps=0, local_production=False, restricted=False, diversified=False):
        kwargs = dict(env, INDIA_RESEARCH_INTERVAL_SECONDS="900" if start_schedule else "0")
        if restricted:
            from pathlib import Path

            overlay = Path(__file__).resolve().parents[1] / "config" / "india-first-day.env.example"
            kwargs.update(line.split("=", 1) for line in overlay.read_text().splitlines()
                          if line and not line.startswith("#"))
        if local_production:
            from stockmarket.core.persistence import open_store
            from stockmarket.core.settings import _DEV_RISK

            kwargs.update({name: str(value) for name, value in _DEV_RISK.items()})
            kwargs.update(APP_ENV="production", INDIA_LOCAL_PRODUCTION="true", TRADING_MODE="paper")
            if not (tmp_path / "paper.db").exists():
                open_store(kwargs["DATABASE_URL"]).db.close()
        if broker is not None:
            kwargs.update(LIVE_TRADING_ENABLED="true", INDIA_LIVE_ENTRIES_PAUSED="false",
                          KITE_STATIC_IP_VERIFIED="true", INDIA_LIVE_TARGET_TIMEOUT_SECONDS="60",
                          INDIA_LIVE_STOP_REPRICE_MAX_BPS=str(stop_reprice_bps))
            monkeypatch.setattr(kite_client, "build_opener", lambda *_: broker)
            monkeypatch.setattr(socket_module, "connect", lambda *_args, **_kwargs: broker.socket(Socket))
        if reviewed_sectors:
            kwargs["INSTRUMENT_MASTER_FILE"], _ = fixture_text("sectors.json", json.dumps([
                {"symbol": symbol, "market": "IN", "mic": "XNSE", "asset_class": "EQUITY",
                 "tick_size": 0.05, "lot_size": 1, "sector": f"Sector {symbol}" if diversified else "Technology"}
                for symbol in instruments]))
        data = IndiaData(lambda: moment[0], breakout=breakout)
        strategy_options = {}
        if execution_target is not None:
            from stockmarket.core.strategies.orb_vwap import OrbVwapConfig, OrbVwapStrategy

            strategy_options["research_strategies"] = {
                "orb_vwap": OrbVwapStrategy(OrbVwapConfig(take_profit_pct=execution_target))}
        ctx = build_context(load_settings(kwargs), kwargs, clock=lambda: moment[0],
            research_analyst=AIAnalyst(AdvisoryAI(), clock=lambda: moment[0], max_input_chars=32768),
            market_data_provider=data,
            research_sessions=default_research_sessions(default_markets()),
            market_stats=lambda _: {"average_daily_traded_value": 100_000_000.0,
                                    "expected_slippage_bps": 5.0, "correlated_exposure": 0.0},
            **strategy_options)
        contexts.append(ctx)
        return ctx, create_app(ctx)

    yield app, moment, counters, request_times
    for ctx in contexts:
        ctx.store.db.close()


HEADERS = {"Authorization": "Bearer fixture-token"}


def test_india_manual_research_and_journal_without_order_execution(india_factory):
    factory, _, counters, _ = india_factory
    ctx, app = factory(breakout=True)
    instrument = next(i for i in ctx.instruments.values() if i.exchange == "XNSE")
    with TestClient(app) as client:
        added = client.post("/watchlist", headers=HEADERS,
                            json={"instrument_id": instrument.instrument_id})
        assert added.status_code == 200, added.text
        watch = client.get("/india/manual/research", headers=HEADERS)
        assert watch.status_code == 200, watch.text
        assert any(row["symbol"] == instrument.symbol for row in watch.json()["candidates"])
        assert watch.json()["publisher_enabled"] is False
        for side, price in (("BUY", 100), ("SELL", 101)):
            fill = client.post("/india/manual/fills", headers=HEADERS,
                               json={"symbol": instrument.symbol, "side": side,
                                     "quantity": 10, "price": price, "operator_reference": side})
            assert fill.status_code == 200, fill.text
            assert fill.json()["provenance"] == "USER_ENTERED"
        history = client.get("/india/manual/fills", headers=HEADERS).json()["fills"]
        assert len(history) == 2
        assert history[-1]["estimated_net_pnl"] == round(
            10 - sum(row["estimated_charges"] for row in history), 2)
        assert sum(count for (method, _), count in counters.items() if method != "GET") == 0


def test_india_local_production_factory_owns_both_files_and_restarts(india_factory):
    import subprocess
    import sys
    from pathlib import Path

    factory, _, counters, _ = india_factory
    ctx, app = factory(breakout=True, local_production=True)
    with TestClient(app) as client:
        status = client.get("/india/live/readiness", headers=HEADERS)
        assert status.status_code == 200
        assert status.json()["entries_paused"] and not status.json()["ready"]
        assert "Zerodha resident-retail tariff is unconfirmed" in status.json()["blockers"]
        assert ctx.store.db.query("PRAGMA synchronous")[0]["synchronous"] == 2
        assert ctx.india_live_ledger.db.query("PRAGMA synchronous")[0]["synchronous"] == 2
        with pytest.raises(ValueError, match="PAPER_WORKER_ALREADY_OWNED"):
            factory(breakout=True, local_production=True)
        for database in (ctx.store.db, ctx.india_live_ledger.db):
            child = subprocess.run([sys.executable, "-c", "from stockmarket.core.paper_worker import "
                "PaperWorkerLease; import sys; PaperWorkerLease(sys.argv[1], machine_wide=True)", database.path],
                cwd=Path(__file__).resolve().parents[1] / "src", capture_output=True, text=True, timeout=10)
            assert child.returncode != 0 and "PAPER_WORKER_ALREADY_OWNED" in child.stderr, child.stderr
    _, reopened = factory(breakout=True, local_production=True)
    with TestClient(reopened) as client:
        assert client.get("/india/live/readiness", headers=HEADERS).json()["entries_paused"]
    assert counters["GET", "/user/profile"] == 2


def test_restricted_india_size_fails_delivery_stress_profit_gate_at_default_target():
    from stockmarket.core.india_charges import estimate_cnc_leg, stress_cnc_leg

    assert estimate_cnc_leg(10, 100.0, sell=True, delivery=True) == 16.38
    assert estimate_cnc_leg(10, 100.0, sell=True, delivery=False) == 1.40
    entry, target = 100.0, 100.8
    fees = stress_cnc_leg(10, entry, sell=False) + stress_cnc_leg(10, target, sell=True)
    slippage = (entry + target) * 10 * 5 / 10_000
    assert (target - entry) * 10 - fees - slippage < 0


class OfflineBroker:
    def __init__(self, clock, counters):
        self.clock = clock
        self.counters = counters
        self.orders = {}
        self.trades = []
        self.events = deque()
        self.lock = RLock()
        self.price_paise = 10_000
        self.symbol_index = None
        self.fill_next_limit_sell = False
        self.hide_prior_day_book = False
        self.missing_history = set()
        self.timeout_next_entry = False
        self.disconnect_next = False
        self.throttle_path = None
        self.dispatches = []
        self.settled_holdings = []
        self.reject_next_stop = False
        self.inject_flatten_snapshot_drift = False
        self.positions_before_drift = 0

    def socket(self, base):
        broker = self

        class Socket(base):
            async def __anext__(self):
                with broker.lock:
                    if broker.disconnect_next:
                        broker.disconnect_next = False
                        raise OSError("fixture WebSocket disconnect")
                    if broker.events:
                        return broker.events.popleft()
                    self.price_paise = broker.price_paise
                    self.symbol_index = broker.symbol_index
                return await super().__anext__()

        return Socket()

    def update(self, row, **changes):
        row.update(changes, exchange_update_timestamp=self.clock().isoformat())
        self.events.append(json.dumps({"type": "order", "data": row}))

    def fill(self, order_id, quantity, price, charges):
        with self.lock:
            row = self.orders[order_id]
            total = row["filled_quantity"] + quantity
            assert 0 < quantity and total <= row["quantity"]
            assert row["status"] in {"OPEN", "TRIGGER PENDING"}
            average = (row["average_price"] * row["filled_quantity"] + price * quantity) / total
            self.trades.append({"trade_id": f"T{len(self.trades) + 1}", "order_id": order_id,
                                "tradingsymbol": row["tradingsymbol"], "exchange": "NSE",
                                "transaction_type": row["transaction_type"], "product": "CNC",
                                "quantity": quantity, "average_price": price, "charges": charges,
                                "fill_timestamp": self.clock().isoformat()})
            self.update(row, filled_quantity=total, average_price=average,
                        status="COMPLETE" if total == row["quantity"] else "OPEN")

    def positions(self):
        if self.positions_before_drift:
            self.positions_before_drift -= 1
            if self.positions_before_drift == 0:
                return {"net": []}
        positions = {}
        for trade in self.trades:
            symbol = trade["tradingsymbol"]
            row = positions.setdefault(symbol, {"exchange": "NSE", "tradingsymbol": symbol,
                                                "quantity": 0, "average_price": 0})
            quantity = trade["quantity"]
            if trade["transaction_type"] == "BUY":
                row["average_price"] = (row["average_price"] * row["quantity"]
                                        + trade["average_price"] * quantity) / (row["quantity"] + quantity)
                row["quantity"] += quantity
            else:
                row["quantity"] -= quantity
            assert row["quantity"] >= 0
        carried = {row["tradingsymbol"] for row in self.settled_holdings}
        return {"net": [row for symbol, row in positions.items() if symbol not in carried]}

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        assert url.hostname == "api.kite.trade"
        path, method = url.path, request.method
        with self.lock:
            self.counters[method, path] += 1
            self.dispatches.append((method, path, monotonic()))
            if self.throttle_path == (method, path):
                from urllib.error import HTTPError

                self.throttle_path = None
                raise HTTPError(request.full_url, 429, "fixture throttling", {}, None)
            if method == "GET":
                if path.startswith("/orders/"):
                    order_id = path.rsplit("/", 1)[-1]
                    if order_id in self.missing_history:
                        from urllib.error import HTTPError

                        raise HTTPError(request.full_url, 404, "unknown history", {}, None)
                    data = [self.orders[order_id]]
                elif path == "/orders" and self.hide_prior_day_book:
                    data = [row for row in self.orders.values()
                            if row["order_timestamp"][:10] == self.clock().date().isoformat()]
                else:
                    data = {"/user/profile": lambda: {"user_id": "OFFLINE"},
                            "/user/margins/equity": lambda: {"available": {"cash": 20000}, "net": 20000},
                            "/portfolio/positions": self.positions,
                            "/portfolio/holdings": lambda: self.settled_holdings, "/orders": lambda: list(self.orders.values()),
                            "/trades": lambda: self.trades}[path]()
            elif method == "POST":
                assert path == "/orders/regular"
                form = {key: values[0] for key, values in parse_qs(request.data.decode()).items()}
                if self.reject_next_stop and form["order_type"] == "SL" and form["transaction_type"] == "SELL":
                    from urllib.error import HTTPError

                    self.reject_next_stop = False
                    raise HTTPError(request.full_url, 400, "fixture stop rejected", {}, None)
                assert form["product"] == "CNC" and form["validity"] == "DAY"
                assert not any(row["tag"] == form["tag"] for row in self.orders.values())
                order_id = f"{len(self.orders) + 1:06d}"
                row = {**form, "order_id": order_id, "quantity": int(form["quantity"]),
                       "average_price": 0, "filled_quantity": 0, "order_timestamp": self.clock().isoformat()}
                self.orders[order_id] = row
                self.update(row, status="TRIGGER PENDING" if form["order_type"] == "SL" else "OPEN")
                if self.timeout_next_entry and form["transaction_type"] == "BUY":
                    self.timeout_next_entry = False
                    raise TimeoutError("fixture accepted entry before response timeout")
                if self.fill_next_limit_sell and form["order_type"] == "LIMIT" \
                        and form["transaction_type"] == "SELL":
                    self.fill_next_limit_sell = False
                    self.fill(order_id, row["quantity"], float(row["price"]), 1.75)
                data = {"order_id": order_id}
            else:
                assert path.startswith("/orders/regular/")
                order_id = path.rsplit("/", 1)[-1]
                row = self.orders[order_id]
                if method == "DELETE":
                    assert row["status"] in {"OPEN", "TRIGGER PENDING"}
                    self.update(row, status="CANCELLED")
                    if (self.inject_flatten_snapshot_drift and row["order_type"] == "SL"
                            and not any(item["order_type"] == "SL" and item["transaction_type"] == "SELL"
                                        and item["status"] in {"OPEN", "TRIGGER PENDING"} for item in self.orders.values())):
                        self.inject_flatten_snapshot_drift = False
                        self.positions_before_drift = 2
                else:
                    assert method == "PUT"
                    form = {key: values[0] for key, values in parse_qs(request.data.decode()).items()}
                    if "quantity" in form:
                        form["quantity"] = int(form["quantity"])
                    self.update(row, **form)
                data = {"order_id": order_id}
            from io import BytesIO

            response = BytesIO(json.dumps({"status": "success", "data": data}).encode())
            response.getcode = lambda: 200
            return response


def eventually(read, predicate=bool, *, seconds=12):
    deadline = monotonic() + seconds
    while True:
        result = read()
        if predicate(result):
            return result
        assert monotonic() < deadline, result
        sleep(0.05)


@pytest.mark.parametrize("scenario", ["stop", "stop-gap", "target", "target-timeout", "flatten", "flatten-unfilled",
                                      "emergency", "default-economics", "risk-rejected", "overnight-unverified",
                                      "overnight-settled", "overnight-partial", "overnight-rejected",
                                      "day-confirmed", "day-missing", "ambiguous", "restricted", "loaded"])
def test_india_execution_factory_manual_entry_and_stop(india_factory, monkeypatch, scenario, request):
    from importlib import import_module
    import socket

    def reject_network(*args, **kwargs):
        raise AssertionError("The acceptance environment forbids outbound network access")

    connect = socket.socket.connect

    def local_self_pipe(sock, address):
        if address[0] == "127.0.0.1":
            return connect(sock, address)
        return reject_network(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_self_pipe)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_network)
    monkeypatch.setattr(socket, "getaddrinfo", reject_network)
    factory, moment, counters, _ = india_factory
    if scenario == "loaded":
        moment[0] = moment[0].replace(hour=3, minute=45)
    session_start = moment[0]
    broker = OfflineBroker(lambda: moment[0], counters)
    profitable = scenario == "target"
    settings = {"breakout": True, "reviewed_sectors": scenario != "risk-rejected", "broker": broker,
                "execution_target": None if scenario == "default-economics" else 0.03 if scenario == "loaded" else 0.02,
                "stop_reprice_bps": 50 if scenario == "stop-gap" else 0,
                "restricted": scenario == "restricted", "diversified": scenario == "loaded",
                "start_schedule": scenario == "loaded"}
    ctx, app = factory(**settings)
    decision = {"operator": "offline-operator", "note": "isolated acceptance"}
    with TestClient(app) as client:
        def get(path):
            response = client.get(f"/india/live/{path}", headers=HEADERS)
            assert response.status_code == 200, response.text
            return response.json()

        def resume():
            return client.post("/india/live/control/resume", json=decision, headers=HEADERS)

        blocked = resume()
        assert blocked.status_code == 409
        assert "production broker validation of prior-session protection recovery remains pending" in blocked.json()["detail"]
        # Simulate the outstanding production release attestations only. All
        # operational gates and the real authenticated resume remain active.
        monkeypatch.setattr(import_module("stockmarket.api.app"), "INDIA_PRODUCTION_RELEASE_BLOCKERS", ())
        eventually(lambda: get("readiness"), lambda status: status["blockers"] == [
            "persisted India live entries are paused"] or status["ready"])
        response = resume()
        assert response.status_code == 200, response.text
        def advance_monitor(minutes):
            with ctx.india_live_monitor._flight:
                moment[0] += timedelta(minutes=minutes)
                eventually(lambda: ctx.india_live_executor.broker.stream_quote("XNSE:TEST00"))
            return eventually(ctx.india_live_monitor.run_once, lambda row: row["status"] != "BUSY")

        if scenario == "loaded":
            for interval in range(10):
                if interval == 2:
                    broker.throttle_path = ("GET", "/user/margins/equity")
                    assert advance_monitor(15)["status"] == "FAILED"
                    assert broker.throttle_path is None
                else:
                    assert advance_monitor(15)["status"] == "HEALTHY"
                if interval == 5:
                    broker.disconnect_next = True
                    eventually(ctx.india_live_executor.broker.stream_health,
                               lambda stream: stream["healthy"] and stream["reconnect_count"] >= 1)
            resume().raise_for_status()
        shortlist = client.post("/india/live/candidates/shortlist", headers=HEADERS)
        assert shortlist.status_code == 200, shortlist.text
        watches = get("candidates/watches")["watches"]
        assert watches
        if scenario == "loaded":
            open_entries = []
            peak = 0
            for index, watch in enumerate(watches[:10], 1):
                broker.symbol_index = int(watch["instrument_id"].removeprefix("XNSE:TEST"))
                broker.price_paise = round(watch["trigger_price"] * 100)
                approved_watch = eventually(lambda: next(row for row in get("candidates/watches")["watches"]
                    if row["instrument_id"] == watch["instrument_id"]), lambda row: row["status"] != "WATCHING")
                if approved_watch["status"] == "EVALUATING":
                    approved_watch = eventually(lambda: next(row for row in get("candidates/watches")["watches"]
                        if row["instrument_id"] == watch["instrument_id"]), lambda row: row["status"] != "EVALUATING")
                assert approved_watch["status"] == "APPROVAL_CREATED", (index, approved_watch)
                approval_id = approved_watch["detail"]
                broker.timeout_next_entry = index == 4
                response = client.post(f"/india/live/approvals/{approval_id}/approve", headers=HEADERS, json=decision)
                assert response.status_code == 200, response.text
                submission = response.json()["order_submission"]
                if index == 4:
                    assert submission["reason"] == "RECONCILIATION_REQUIRED"
                    client.post("/india/live/orders/reconcile-unknown", headers=HEADERS).raise_for_status()
                    order_id = next(row["broker_order_id"] for row in get("execution-history")["orders"]
                                    if row["approval_id"] == approval_id)
                else:
                    assert submission["submitted"], response.text
                    order_id = submission["order"]["broker_order_id"]
                order = broker.orders[order_id]
                qty, price = order["quantity"], float(order["price"])
                broker.fill(order_id, 1, price, 0.10)
                eventually(lambda: get("execution-history")["exit_orders"], lambda rows: any(
                    row["episode_id"] == approval_id and row["quantity"] == 1 and row["broker_order_id"] for row in rows))
                broker.fill(order_id, qty - 1, price, 0.20)
                stops = eventually(lambda: [row for row in get("execution-history")["exit_orders"]
                    if row["episode_id"] == approval_id and row["broker_order_id"]],
                    lambda rows: sum(row["quantity"] for row in rows) == qty)
                open_entries.append((approval_id, stops))
                peak = max(peak, len(open_entries))
                if len(open_entries) == 3:
                    for position_index, (owned_id, exits) in enumerate(open_entries):
                        reconciled = client.post("/india/live/reconciliation/run", headers=HEADERS)
                        assert reconciled.json()["status"] == "MATCHED", reconciled.text
                        if index in {3, 6} and position_index == 2:
                            episode = next(row for row in get("execution-history")["episodes"]
                                           if row["episode_id"] == owned_id)
                            broker.fill_next_limit_sell = True
                            broker.symbol_index = int(episode["instrument_id"].removeprefix("XNSE:TEST"))
                            broker.price_paise = round(float(episode["target_price"] if index == 3
                                                             else episode["average_entry_price"]) * 100)
                            eventually(lambda: ctx.india_live_executor.broker.stream_quote(episode["instrument_id"]),
                                       lambda quote: quote is not None and round(quote.last_price * 100) == broker.price_paise)
                            if index == 6:
                                emergency = client.post("/india/live/control/emergency-exit", headers=HEADERS, json=decision)
                                emergency.raise_for_status()
                                assert emergency.json()["unresolved_exposure"] == [], (
                                    emergency.text, [row["detail"] for row in get("execution-history")["exit_coordination"]
                                                     if row["episode_id"] == owned_id])
                        else:
                            for stop in exits:
                                broker.fill(stop["broker_order_id"], stop["quantity"], float(stop["limit_price"]), 0.15)
                        eventually(lambda: (index, position_index, next((row["status"] for row in
                            get("execution-history")["episodes"] if row["episode_id"] == owned_id), None),
                            [row["detail"] for row in get("execution-history")["exit_coordination"]
                             if row["episode_id"] == owned_id]), lambda result: result[2] == "CLOSED")
                    open_entries.clear()
                status = client.post("/india/live/reconciliation/run", headers=HEADERS)
                assert status.json()["status"] == "MATCHED", status.text
                if get("readiness")["entries_paused"]:
                    eventually(lambda: get("readiness"), lambda status: status["ready"]
                               or status["blockers"] == ["persisted India live entries are paused"])
                    resume().raise_for_status()
            assert peak == 3
            assert len(open_entries) == 1
            for _ in range(13):
                assert advance_monitor(15)["status"] == "HEALTHY"
            broker.fill_next_limit_sell = True
            flatten_cycle = advance_monitor(6)
            eventually(lambda: (flatten_cycle.get("error"), get("execution-history")["summary"],
                                [row["detail"] for row in get("execution-history")["exit_coordination"]
                                 if row["episode_id"] == open_entries[0][0]]),
                       lambda result: result[1]["closed_episodes"] == 10)
            assert any(row["role"] == "END_OF_DAY" for row in get("execution-history")["exit_orders"])
            assert advance_monitor(9)["status"] == "HEALTHY"
            assert advance_monitor(15)["status"] == "HEALTHY"
            history = get("execution-history")
            assert history["summary"]["closed_episodes"] == 10
            assert len(history["orders"]) == 10 == sum(row["transaction_type"] == "BUY" for row in broker.orders.values())
            assert {"TARGET", "EMERGENCY", "END_OF_DAY"} <= {row["role"] for row in history["exit_orders"]}
            assert any(row["realized_net_pnl"] > 0 for row in history["episodes"])
            assert any(row["realized_net_pnl"] < 0 for row in history["episodes"])
            assert (moment[0] - session_start).total_seconds() == 375 * 60
            budget = ctx.india_live_executor.broker.request_budget_status()
            dispatches = [at for _, _, at in broker.dispatches]
            peak_rate = max(sum(start <= at < start + 1 for at in dispatches) for start in dispatches)
            assert peak_rate <= 10
            assert budget["tracked_rest_requests"] == sum(counters.values())
            assert (budget["budget"], budget["nonessential_limit"], budget["reserve_percent"]) == (50_000, 40_000, 20)
            grouped_dispatches = {}
            for method, path, at in broker.dispatches:
                endpoint = "/orders/{id}" if method == "GET" and path.startswith("/orders/") else path
                if method == "DELETE" and path.startswith("/orders/regular/"):
                    endpoint = "/orders/regular/{id}"
                grouped_dispatches.setdefault(f"{method} {endpoint}", []).append(at)
            print(json.dumps({"scenario": "ten_entry_session", "minutes": 375, "peak_positions": peak,
                              "requests": budget["tracked_rest_requests"], "essential": budget["essential_requests"],
                              "peak_per_second": peak_rate,
                              "endpoints": {endpoint: {"requests": len(times), "peak_per_second": max(
                                  sum(start <= at < start + 1 for at in times) for start in times)}
                                  for endpoint, times in grouped_dispatches.items()}}))

            def verify_next_session():
                order_ids = set(broker.orders)
                moment[0] = (moment[0] + timedelta(days=1)).replace(hour=6, minute=15)
                _, next_session = factory(**settings)
                with TestClient(next_session) as reopened:
                    report = eventually(lambda: reopened.get("/india/live/execution-history", headers=HEADERS).json(),
                        lambda rows: (rows["reconciliation"] or {}).get("checked_at", "")[:10]
                        == moment[0].date().isoformat())
                    assert report["reconciliation"]["status"] == "MATCHED", report["reconciliation"]
                    assert report["summary"]["closed_episodes"] == 10
                    assert set(broker.orders) == order_ids

            request.addfinalizer(verify_next_session)
            return
        broker.symbol_index = int(watches[0]["instrument_id"].removeprefix("XNSE:TEST"))
        broker.price_paise = round(watches[0]["trigger_price"] * 100)
        rejections = {"default-economics": "EXPECTED_NET_PROFIT_AFTER_CHARGES_NOT_POSITIVE",
                      "risk-rejected": "RISK_REJECTED"}
        if scenario in rejections:
            eventually(lambda: get("candidates/watches")["watches"],
                       lambda rows: any(row["detail"] == rejections[scenario] for row in rows))
            assert get("approvals")["approvals"] == []
            assert broker.orders == {}
            return
        progress = eventually(lambda: (get("approvals")["approvals"],
                                       get("candidates/watches")["watches"]),
                              lambda state: bool(state[0]), seconds=6)
        approvals = progress[0]
        assert len(approvals) == 1
        broker.timeout_next_entry = scenario == "ambiguous"
        response = client.post(f"/india/live/approvals/{approvals[0]['approval_id']}/approve",
                               headers=HEADERS, json=decision)
        assert response.status_code == 200, response.text
        entry = next(row for row in broker.orders.values() if row["transaction_type"] == "BUY")
        if scenario == "ambiguous":
            assert response.json()["order_submission"]["reason"] == "RECONCILIATION_REQUIRED"
            moment[0] += timedelta(minutes=15)
            recovered = eventually(lambda: get("execution-history"), lambda rows:
                                   rows["orders"][0]["status"] == "ACCEPTED")
            assert recovered["orders"][0]["broker_order_id"] == entry["order_id"]
            assert counters["POST", "/orders/regular"] == 1
        if scenario in {"day-confirmed", "day-missing"}:
            order_id = entry["order_id"]
            with broker.lock:
                broker.hide_prior_day_book = True
                if scenario == "day-confirmed":
                    broker.update(entry, status="CANCELLED")
                else:
                    broker.missing_history.add(order_id)
                moment[0] += timedelta(days=1)
            report = eventually(lambda: get("execution-history"), lambda rows:
                                (rows["reconciliation"] or {}).get("checked_at", "")[:10]
                                == moment[0].date().isoformat())
            if scenario == "day-confirmed":
                assert report["orders"][0]["status"] == "CANCELLED"
                assert report["reconciliation"]["status"] == "MATCHED"
            else:
                assert report["orders"][0]["status"] == "ACCEPTED"
                assert "PRIOR_DAY_ENTRY_REQUIRES_OPERATOR_RECONCILIATION" in report["reconciliation"]["detail"]
                assert get("readiness")["entries_paused"]
                order = report["orders"][0]
                review_url = f"/india/live/orders/{order['client_order_id']}/reconcile-prior-day"
                evidence = {**decision, "broker_order_id": order_id, "broker_tag": entry["tag"],
                            "instrument_id": order["instrument_id"], "session_date": "2026-11-26",
                            "quantity": entry["quantity"], "filled_quantity": 0, "status": "CANCELLED",
                            "side": "BUY", "product": "CNC", "validity": "DAY",
                            "order_export_sha256": "1" * 64, "trade_export_sha256": "2" * 64,
                            "contract_note_sha256": "3" * 64, "ownership_evidence_sha256": "4" * 64}
                assert client.post(review_url, json=evidence).status_code in {401, 403}
                missing = {key: value for key, value in evidence.items() if key != "contract_note_sha256"}
                assert client.post(review_url, headers=HEADERS, json=missing).status_code == 422
                conflicting = {**evidence, "broker_tag": "c" + "a" * 19}
                assert client.post(review_url, headers=HEADERS, json=conflicting).status_code == 409
                assert get("execution-history")["orders"][0]["status"] == "ACCEPTED"
                staged = client.post(review_url, headers=HEADERS, json=evidence)
                assert staged.status_code == 200, staged.text
                assert staged.json()["fresh_reconciliation_required"]
                assert client.post(review_url, headers=HEADERS, json=evidence).status_code == 409
                recovered = get("execution-history")
                assert recovered["orders"][0]["status"] == "CANCELLED"
                assert recovered["prior_day_reviews"][0]["details"] == evidence
                assert get("readiness")["entries_paused"]
            assert len(broker.orders) == 1 and not any(method == "DELETE" for method, _ in counters)
            return
        quantity, price = entry["quantity"], float(entry["price"])
        def orders(side, order_type):
            with broker.lock:
                return [dict(row) for row in broker.orders.values()
                        if row["transaction_type"] == side and row["order_type"] == order_type]

        broker.fill(entry["order_id"], 1, price, 0.25)
        eventually(lambda: orders("SELL", "SL"), lambda rows: sum(row["quantity"] for row in rows) == 1)
        if scenario == "overnight-partial":
            quantity = 1
        else:
            broker.fill(entry["order_id"], quantity - 1, price, 1.00)
        stops = eventually(lambda: orders("SELL", "SL"),
                           lambda rows: sum(row["quantity"] for row in rows) == quantity)
        assert len(stops) == (1 if scenario == "overnight-partial" else 2)
        existing_orders = set(broker.orders)
    if scenario.startswith("overnight-"):
        moment[0] += timedelta(days=1)
        settled = scenario != "overnight-unverified"
        if settled:
            with broker.lock:
                for stop in stops:
                    broker.orders[stop["order_id"]]["status"] = "CANCELLED"
                    broker.missing_history.add(stop["order_id"])
                if scenario == "overnight-partial":
                    entry["status"] = "CANCELLED"
                    broker.missing_history.add(entry["order_id"])
                broker.settled_holdings = [{"tradingsymbol": entry["tradingsymbol"], "exchange": "NSE", "product": "CNC",
                    "instrument_token": 257 + int(entry["tradingsymbol"].removeprefix("TEST")) * 256,
                    "quantity": quantity, "realised_quantity": quantity, "average_price": price,
                    "authorised_quantity": quantity, "authorised_date": moment[0].isoformat(), "discrepancy": False,
                    "t1_quantity": 0, "used_quantity": 0, "collateral_quantity": 0, "short_quantity": 0}]
        _, reopened = factory(**settings)
        with TestClient(reopened) as client:
            if settled:
                client.post("/india/live/reconciliation/run", headers=HEADERS).raise_for_status()
            exposure = eventually(lambda: get("execution-history"), lambda rows:
                                  (rows["reconciliation"] or {}).get("status") == "FAILED")
            assert "PRIOR_SESSION_OWNERSHIP_REQUIRES_OPERATOR_RECONCILIATION" in exposure["reconciliation"]["detail"]
            episode = exposure["episodes"][0]
            evidence = {**decision, "broker_order_id": entry["order_id"], "broker_tag": entry["tag"],
                        "remaining_quantity": quantity,
                        "entry_trade_ids": [row["trade_id"] for row in broker.trades], "exit_trade_ids": [],
                        "order_export_sha256": "1" * 64, "trade_export_sha256": "2" * 64,
                        "contract_note_sha256": "3" * 64, "ownership_evidence_sha256": "4" * 64}
            if settled:
                evidence["broker_account_sha256"] = sha256(b"OFFLINE").hexdigest()
                archive = [*stops, entry] if scenario == "overnight-partial" else stops
                evidence["archived_terminal_orders"] = [{"broker_order_id": row["order_id"], "broker_tag": row["tag"],
                    "status": "CANCELLED", "filled_quantity": row["filled_quantity"]} for row in archive]
            review_url = f"/india/live/episodes/{episode['episode_id']}/review-prior-session"
            assert client.post(review_url, headers=HEADERS,
                               json={**evidence, "entry_trade_ids": ["unrelated"]}).status_code == 409
            review = client.post(review_url, headers=HEADERS, json=evidence)
            assert review.status_code == 200, review.text
            assert review.json()["status"] == "OPERATOR_RECOVERY_REQUIRED"
            assert client.post(review_url, headers=HEADERS, json=evidence).status_code == 409
            assert get("execution-history")["prior_day_reviews"][0]["details"] == evidence
            if settled:
                path = f"/india/live/episodes/{episode['episode_id']}/restore-prior-session-protection"
                broker.price_paise = round(price * 100)
                broker.settled_holdings[0]["authorised_quantity"] = 0
                assert client.post(path, headers=HEADERS, json=decision).status_code == 409
                broker.settled_holdings[0]["authorised_quantity"] = quantity
                rejected = scenario == "overnight-rejected"
                broker.reject_next_stop = rejected
                result = client.post(path, headers=HEADERS, json=decision)
                assert result.status_code == 200, result.text
                assert result.json()["status"] == ("OPERATOR_RECOVERY_REQUIRED" if rejected else "PROTECTION_SUBMITTED")
                assert result.json()["order"]["quantity"] == quantity
                assert client.post(path, headers=HEADERS, json=decision).status_code == 409
                assert len(set(broker.orders) - existing_orders) == (0 if rejected else 1)
                assert get("readiness")["entries_paused"]
                recovery_ids = set(broker.orders)

                def verify_restoration_restart():
                    _, restored = factory(**settings)
                    with TestClient(restored) as restarted:
                        duplicate = restarted.post(path, headers=HEADERS, json=decision)
                        assert duplicate.status_code == 409, duplicate.text
                        assert duplicate.json()["detail"] == "PRIOR_SESSION_PROTECTION_ATTEMPT_ALREADY_RECORDED"
                        assert set(broker.orders) == recovery_ids

                request.addfinalizer(verify_restoration_restart)
                return
            emergency = client.post("/india/live/control/emergency-exit", json=decision, headers=HEADERS)
            assert emergency.status_code == 200, emergency.text
            assert len(emergency.json()["unresolved_exposure"]) == 1
            assert get("readiness")["entries_paused"]
            assert get("execution-history")["episodes"][0]["remaining_quantity"] == quantity
            assert set(broker.orders) == existing_orders
            assert all(method == "GET" or method == "POST" for method, _ in counters)
        return
    _, reopened = factory(**settings)
    with TestClient(reopened) as client:
        exposure = eventually(lambda: get("execution-history"),
                              lambda rows: (rows["reconciliation"] or {}).get("status") == "MATCHED")
        assert exposure["episodes"][0]["remaining_quantity"] == quantity
        assert set(broker.orders) == existing_orders
        if scenario == "stop-gap":
            stop = stops[0]
            revised_price = round(float(stop["price"]) - 0.05, 2)
            broker.price_paise = round(revised_price * 100)
            with broker.lock:
                broker.update(broker.orders[stop["order_id"]], status="OPEN")
            endpoint = f"/orders/regular/{stop['order_id']}"
            eventually(lambda: counters["PUT", endpoint])
            assert float(broker.orders[stop["order_id"]]["price"]) == revised_price
            assert broker.orders[stop["order_id"]]["quantity"] == stop["quantity"]
            eventually(lambda: get("readiness")["entries_paused"])
            assert counters["PUT", endpoint] == 1
            assert set(broker.orders) == existing_orders
            return
        if scenario == "flatten-unfilled":
            moment[0] = moment[0].replace(hour=9, minute=36)
            recovered = eventually(lambda: get("execution-history"), lambda rows:
                                  any(order["role"] == "END_OF_DAY" and order["status"] == "CANCELLED"
                                      for order in rows["exit_orders"])
                                  and any(order["role"] == "PROTECTIVE_STOP" and order["status"] == "ACTIVE"
                                          and order["quantity"] == quantity for order in rows["exit_orders"]))
            assert recovered["episodes"][0]["remaining_quantity"] == quantity
            assert len(orders("SELL", "LIMIT")) == 1
            assert len(orders("SELL", "SL")) == 3
            assert get("readiness")["entries_paused"]
            return
        if profitable or scenario == "target-timeout":
            episode = get("execution-history")["episodes"][0]
            broker.price_paise = round(float(episode["target_price"]) * 100)
            exits = eventually(lambda: orders("SELL", "LIMIT"))
            assert len(exits) == 1 and exits[0]["quantity"] == quantity
            assert all(row["status"] == "CANCELLED" for row in orders("SELL", "SL"))
            exit_price = float(exits[0]["price"])
            broker.fill(exits[0]["order_id"], 1, exit_price, 0.25)
            eventually(lambda: get("execution-history"), lambda rows: len(rows["fills"]) == 3)
            if scenario == "target-timeout":
                broker.price_paise = round(price * 100)
                moment[0] += timedelta(seconds=61)
                recovered = eventually(lambda: get("execution-history"), lambda rows:
                                      any(order["role"] == "TARGET" and order["status"] == "CANCELLED"
                                          for order in rows["exit_orders"])
                                      and any(order["role"] == "PROTECTIVE_STOP" and order["status"] == "ACTIVE"
                                              and order["quantity"] == quantity - 1 for order in rows["exit_orders"]))
                assert recovered["episodes"][0]["remaining_quantity"] == quantity - 1
                assert len(orders("SELL", "LIMIT")) == 1
                return
            broker.fill(exits[0]["order_id"], quantity - 1, exit_price, 1.50)
        elif scenario in {"flatten", "emergency"}:
            broker.fill_next_limit_sell = True
            if scenario == "flatten":
                broker.inject_flatten_snapshot_drift = True
                broker.price_paise = 10_150
                moment[0] = moment[0].replace(hour=9, minute=36)
            else:
                emergency = client.post("/india/live/control/emergency-exit", json=decision, headers=HEADERS)
                assert emergency.status_code == 200, emergency.text
                assert emergency.json()["unresolved_exposure"] == []
            exits = eventually(lambda: orders("SELL", "LIMIT"))
            assert len(exits) == 1 and exits[0]["quantity"] == quantity
            assert all(row["status"] == "CANCELLED" for row in orders("SELL", "SL"))
            exit_price = float(exits[0]["price"])
        else:
            exit_price = float(stops[0]["price"])
            assert all(float(stop["price"]) == exit_price for stop in stops)
            for stop, charges in zip(stops, (0.25, 1.50), strict=True):
                broker.fill(stop["order_id"], stop["quantity"], exit_price, charges)
        history = eventually(lambda: get("execution-history"),
                             lambda rows: rows["summary"]["closed_episodes"] == 1)
        assert len(history["fills"]) == (3 if scenario in {"flatten", "emergency"} else 4)
        if scenario == "flatten":
            assert any(order["role"] == "END_OF_DAY" for order in history["exit_orders"])
            assert any(event["action"] == "EOD_REVALIDATION_ATTEMPTED" for event in history["monitor_events"])
        assert all(fill["charges_status"] == "ACTUAL" for fill in history["fills"])
        assert sum(fill["charges"] for fill in history["fills"]) == 3
        gross = (exit_price - price) * quantity
        assert (gross > 0) is profitable
        assert history["summary"]["realized_net_pnl"] == pytest.approx(gross - 3)
        assert len(broker.orders) == (3 if scenario in {"stop", "ambiguous", "restricted"}
                                      else 5 if scenario == "flatten" else 4)
        if scenario == "restricted":
            assert history["pilot_limits"]["max_concurrent_positions"] == 1
            assert history["pilot_limits"]["max_trades_per_day"] == 1
            assert history["pilot_usage"]["trades_today"] == 1
            another = next(row for row in watches if row["instrument_id"] != f"XNSE:{entry['tradingsymbol']}")
            broker.symbol_index = int(another["instrument_id"].removeprefix("XNSE:TEST"))
            broker.price_paise = round(another["trigger_price"] * 100)
            eventually(lambda: get("candidates/watches")["watches"], lambda rows: any(
                row["instrument_id"] == another["instrument_id"] and row["status"] == "REJECTED" for row in rows))
        assert len(get("approvals")["approvals"]) == 1
        original_orders = set(broker.orders)
    restarted_ctx, restarted = factory(**settings)
    with TestClient(restarted) as client:
        recovered = eventually(lambda: get("execution-history"),
                               lambda rows: (rows["reconciliation"] or {}).get("status") == "MATCHED")
        assert recovered["summary"] == history["summary"]
        assert set(broker.orders) == original_orders
        budget = restarted_ctx.india_live_executor.broker.request_budget_status()
        assert budget["tracked_rest_requests"] == sum(counters.values())
        assert budget["budget"] == 50_000 and budget["reserve_percent"] == 20
    print(json.dumps({"scenario": scenario, "quantity": quantity, "entry": price,
                      "exit": exit_price, "gross": gross, "net": gross - 3,
                      "charges": 3, "orders": len(original_orders),
                      "requests": sum(counters.values()), "essential_requests": budget["essential_requests"]}))


@pytest.mark.parametrize("breakout", [True, False])
def test_india_factory_registers_strategy_watches_or_no_trade_while_paused(india_factory, breakout):
    factory, _, counters, _ = india_factory
    ctx, app = factory(breakout=breakout, start_schedule=True)
    with TestClient(app) as client:
        response = client.post("/india/live/candidates/shortlist", headers=HEADERS)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["payload"]["shortlist"]["status"] == "RESEARCH_COMPLETE", data["payload"]["shortlist"].get("reason")
        assert 0 < len(data["payload"]["shortlist"]["candidates"]) <= 25
        watches = client.get("/india/live/candidates/watches", headers=HEADERS).json()["watches"]
        assert bool(watches) is breakout, data["watch_results"]
        for row in watches:
            candidate = ctx.store.signal_generations.latest_for_candidate(row["run_id"], row["instrument_id"])
            assert row["trigger_price"] == candidate["payload"]["provenance"]["strategy_inputs"]["entry_price"]
        assert client.get("/india/live/approvals", headers=HEADERS).json()["approvals"] == []
        assert client.get("/india/live/readiness", headers=HEADERS).json()["entries_paused"] is True
        same_bucket = client.post("/india/live/candidates/shortlist", headers=HEADERS)
        assert same_bucket.json()["run_id"] == data["run_id"]
        assert ctx.india_candidate_watch._research_interval == 900
        assert counters["GET", "/user/profile"] == 1
        assert ctx.india_live_executor.broker.request_budget_status()["nonessential_limit"] == 40_000


@pytest.mark.parametrize("reviewed_sectors", [False, True])
def test_india_factory_preserves_automatic_watches_after_restart(india_factory, reviewed_sectors):
    factory, _, counters, _ = india_factory
    _, app = factory(breakout=True, reviewed_sectors=reviewed_sectors)
    with TestClient(app) as client:
        response = client.post("/india/live/candidates/shortlist", headers=HEADERS)
        assert response.status_code == 200, response.text
        run_id = response.json()["run_id"]
        before = client.get("/india/live/candidates/watches", headers=HEADERS).json()["watches"]
        instrument = before[0]["instrument_id"]
        signal = client.post(f"/research/autonomous/{run_id}/candidates/{instrument}/signal",
            json={"evaluation_as_of": response.json()["as_of"]}, headers=HEADERS)
        assert signal.json()["signal_type"] == "BUY", signal.text
        risk = client.post(f"/research/autonomous/{run_id}/candidates/{instrument}/risk",
            json={}, headers=HEADERS)
        assert risk.status_code == 200, risk.text
        if reviewed_sectors:
            assert risk.json()["status"] == "RISK_APPROVED", risk.text
        else:
            assert risk.json()["status"] == "RISK_REJECTED", risk.text
            assert "SECTOR_UNKNOWN" in risk.json()["reason"]
        assert client.get("/india/live/approvals", headers=HEADERS).json()["approvals"] == []

    _, restarted = factory(breakout=True)
    with TestClient(restarted) as client:
        after = client.get("/india/live/candidates/watches", headers=HEADERS).json()["watches"]
        assert after == before
        assert client.get("/india/live/approvals", headers=HEADERS).json()["approvals"] == []
        assert client.get("/india/live/readiness", headers=HEADERS).json()["entries_paused"]
    assert counters["GET", "/user/profile"] == 2


def test_india_factory_measures_full_paused_session_using_900_second_worker(india_factory):
    from time import sleep

    factory, moment, counters, request_times = india_factory
    moment[0] = datetime(2026, 11, 26, 3, 45, tzinfo=timezone.utc)
    ctx, app = factory(breakout=False)
    with TestClient(app):
        broker = ctx.india_live_executor.broker
        assert ctx.india_live_monitor.reconciliation_interval_seconds == 900
        for _ in range(25):
            deadline = monotonic() + 5
            while True:
                if broker.stream_quote("XNSE:TEST00") is not None:
                    status = ctx.india_live_monitor.run_once()
                    if status["status"] != "BUSY":
                        break
                assert monotonic() <= deadline
                sleep(0.02)
            assert status["status"] == "HEALTHY", status
            # Advance the synthetic clock and deliver its fresh quote together,
            # so a discontinuous test clock does not simulate a feed outage.
            with ctx.india_live_monitor._flight:
                moment[0] += timedelta(minutes=15)
                deadline = monotonic() + 5
                while broker.stream_quote("XNSE:TEST00") is None:
                    assert monotonic() <= deadline
                    sleep(0.02)
        assert broker.request_budget_status()["tracked_rest_requests"] == sum(counters.values())
        assert counters["GET", "/orders"] == 25
        assert sum(counters.values()) == 126
        peak = max(sum(at <= later < at + 1 for later in request_times) for at in request_times)
        assert peak <= 10
        print(json.dumps({"mode": "paused_factory", "minutes": 375, "requests": sum(counters.values()),
                          "protection_requests": 0, "peak_requests_in_one_second": peak,
                          "by_endpoint": {url: n for (_, url), n in sorted(counters.items())}}))
