"""US AI-led composition using deterministic Twelve Data and public-plan fixtures."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path

import pandas as pd
import pytest

from stockmarket.api.bootstrap import build_context
from stockmarket.api.app import create_app
from fastapi.testclient import TestClient
from stockmarket.core.data.alpaca import AlpacaProvider
from stockmarket.core.data.provider import Quote
from stockmarket.core.data.twelvedata import TwelveDataProvider
from stockmarket.core.data.upstox import UpstoxProvider
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass
from stockmarket.core.persistence import SQLiteDatabase, Store, migrate
from stockmarket.core.settings import load_settings

from test_paper_end_to_end import Clock, ControlledData, ENV, market_stats


@pytest.mark.parametrize(("direction", "exit_move", "reason"), [
    ("LONG", 6, "TAKE_PROFIT"), ("LONG", -5, "STOP_LOSS"),
    ("SHORT", -6, "TAKE_PROFIT"), ("SHORT", 5, "STOP_LOSS"),
    ("LONG", 6, "PARTIAL_THEN_TARGET"), ("LONG", 0, "BREAKEVEN_STOP"),
    ("LONG", 0, "TRAILING_STOP"), ("LONG", 0, "END_OF_DAY_FLATTEN"),
    ("LONG", 0, "PENDING_HALT"),
])
def test_us_iex_watch_waits_then_enters_and_books_protected_exit(tmp_path, direction, exit_move, reason):
    clock = Clock(datetime(2026, 10, 8, 16, 6, tzinfo=timezone.utc))
    data = ControlledData(clock)
    data.daily.index = pd.date_range(end="2026-10-07 00:00", periods=len(data.daily),
                                     freq="B", tz="America/New_York")
    index = pd.date_range("2026-10-08 09:30", periods=60, freq="5min", tz="America/New_York")
    close, volume = [100.] * len(index), [1000.] * len(index)
    sign = 1 if direction == "LONG" else -1
    close[33], volume[33] = 100. + sign * 1.5, 3000.
    # IEX extended hours can be intermittent. Session inputs must exclude these real gaps.
    premarket = pd.DatetimeIndex(["2026-10-08 08:05", "2026-10-08 09:15"], tz="America/New_York")
    data.intraday = pd.concat([data.frame(premarket, [100., 100.], [200., 200.]),
                               data.frame(index, close, volume)])
    markets = default_markets()
    item = markets.get("US").instrument("AAPL", mic="XNAS", asset_class=AssetClass.EQUITY,
                                        shortable=True, tick_size=.01, sector="Technology")
    iid = item.instrument_id

    class CandleFixture(AlpacaProvider):
        def get_ohlcv(self, instrument, interval, start, end):
            return data.get_ohlcv(instrument, interval, start, end)

    provider = CandleFixture({iid: item}, "fixture", "fixture", markets=markets, clock=clock)
    store = Store(SQLiteDatabase(str(tmp_path / "us-iex-test.db")))
    migrate(store.db)
    store.instruments.save(item)
    env = dict(ENV, DATA_PROVIDER="alpaca", US_REAL_MARKET_PAPER="true", US_AI_WATCH="true",
               AI_LED_PAPER="true", US_PAPER_MULTI_STRATEGY="true", PAPER_DISCOVERY_ENABLED="true",
               PAPER_EXPLORATORY_AUTO_ENTRIES="true", PAPER_AUTO_LOOP="true",
               PAPER_AUTO_LOOP_UNIVERSE="US_ALL", PAPER_SHORTLIST_PROVIDER="codex_subscription",
               MAX_OPEN_POSITIONS="1", MAX_TRADES_PER_DAY="2", MAX_ORDER_NOTIONAL="5000",
               PAPER_MONITOR_INTERVAL_SECONDS="60", US_PAPER_FALLBACK_TARGET_R="4")
    if reason == "PARTIAL_THEN_TARGET":
        env["US_PAPER_PARTIAL_PROFIT_FRACTION"] = ".5"
    ctx = build_context(load_settings(env), env, store=store, clock=clock, market_stats=market_stats,
                        market_data_provider=provider)
    assert ctx.live is None and ctx.monitoring_capacity is provider
    monitor = ctx.paper_loop.protective_monitor
    monitor.enable()
    monitor.recovery_complete = ctx.recovery.reconcile().clean
    asked = []

    def public_watch(symbols, at, **_):
        assert symbols == {"AAPL"}
        asked.append(at)
        if len(asked) > 1:
            return []
        return [{"symbol": "AAPL", "direction": direction, "ranking": 1, "strategy": "ai_plan",
                 "confidence": "medium", "reasoning": "Fixture catalyst", "decision": "WATCH",
                 "condition": "BREAKOUT", "target_pct": 3.,
                 "sources": [{"url": "https://example.com/news", "observed_at": at.isoformat()}],
                 "research_at": at.isoformat(), "expires_at": (at + timedelta(minutes=45)).isoformat()}]

    def tick_events(last):
        for offset in (1, 0):
            t = (clock.at - timedelta(seconds=offset)).isoformat()
            for event in (
                {"T": "q", "S": "AAPL", "bp": round(last - .01, 2), "ap": round(last + .01, 2),
                 "bs": 100, "as": 100, "t": t},
                {"T": "t", "S": "AAPL", "p": last, "t": t},
            ):
                provider._stream_event(event, {"AAPL"})

    ctx.autonomous_research.codex_shortlist = public_watch
    provider._stream_event({"T": "subscription", "quotes": ["AAPL"], "trades": ["AAPL"],
                            "bars": ["AAPL"]}, {"AAPL"})
    try:
        tick_events(100.)
        assert monitor.run_once()["status"] == "HEALTHY"
        clock.at += timedelta(minutes=1)
        tick_events(100.)
        assert monitor.run_once()["status"] == "HEALTHY"
        health = TestClient(create_app(ctx)).get("/health")
        assert health.status_code == 200
        assert health.json()["paper_decision_mode"] == "AI_LED"
        assert health.json()["monitoring_capacity"]["data_kind"] == "ACTUAL_MARKET_BID_ASK"
        assert ctx.paper_loop.tick()["action"] == "CYCLE"
        assert not store.fills.all()
        clock.at = clock.at.replace(minute=21)
        tick_events(100. + sign * 1.5)
        assert monitor.run_once()["status"] == "HEALTHY"
        if reason == "PENDING_HALT":
            ctx.recovery._broker.execution_book = lambda _: None
        tick = ctx.paper_loop.tick()
        orders = store.orders.all()
        cycle = ctx.autonomous_paper_trading.get_run(tick["run_id"]) if tick.get("run_id") else tick
        if reason == "PENDING_HALT":
            assert len(orders) == 1 and orders[0]["status"] == "ACCEPTED"
            ctx.gate.halt("TEST_HALT", "Isolated pending fill safety fixture")
            ctx.recovery._broker.execution_book = provider.execution_book
            protection = monitor.run_once()
            assert store.orders.all()[0]["status"] == "CANCELLED", protection
            assert not ctx.paper.order_manager.open_orders()
            assert not store.fills.all()
            return
        assert len(orders) == 1 and orders[0]["status"] == "FILLED", (orders, cycle)
        assert len(store.fills.all()) == 1
        assert ctx.paper_loop.tick()["action"] == "MONITOR"
        entry = ctx.paper_position_manager._entry_proposal(ctx.paper.portfolio.positions()[iid])
        fill = ctx.paper.portfolio.positions()[iid].average_entry_price
        stop = entry["proposal"]["stop_price"]
        risk = abs(fill - stop)
        if reason in {"BREAKEVEN_STOP", "TRAILING_STOP", "PARTIAL_THEN_TARGET"}:
            clock.at += timedelta(minutes=1)
            tick_events(round(fill + risk * (2.0 if reason == "TRAILING_STOP" else 1.25), 2))
            intermediate = monitor.run_once()["result"]["positions"][0]
            evaluation = store.position_exit_evaluations.latest_before(
                entry["client_order_id"], clock.at + timedelta(seconds=1))
            if reason == "PARTIAL_THEN_TARGET":
                assert intermediate["trigger_reason"] == "PARTIAL_TAKE_PROFIT"
                assert 0 < ctx.paper.portfolio.positions()[iid].quantity < orders[0]["quantity"]
            else:
                assert evaluation["profit_exit_policy"]["stop_mode"] == reason
        if reason == "TAKE_PROFIT":
            provider._connected = False
            assert monitor.run_once()["status"] == "FAILED"
            assert len(store.fills.all()) == 1
            provider._connected = True
        clock.at += timedelta(minutes=1)
        mark = 100. + exit_move
        if reason == "BREAKEVEN_STOP":
            mark = round(fill, 2)
        elif reason == "TRAILING_STOP":
            mark = round(fill + .6 * risk, 2)
        elif reason == "END_OF_DAY_FLATTEN":
            clock.at = clock.at.replace(hour=19, minute=50)
            mark = round(fill, 2)
        tick_events(mark)
        result = monitor.run_once()
        assert result["result"]["positions"][0]["trigger_reason"] == (
            "TAKE_PROFIT" if reason == "PARTIAL_THEN_TARGET" else reason)
        assert len(store.fills.all()) == (3 if reason == "PARTIAL_THEN_TARGET" else 2)
        assert ctx.recovery.reconcile().clean
        outcome = store.paper_outcomes.recent()[0]
        if reason in {"TAKE_PROFIT", "PARTIAL_THEN_TARGET", "TRAILING_STOP", "STOP_LOSS"}:
            assert (outcome["net_pnl"] > 0) == (reason != "STOP_LOSS")
        assert outcome["fees"] > 0
        assert outcome["market"] == "US" and outcome["currency"] == "USD"
    finally:
        ctx.market_data.close()
        ctx.market_watch.close()
        ctx.worker_lease.close()
        store.db.close()


@pytest.mark.parametrize(("code", "exit_price", "exit_reason"), [
    (market, price, reason) for market in ("IN", "US") for price, reason in [
    (98.0, "STOP_LOSS"), (107.0, "TAKE_PROFIT"), (101.5, "AI_PLAN_HOLDING_PERIOD_ELAPSED"),
    (101.5, "END_OF_DAY_FLATTEN"),
    (None, "MISSED_ENTRY"),
    ]
    ] + [("IN", 98.0, "DIRECT_STOP"), ("IN", 110.0, "DIRECT_TARGET"),
          ("IN", 110.0, "DIRECT_MARKET_TARGET"), ("IN", 102.0, "AI_DIRECT_SELL"),
          ("IN", 101.5, "DIRECT_FLATTEN"), ("IN", None, "DIRECT_WAIT"), ("IN", None, "DIRECT_HOLD"),
          ("IN", 102.0, "WATCH_LIFECYCLE")])
def test_ai_plan_uses_persisted_proposal_and_existing_exit_path(tmp_path, exit_price, exit_reason, code):
    watch = exit_reason == "WATCH_LIFECYCLE"
    market_buy = exit_reason == "DIRECT_MARKET_TARGET"
    direct = watch or exit_reason.startswith("DIRECT_") or exit_reason == "AI_DIRECT_SELL"
    clock = Clock(datetime(2026, 10, 8, 6 if code == "IN" else 16, 6, tzinfo=timezone.utc))
    ledger = tmp_path / "paper.db"
    store = Store(SQLiteDatabase(str(ledger)))
    migrate(store.db)
    market = default_markets().get("US")
    instrument = market.instrument("AAPL", mic="XNAS", asset_class=AssetClass.EQUITY, tick_size=.01,
                                   sector="Information Technology")
    if code == "US":
        store.instruments.save(instrument)
    data = ControlledData(clock)
    data.price = 100.50 if exit_price is None else 101.50

    class Feed(TwelveDataProvider):
        def get_quote(self, current):
            return Quote(current.instrument_id, data.price, clock(), self.name)

        def get_ohlcv(self, current, interval, start, end):
            return data.get_ohlcv(current, interval, start, end)

    env = dict(ENV, DATA_PROVIDER="twelvedata", US_REAL_MARKET_PAPER="true", AI_LED_PAPER="true",
               US_PAPER_MULTI_STRATEGY="true", PAPER_DISCOVERY_ENABLED="true",
               MAX_OPEN_POSITIONS="1", MAX_TRADES_PER_DAY="2", MAX_ORDER_NOTIONAL="5000",
               PAPER_MONITOR_INTERVAL_SECONDS="60",
               PAPER_EXPLORATORY_AUTO_ENTRIES="true", PAPER_AUTO_LOOP="true",
               PAPER_AUTO_LOOP_UNIVERSE="US_ALL", PAPER_SHORTLIST_PROVIDER="codex_subscription",
               TWELVEDATA_CREDIT_LEDGER_US=str(tmp_path / "quota.db"),
               TWELVEDATA_DAILY_USED_BASELINE_US="0", TWELVEDATA_US_ALLOCATION_CONFIRMED="true",
               TWELVEDATA_QUOTA_EVIDENCE_AT_US=clock().isoformat())
    symbol = "AAPL"
    provider = Feed({instrument.instrument_id: instrument}, "fixture")
    if code == "IN":
        symbol = "LT"
        master = Path("config/instruments_india_upstox_nifty50.json")
        markets = default_markets()
        instruments = {}
        for row in json.loads(master.read_text()):
            fields = {k: v for k, v in row.items() if k not in {"market", "asset_class"}}
            member = markets.get("IN").instrument(asset_class=AssetClass.EQUITY, **fields)
            instruments[member.instrument_id] = member
        data.daily.index = pd.date_range(end="2026-10-07 15:30", periods=len(data.daily),
                                         freq="B", tz="Asia/Kolkata")
        data.intraday.index = pd.date_range("2026-10-08 09:15", periods=len(data.intraday),
                                            freq="5min", tz="Asia/Kolkata")

        class IndiaFeed(UpstoxProvider):
            def get_quote(self, current):
                return Quote(current.instrument_id, data.price, clock(), self.name,
                             data.price - .05, data.price + .05)

            def get_ohlcv(self, current, interval, start, end):
                if watch:
                    assert store.db._depth == 0, "watch candle I/O must run outside a SQLite write transaction"
                return data.get_ohlcv(current, interval, start, end)

        provider = IndiaFeed(instruments, "fixture", markets=markets, clock=clock)
        env.update(MARKETS="IN", BASE_CURRENCY="INR", DATA_PROVIDER="upstox",
                   US_REAL_MARKET_PAPER="false", INDIA_REAL_MARKET_PAPER="true",
                   INDIA_PAPER_MULTI_STRATEGY="true", PAPER_AUTO_LOOP_MARKET="IN",
                   PAPER_AUTO_LOOP_UNIVERSE="IN_NIFTY50", MAX_OPEN_POSITIONS="3",
                   INSTRUMENT_MASTER_FILE=str(master),
                   INDIA_UPSTOX_MAPPING_SHA256=sha256(master.read_bytes()).hexdigest(),
                   SCANNER_UNIVERSES=json.dumps([{"universe_id": "IN_NIFTY50", "name": "India test",
                                                 "markets": ["IN"], "asset_classes": ["EQUITY"],
                                                 "instrument_ids": ["XNSE:LT"]}]),
                   RESEARCH_SESSIONS=json.dumps({"IN": {"opening_range_minutes": 15,
                       "entry_cutoff": "15:00", "square_off": "15:20", "late_entry_start": "12:00"}}))
    if direct:
        env.update(INDIA_RESEARCH_ASSISTANT="true", INDIA_DIRECT_PAPER_DECISIONS="true",
                   INDIA_DIRECT_PAPER_ENTRIES="true", INDIA_SYNTHETIC_PAPER_DAILY_LOSS_INR="2000",
                   INDIA_PAPER_FALLBACK_TARGET_R="8")
    if market_buy:
        env["INDIA_CONDITIONAL_WATCH"] = "true"
    if watch:
        env["INDIA_CONDITIONAL_WATCH"] = "true"
        bars = pd.date_range("2026-10-08 09:15", periods=49, freq="5min", tz="Asia/Kolkata")
        close = [100.0] * len(bars)
        volume = [1000.0] * len(bars)
        close[30], volume[30] = 101.5, 3000.0
        data.intraday = data.frame(bars, close, volume)
    def factory():
        return build_context(load_settings(env), env, store=store, clock=clock, market_stats=market_stats,
                             market_data_provider=provider)

    ctx = factory()
    try:
        def advance_quote():
            if ctx.monitoring_capacity is not None:
                ctx.monitoring_capacity._quotes.clear()

        def public_plans(symbols, at, **_):
            assert symbols == {symbol}
            expiry = (at + timedelta(minutes=2 if exit_price is None else 14)).isoformat()
            if direct:
                if watch and at.astimezone(timezone.utc).minute >= 20 and not store.fills.all():
                    return []
                decision = ("SELL" if watch and store.fills.all() else "WATCH" if watch else
                            exit_reason.removeprefix("DIRECT_") if exit_reason in {"DIRECT_WAIT", "DIRECT_HOLD"} else "SELL"
                            if exit_reason == "AI_DIRECT_SELL" and store.fills.all() else "BUY")
                return [{"symbol": symbol, "direction": "LONG", "ranking": 1, "strategy": "ai_plan",
                         "confidence": "medium", "reasoning": "Fixture catalyst",
                         "decision": decision, **({"condition": "BREAKOUT"} if decision == "WATCH" else {}),
                         "sources": [{"url": "https://example.com/news", "observed_at": at.isoformat()}],
                         "research_at": at.isoformat(), "expires_at": (
                             (at + timedelta(minutes=45)).isoformat() if decision == "WATCH" else expiry)}]
            return [{"symbol": symbol, "direction": "LONG", "ranking": 1, "strategy": "ai_plan",
                     "confidence": "medium", "reasoning": "Fixture catalyst",
                     "sources": [{"url": "https://example.com/news", "observed_at": at.isoformat()}],
                     "research_at": at.isoformat(), "expires_at": expiry,
                     "plan": {"entry_low": 101, "entry_high": 103, "worst_executable_entry": 102.5,
                              "target": 106, "stop": 99, "holding_minutes": 1, "expires_at": expiry,
                              "confirmations": [{"kind": "LAST_AT_OR_ABOVE", "level": 101}],
                              "invalidation": ["Breakout failure"], "invalidate_last_at": 100}}]

        ctx.autonomous_research.codex_shortlist = public_plans
        monitor = ctx.paper_loop.protective_monitor
        monitor.enable()
        monitor.recovery_complete = ctx.recovery.reconcile().clean
        assert monitor.run_once()["status"] == "HEALTHY"
        clock.at += timedelta(minutes=1)
        advance_quote()
        assert monitor.run_once()["status"] == "HEALTHY"
        tick = ctx.paper_loop.tick()
        orders = store.orders.all()
        if watch:
            assert not orders
            clock.at += timedelta(minutes=1)
            repeat = ctx.paper_loop.tick()
            repeat_cycle = ctx.autonomous_paper_trading.get_run(repeat["run_id"])
            assert repeat_cycle["payload"]["failed_candidates"] == 0
            assert not store.orders.all()
            clock.at = clock.at.replace(minute=21)
            assert monitor.run_once()["status"] == "HEALTHY"
            tick = ctx.paper_loop.tick()
            orders = store.orders.all()
        if exit_reason in {"DIRECT_WAIT", "DIRECT_HOLD"}:
            assert not orders and not store.fills.all(), tick
            return
        if exit_price is None:
            assert not orders and tick.get("run_id"), tick
            run = ctx.autonomous_paper_trading.get_run(tick["run_id"])
            assert run["candidates"][0]["status"] == "NON_ACTIONABLE"
            assert run["candidates"][0]["payload"]["ai_shortlist"]["plan"]
            clock.at += timedelta(minutes=3)
            data.price = 101.50
            advance_quote()
            monitor.run_once()
            ctx.paper_loop.tick()
            assert len(store.orders.all()) == 0
            return
        if not orders and tick.get("run_id"):
            run = ctx.autonomous_paper_trading.get_run(tick["run_id"])
            pytest.fail(str([(row["status"], row["payload"]["decision_trace"]["reason"])
                             for row in run["candidates"]]))
        assert len(orders) == 1 and orders[0]["status"] == "FILLED", tick
        assert orders[0]["order_type"] == ("MARKET" if market_buy else "STOP")
        assert orders[0]["strategy"] == "ai_plan"
        ctx.paper_loop.tick()
        assert len(store.orders.all()) == 1
        if exit_reason == "AI_PLAN_HOLDING_PERIOD_ELAPSED":
            ctx.market_data.close()
            store.db.close()
            store = Store(SQLiteDatabase(str(ledger)))
            ctx = factory()
            assert ctx.recovery.reconcile().clean
            assert len(store.orders.all()) == len(store.fills.all()) == 1
        clock.at += timedelta(minutes=1)
        data.price = exit_price
        advance_quote()
        if exit_reason in {"END_OF_DAY_FLATTEN", "DIRECT_FLATTEN"}:
            clock.at = clock.at.replace(hour=9 if code == "IN" else 19, minute=50)
            result = monitor.run_once()["result"]
        elif exit_reason in {"AI_DIRECT_SELL", "WATCH_LIFECYCLE"}:
            clock.at += timedelta(minutes=15)
            ctx.paper_loop.tick()
            ctx.paper_position_manager.manage()
            result = {"positions": store.position_exit_proposals.for_entry(orders[0]["client_order_id"])}
            ctx.paper_loop.tick()
        else:
            result = ctx.paper_position_manager.manage()
        expected_exit = {"DIRECT_FLATTEN": "END_OF_DAY_FLATTEN", "DIRECT_STOP": "STOP_LOSS",
                         "DIRECT_TARGET": "TAKE_PROFIT", "DIRECT_MARKET_TARGET": "TAKE_PROFIT",
                         "WATCH_LIFECYCLE": "AI_DIRECT_SELL"}.get(
            exit_reason, exit_reason)
        assert result["positions"][0]["trigger_reason"] == expected_exit
        assert store.fills.all() and len(store.fills.all()) == 2
        assert ctx.recovery.reconcile().clean
        assert len(store.paper_outcomes.recent()) == 1
        if exit_reason == "DIRECT_TARGET":
            saved = store.paper_outcomes.recent()[0]
            assert saved["net_pnl"] > 0
            assert saved["fees"] > 0
    finally:
        ctx.market_data.close()
        store.db.close()
