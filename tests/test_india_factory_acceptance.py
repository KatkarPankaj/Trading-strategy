"""India factory acceptance using fake market, AI, HTTP and WebSocket transports."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import struct
from time import monotonic
from urllib.parse import urlsplit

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
                struct.pack_into(">ii", packet, 0, 257 + index * 256, 10_250)
                struct.pack_into(">I", packet, 60, int(moment[0].timestamp()))
                packets.append(struct.pack(">H", len(packet)) + packet)
            return struct.pack(">H", len(packets)) + b"".join(packets)

        async def close(self):
            self.finished = True

    monkeypatch.setattr(kite_client, "build_opener", lambda *_: Transport())
    monkeypatch.setattr(socket_module, "connect", lambda *_args, **_kwargs: Socket())

    contexts = []

    def app(*, breakout, start_schedule=False, reviewed_sectors=False):
        kwargs = dict(env, INDIA_RESEARCH_INTERVAL_SECONDS="900" if start_schedule else "0")
        if reviewed_sectors:
            kwargs["INSTRUMENT_MASTER_FILE"], _ = fixture_text("sectors.json", json.dumps([
                {"symbol": symbol, "market": "IN", "mic": "XNSE", "asset_class": "EQUITY",
                 "tick_size": 0.05, "lot_size": 1, "sector": "Technology"}
                for symbol in instruments]))
        data = IndiaData(lambda: moment[0], breakout=breakout)
        ctx = build_context(load_settings(kwargs), kwargs, clock=lambda: moment[0],
            research_analyst=AIAnalyst(AdvisoryAI(), clock=lambda: moment[0], max_input_chars=32768),
            market_data_provider=data,
            research_sessions=default_research_sessions(default_markets()),
            market_stats=lambda _: {"average_daily_traded_value": 100_000_000.0,
                                    "expected_slippage_bps": 5.0, "correlated_exposure": 0.0})
        contexts.append(ctx)
        return ctx, create_app(ctx)

    yield app, moment, counters, request_times
    for ctx in contexts:
        ctx.store.db.close()


HEADERS = {"Authorization": "Bearer fixture-token"}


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
