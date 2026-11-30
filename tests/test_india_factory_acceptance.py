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
            execution_target=None):
        kwargs = dict(env, INDIA_RESEARCH_INTERVAL_SECONDS="900" if start_schedule else "0")
        if broker is not None:
            kwargs.update(LIVE_TRADING_ENABLED="true", INDIA_LIVE_ENTRIES_PAUSED="false",
                          KITE_STATIC_IP_VERIFIED="true", INDIA_LIVE_TARGET_TIMEOUT_SECONDS="60")
            monkeypatch.setattr(kite_client, "build_opener", lambda *_: broker)
            monkeypatch.setattr(socket_module, "connect", lambda *_args, **_kwargs: broker.socket(Socket))
        if reviewed_sectors:
            kwargs["INSTRUMENT_MASTER_FILE"], _ = fixture_text("sectors.json", json.dumps([
                {"symbol": symbol, "market": "IN", "mic": "XNSE", "asset_class": "EQUITY",
                 "tick_size": 0.05, "lot_size": 1, "sector": "Technology"}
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

    def socket(self, base):
        broker = self

        class Socket(base):
            async def __anext__(self):
                with broker.lock:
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
        return {"net": list(positions.values())}

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        assert url.hostname == "api.kite.trade"
        path, method = url.path, request.method
        with self.lock:
            self.counters[method, path] += 1
            if method == "GET":
                if path.startswith("/orders/"):
                    data = [self.orders[path.rsplit("/", 1)[-1]]]
                else:
                    data = {"/user/profile": lambda: {"user_id": "OFFLINE"},
                            "/user/margins/equity": lambda: {"available": {"cash": 20000}, "net": 20000},
                            "/portfolio/positions": self.positions,
                            "/portfolio/holdings": list, "/orders": lambda: list(self.orders.values()),
                            "/trades": lambda: self.trades}[path]()
            elif method == "POST":
                assert path == "/orders/regular"
                form = {key: values[0] for key, values in parse_qs(request.data.decode()).items()}
                assert form["product"] == "CNC" and form["validity"] == "DAY"
                assert not any(row["tag"] == form["tag"] for row in self.orders.values())
                order_id = f"{len(self.orders) + 1:06d}"
                row = {**form, "order_id": order_id, "quantity": int(form["quantity"]),
                       "average_price": 0, "filled_quantity": 0, "order_timestamp": self.clock().isoformat()}
                self.orders[order_id] = row
                self.update(row, status="TRIGGER PENDING" if form["order_type"] == "SL" else "OPEN")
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


@pytest.mark.parametrize("scenario", ["stop", "target", "flatten", "default-economics", "risk-rejected"])
def test_india_execution_factory_manual_entry_and_stop(india_factory, monkeypatch, scenario):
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
    broker = OfflineBroker(lambda: moment[0], counters)
    profitable = scenario == "target"
    settings = {"breakout": True, "reviewed_sectors": scenario != "risk-rejected", "broker": broker,
                "execution_target": None if scenario == "default-economics" else 0.02}
    _, app = factory(**settings)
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
        assert "production cross-session ownership recovery is unavailable" in blocked.json()["detail"]
        # Simulate the outstanding production release attestations only. All
        # operational gates and the real authenticated resume remain active.
        monkeypatch.setattr(import_module("stockmarket.api.app"), "INDIA_PRODUCTION_RELEASE_BLOCKERS", ())
        eventually(lambda: get("readiness"), lambda status: status["blockers"] == [
            "persisted India live entries are paused"] or status["ready"])
        response = resume()
        assert response.status_code == 200, response.text
        shortlist = client.post("/india/live/candidates/shortlist", headers=HEADERS)
        assert shortlist.status_code == 200, shortlist.text
        watches = get("candidates/watches")["watches"]
        assert watches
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
        response = client.post(f"/india/live/approvals/{approvals[0]['approval_id']}/approve",
                               headers=HEADERS, json=decision)
        assert response.status_code == 200, response.text
        entry = next(row for row in broker.orders.values() if row["transaction_type"] == "BUY")
        quantity, price = entry["quantity"], float(entry["price"])
        def orders(side, order_type):
            with broker.lock:
                return [dict(row) for row in broker.orders.values()
                        if row["transaction_type"] == side and row["order_type"] == order_type]

        broker.fill(entry["order_id"], 1, price, 0.25)
        eventually(lambda: orders("SELL", "SL"), lambda rows: sum(row["quantity"] for row in rows) == 1)
        broker.fill(entry["order_id"], quantity - 1, price, 1.00)
        stops = eventually(lambda: orders("SELL", "SL"),
                           lambda rows: sum(row["quantity"] for row in rows) == quantity)
        assert len(stops) == 2
        existing_orders = set(broker.orders)
    _, reopened = factory(**settings)
    with TestClient(reopened) as client:
        exposure = eventually(lambda: get("execution-history"),
                              lambda rows: (rows["reconciliation"] or {}).get("status") == "MATCHED")
        assert exposure["episodes"][0]["remaining_quantity"] == quantity
        assert set(broker.orders) == existing_orders
        if profitable:
            episode = get("execution-history")["episodes"][0]
            broker.price_paise = round(float(episode["target_price"]) * 100)
            exits = eventually(lambda: orders("SELL", "LIMIT"))
            assert len(exits) == 1 and exits[0]["quantity"] == quantity
            assert all(row["status"] == "CANCELLED" for row in orders("SELL", "SL"))
            exit_price = float(exits[0]["price"])
            broker.fill(exits[0]["order_id"], 1, exit_price, 0.25)
            eventually(lambda: get("execution-history"), lambda rows: len(rows["fills"]) == 3)
            broker.fill(exits[0]["order_id"], quantity - 1, exit_price, 1.50)
        elif scenario == "flatten":
            broker.fill_next_limit_sell = True
            broker.price_paise = 10_150
            moment[0] = moment[0].replace(hour=9, minute=36)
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
        assert len(history["fills"]) == (3 if scenario == "flatten" else 4)
        if scenario == "flatten":
            assert any(order["role"] == "END_OF_DAY" for order in history["exit_orders"])
        assert all(fill["charges_status"] == "ACTUAL" for fill in history["fills"])
        assert sum(fill["charges"] for fill in history["fills"]) == 3
        gross = (exit_price - price) * quantity
        assert (gross > 0) is profitable
        assert history["summary"]["realized_net_pnl"] == pytest.approx(gross - 3)
        assert len(broker.orders) == (3 if scenario == "stop" else 4)
        assert len(get("approvals")["approvals"]) == 1
        original_orders = set(broker.orders)
    _, restarted = factory(**settings)
    with TestClient(restarted) as client:
        recovered = eventually(lambda: get("execution-history"),
                               lambda rows: (rows["reconciliation"] or {}).get("status") == "MATCHED")
        assert recovered["summary"] == history["summary"]
        assert set(broker.orders) == original_orders
    print(json.dumps({"scenario": scenario, "quantity": quantity, "entry": price,
                      "exit": exit_price, "gross": gross, "net": gross - 3,
                      "charges": 3, "orders": len(original_orders),
                      "requests": sum(counters.values())}))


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
