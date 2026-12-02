from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from stockmarket.core.brokers import BrokerRejected, MarketStatus
from stockmarket.core.data.kite_broker import (
    KiteAmbiguousSubmission, KiteBrokerAdapter, KiteReconciliationError,
)
from stockmarket.core.data.kite_client import KiteConnectError
from stockmarket.core.data.kite_instruments import KiteInstrumentRecord
from stockmarket.core.models import OrderSide, OrderStatus, OrderType, TradeIntent
from stockmarket.core.order_management import ManagedOrder


NOW = datetime(2026, 11, 26, 5, 0, tzinfo=timezone.utc)


class FakeKite:
    def __init__(self):
        self.orders = []
        self.positions = []
        self.holdings_rows = []
        self.fills = []
        self.submissions = 0
        self.fail_submit = False
        self.reject_submit = False
        self.fail_endpoint = None
        self.calls = []
        self.quote_at = NOW
        self.quote_timestamp_missing = False

    def api_request_json(self, *, method, endpoint, category, purpose,
                         query=None, form=None, essential=False):
        self.calls.append((method, endpoint, category))
        if self.fail_endpoint == endpoint:
            raise KiteConnectError("KITE_CONNECTION_FAILED")
        if endpoint == "/user/profile":
            return {"user_id": "SYNTHETIC"}
        if endpoint == "/user/margins/equity":
            return {"available": {"cash": 10_000}, "net": 12_000}
        if endpoint == "/portfolio/positions":
            return {"net": self.positions}
        if endpoint == "/portfolio/holdings":
            return self.holdings_rows
        if endpoint == "/orders" and method == "GET":
            return list(self.orders)
        if endpoint == "/trades":
            return list(self.fills)
        if endpoint == "/orders/regular" and method == "POST":
            self.submissions += 1
            if self.fail_submit:
                raise KiteConnectError("KITE_REQUEST_TIMEOUT")
            if self.reject_submit:
                raise KiteConnectError("KITE_HTTP_ERROR", status_code=400)
            order_id = str(700 + self.submissions)
            self.orders.append({"order_id": order_id, "tag": form["tag"],
                                "status": "OPEN", "quantity": form["quantity"],
                                "filled_quantity": 0, "average_price": 0})
            return {"order_id": order_id}
        if endpoint.startswith("/orders/") and method == "GET":
            oid = endpoint.rsplit("/", 1)[-1]
            row = next(row for row in self.orders if row["order_id"] == oid)
            return [row]
        if method in {"PUT", "DELETE"}:
            return {"order_id": endpoint.rsplit("/", 1)[-1]}
        if endpoint == "/quote":
            data = {"last_price": 123.45}
            if not self.quote_timestamp_missing:
                local_quote_time = self.quote_at.astimezone(
                    timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S")
                data.update(timestamp=local_quote_time, last_trade_time=local_quote_time)
            return {query["i"]: data}
        raise AssertionError((method, endpoint, category, purpose))


def make_adapter(fake=None, *, open_market=True, quote_at=NOW, independent_quote=True,
                 personal_symbols=frozenset()):
    fake = fake or FakeKite()
    record = KiteInstrumentRecord("NSE", "SYNTH", 12345, "NSE", "", 1,
                                  0.05, "EQ", {})
    adapter = KiteBrokerAdapter(
        fake, {"XNSE:SYNTH": record},
        market_status=lambda market: MarketStatus(market, open_market, NOW, "REGULAR"),
        clock=lambda: NOW, personal_symbols=personal_symbols,
        quote_timestamp=(lambda instrument_id: quote_at) if independent_quote else None,
    )
    fake.quote_at = quote_at
    adapter.connect()
    return adapter, fake


def make_order(*, intent=TradeIntent.BUY, side=OrderSide.BUY,
               order_type=OrderType.LIMIT, quantity=2, price=100.0):
    return ManagedOrder(
        client_order_id="proposal-client-order-1", broker_order_id=None,
        instrument_id="XNSE:SYNTH", symbol="SYNTH", side=side,
        quantity=quantity, order_type=order_type, limit_price=price,
        stop_price=95.0 if order_type is OrderType.STOP_LIMIT else None,
        timestamp=NOW, strategy="synthetic", signal_id=None,
        risk_decision_id=None, status=OrderStatus.VALIDATED, trade_intent=intent,
    )


def test_account_positions_and_trade_reconciliation_are_read_from_mock():
    adapter, fake = make_adapter()
    fake.positions = [{"exchange": "NSE", "tradingsymbol": "SYNTH", "quantity": 2,
                       "average_price": 100.0}]
    fake.fills = [{"trade_id": "T1", "order_id": "700", "quantity": 2,
                   "price": 100.0, "charges": 1.0}]
    assert adapter.account().cash["INR"] == 10_000
    assert adapter.positions()[0].quantity == 2
    assert adapter.trades()[0]["trade_id"] == "T1"


def test_bse_cash_instrument_is_blocked_for_nse_only_pilot():
    fake = FakeKite()
    record = KiteInstrumentRecord("BSE", "SYNTH", 98765, "BSE", "", 1,
                                  0.05, "EQ", {})
    adapter = KiteBrokerAdapter(
        fake, {"XBSE:SYNTH": record},
        market_status=lambda market: MarketStatus(market, True, NOW, "REGULAR"),
        clock=lambda: NOW, quote_timestamp=lambda instrument_id: NOW)
    adapter.connect()
    order = make_order()
    from dataclasses import replace
    with pytest.raises(BrokerRejected, match="verified NSE cash equity"):
        adapter.submit_order(replace(order, instrument_id="XBSE:SYNTH"))


def test_holdings_are_reconciled_separately_and_include_t1_quantity():
    adapter, fake = make_adapter()
    fake.holdings_rows = [{"exchange": "NSE", "tradingsymbol": "SYNTH",
                           "quantity": 3, "t1_quantity": 1, "used_quantity": 1,
                           "average_price": 99.5}]
    holding = adapter.holdings()[0]
    assert holding.quantity == 3
    assert holding.average_entry_price == 99.5
    assert ("GET", "/portfolio/holdings", "reconciliation") in fake.calls


def test_unmapped_holding_fails_closed():
    adapter, fake = make_adapter()
    fake.holdings_rows = [{"exchange": "NSE", "tradingsymbol": "UNKNOWN",
                           "quantity": 1, "t1_quantity": 0, "average_price": 10}]
    with pytest.raises(KiteReconciliationError, match="HOLDING_INSTRUMENT_UNMAPPED"):
        adapter.holdings()


def test_operator_confirmed_universe_holding_is_unmanaged_and_orders_are_blocked():
    adapter, fake = make_adapter(personal_symbols=frozenset({"SYNTH"}))
    fake.holdings_rows = [{"exchange": "NSE", "tradingsymbol": "SYNTH",
                           "instrument_token": 12345, "quantity": 2, "average_price": 100}]
    assert adapter.holdings()[0].instrument_id == "UNMANAGED:NSE:SYNTH"
    from dataclasses import replace
    for order in (make_order(), replace(make_order(), side=OrderSide.SELL,
                                        trade_intent=TradeIntent.SELL_TO_CLOSE)):
        with pytest.raises(BrokerRejected, match="personal holdings"):
            adapter.submit_order(order)
    assert fake.submissions == 0
    fake.holdings_rows[0]["instrument_token"] = 42
    with pytest.raises(KiteReconciliationError, match="PERSONAL_HOLDING_IDENTITY"):
        adapter.holdings()


def test_settled_off_universe_holding_is_account_only_and_requires_matching_token():
    adapter, fake = make_adapter()
    fake.download_instrument_master = lambda: (
        b"exchange,segment,instrument_type,tradingsymbol,instrument_token\n"
        b"NSE,NSE,EQ,PERSONAL,12345\n"
    )
    row = {"exchange": "NSE", "tradingsymbol": "PERSONAL", "instrument_token": 12345,
           "quantity": 1, "t1_quantity": 0, "average_price": 10}
    fake.holdings_rows = [row]
    assert adapter.holdings()[0].instrument_id == "UNMANAGED:NSE:PERSONAL"
    row["instrument_token"] = 12346
    with pytest.raises(KiteReconciliationError, match="HOLDING_INSTRUMENT_UNMAPPED"):
        adapter.holdings()
    row["instrument_token"] = 12345
    row["t1_quantity"] = 1
    with pytest.raises(KiteReconciliationError, match="HOLDING_SETTLEMENT_AMBIGUOUS"):
        adapter.holdings()


def test_duplicate_submission_and_restart_recovery_do_not_resend():
    adapter, fake = make_adapter()
    order = make_order()
    first = adapter.submit_order(order)
    restarted, _ = make_adapter(fake)
    second = restarted.submit_order(order)
    assert first == second
    assert fake.submissions == 1


def test_partial_fills_are_reflected_in_broker_order_status():
    adapter, fake = make_adapter()
    broker_id = adapter.submit_order(make_order(quantity=4))
    fake.orders[0].update(status="OPEN", filled_quantity=2, average_price=100.25)
    status = adapter.order_status(broker_id)
    assert status.status is OrderStatus.PARTIALLY_FILLED
    assert status.filled_quantity == 2
    assert status.average_fill_price == 100.25
    assert adapter.open_orders()[0].filled_quantity == 2


def test_unknown_submit_outcome_requires_reconciliation_before_retry():
    adapter, fake = make_adapter()
    fake.fail_submit = True
    with pytest.raises(KiteAmbiguousSubmission, match="reconcile"):
        adapter.submit_order(make_order())
    assert fake.submissions == 1


def test_stale_prices_closed_session_shorts_and_oversized_orders_are_rejected():
    stale, _ = make_adapter(quote_at=NOW - timedelta(minutes=2))
    with pytest.raises(BrokerRejected, match="stale"):
        stale.submit_order(make_order())


def test_broker_quote_exchange_timestamp_is_enforced_without_external_clock():
    fresh, fresh_fake = make_adapter(independent_quote=False)
    assert fresh.submit_order(make_order())
    assert ("GET", "/quote", "quote") in fresh_fake.calls

    stale, _ = make_adapter(
        quote_at=NOW - timedelta(minutes=2), independent_quote=False)
    with pytest.raises(BrokerRejected, match="Kite exchange quote is stale"):
        stale.submit_order(make_order())
    closed, _ = make_adapter(open_market=False)
    with pytest.raises(BrokerRejected, match="session"):
        closed.submit_order(make_order())
    long_only, _ = make_adapter()
    with pytest.raises(BrokerRejected, match="long cash-equity"):
        long_only.submit_order(make_order(intent=TradeIntent.SHORT_SELL,
                                          side=OrderSide.SELL))
    with pytest.raises(BrokerRejected, match="configured India maximum position value"):
        long_only.submit_order(make_order(quantity=51, price=100.0))


def test_unmapped_broker_position_blocks_reconciliation():
    adapter, fake = make_adapter()
    fake.positions = [{"exchange": "NSE", "tradingsymbol": "UNKNOWN", "quantity": 1,
                       "average_price": 100.0}]
    with pytest.raises(KiteReconciliationError, match="UNMAPPED"):
        adapter.positions()


def test_short_broker_position_blocks_initial_long_only_pilot():
    adapter, fake = make_adapter()
    fake.positions = [{"exchange": "NSE", "tradingsymbol": "SYNTH", "quantity": -1,
                       "average_price": 100.0}]
    with pytest.raises(KiteReconciliationError, match="SHORT_POSITION_FOUND"):
        adapter.positions()


def test_cancel_modify_and_quote_use_documented_adapter_operations():
    adapter, fake = make_adapter()
    broker_id = adapter.submit_order(make_order())
    adapter.modify_order(broker_id, quantity=1, limit_price=99.95)
    adapter.cancel_order(broker_id)
    assert adapter.quote("XNSE:SYNTH")["last_price"] == 123.45
    assert ("PUT", f"/orders/regular/{broker_id}", "orders") in fake.calls
    assert ("DELETE", f"/orders/regular/{broker_id}", "orders") in fake.calls


def test_broker_rejections_and_connectivity_failures_are_not_hidden():
    adapter, fake = make_adapter()
    fake.fail_submit = True
    with pytest.raises(KiteAmbiguousSubmission):
        adapter.submit_order(make_order())
    rejected, rejected_fake = make_adapter()
    rejected_fake.reject_submit = True
    with pytest.raises(BrokerRejected, match="rejected"):
        rejected.submit_order(make_order())

    disconnected = FakeKite()
    disconnected.fail_endpoint = "/user/margins/equity"
    adapter2, _ = make_adapter(disconnected)
    with pytest.raises(KiteConnectError, match="KITE_CONNECTION_FAILED"):
        adapter2.account()


def test_missing_broker_quote_timestamp_fails_closed():
    fake = FakeKite()
    record = KiteInstrumentRecord("NSE", "SYNTH", 12345, "NSE", "", 1,
                                  0.05, "EQ", {})
    adapter = KiteBrokerAdapter(
        fake, {"XNSE:SYNTH": record},
        market_status=lambda market: MarketStatus(market, True, NOW, "REGULAR"),
        clock=lambda: NOW,
    )
    adapter.connect()
    fake.quote_timestamp_missing = True
    with pytest.raises(BrokerRejected, match="timestamp is missing"):
        adapter.submit_order(make_order())


def test_full_session_idle_rest_count_with_real_monitor_and_broker_adapter():
    import struct

    from stockmarket.core.data.kite_stream import KiteStreamingClient
    from stockmarket.core.india_live import IndiaExecutionSettings
    from stockmarket.core.india_live_execution import IndiaLiveExecutionService
    from stockmarket.core.india_live_ledger import IndiaLiveLedger
    from stockmarket.core.india_live_monitor import IndiaLiveMonitor
    from stockmarket.core.persistence.database import SQLiteDatabase

    fake = FakeKite()
    fake.environment = "production"
    fake.request_budget_status = lambda: {"remaining_nonessential_budget": 270 - len(fake.calls)}
    now = [datetime(2026, 11, 26, 3, 45, tzinfo=timezone.utc)]
    stream = KiteStreamingClient(url_factory=lambda: "wss://synthetic.invalid",
                                 instrument_tokens={12345}, clock=lambda: now[0])
    stream._connected = True
    record = KiteInstrumentRecord("NSE", "SYNTH", 12345, "NSE", "", 1, 0.05, "EQ", {})
    adapter = KiteBrokerAdapter(
        fake, {"XNSE:SYNTH": record}, clock=lambda: now[0],
        market_status=lambda market: MarketStatus(market, True, now[0], "REGULAR"),
        stream=stream, streaming_required=True)
    adapter.connect()

    db = SQLiteDatabase()
    try:
        ledger = IndiaLiveLedger(db, clock=lambda: now[0])
        service = IndiaLiveExecutionService(
            IndiaExecutionSettings(), ledger, adapter, clock=lambda: now[0],
            max_reconciliation_age=timedelta(minutes=16))
        monitor = IndiaLiveMonitor(service, clock=lambda: now[0],
                                   reconciliation_interval_seconds=900)
        packet = bytearray(184)
        struct.pack_into(">ii", packet, 0, 12345, 12_345)
        for _ in range(4500):
            struct.pack_into(">I", packet, 60, int(now[0].timestamp()))
            stream.process_message(struct.pack(">HH", 1, len(packet)) + packet)
            outcome = monitor.run_once()
            assert outcome["status"] == "HEALTHY", outcome
            now[0] += timedelta(seconds=5)
        assert len(fake.calls) == 126
        assert not fake.submissions
        assert not any(endpoint.startswith("/orders/") for _, endpoint, _ in fake.calls)
    finally:
        db.close()


def test_reviewed_cutoff_rejects_unverified_date_and_cas_order(tmp_path):
    import hashlib
    import json

    from stockmarket.core.data.nse_cutoffs import NseContinuousCutoffs

    source = tmp_path / "reviewed-cutoffs.json"
    data = {
        "valid_from": "2026-11-26", "valid_through": "2026-11-26",
        "source": "https://www.nseindia.com/static/products-services/closing-auction-session",
        "continuous_close_ist": {"SYNTH": "15:15", "OTHER": "15:30"},
    }
    source.write_text(json.dumps(data), encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    cutoffs = NseContinuousCutoffs.load(source, digest, {"SYNTH", "OTHER"})
    with pytest.raises(ValueError, match="checksum"):
        NseContinuousCutoffs.load(source, "0" * 64, {"SYNTH", "OTHER"})
    when = [datetime(2026, 11, 26, 9, 45, tzinfo=timezone.utc)]
    fake = FakeKite()
    fake.environment = "production"
    mapping = {
        f"XNSE:{symbol}": KiteInstrumentRecord("NSE", symbol, token, "NSE", "", 1, 0.05, "EQ", {})
        for token, symbol in ((12345, "SYNTH"), (67890, "OTHER"))
    }
    broker = KiteBrokerAdapter(
        fake, mapping, clock=lambda: when[0], continuous_cutoffs=cutoffs,
        market_status=lambda market: MarketStatus(market, True, when[0], "REGULAR"))
    broker.connect()
    assert not broker.instrument_market_status("XNSE:SYNTH").is_open
    assert broker.instrument_market_status("XNSE:OTHER").is_open
    with pytest.raises(BrokerRejected, match="session is not open"):
        broker.submit_order(make_order())
    when[0] += timedelta(days=1)
    assert broker.instrument_market_status("XNSE:OTHER").session == "CONTINUOUS_CUTOFF_UNVERIFIED"
    assert fake.submissions == 0


def test_kite_budget_snapshot_is_available_during_research_write(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from stockmarket.core.data.kite_usage import KiteUsageController
    from stockmarket.core.persistence import SQLiteDatabase, Store, migrate

    db = SQLiteDatabase(str(tmp_path / "isolated.sqlite"), lock_timeout=0.1)
    migrate(db)
    usage = KiteUsageController(Store(db).kite_usage, clock=lambda: NOW)
    locked, release = Event(), Event()

    def write():
        with db.transaction():
            locked.set()
            assert release.wait(3)

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            writer = executor.submit(write)
            try:
                assert locked.wait(2)
                assert usage.snapshot()["tracked_rest_requests"] == 0
            finally:
                release.set()
            writer.result(timeout=3)
    finally:
        db.close()


def test_real_budget_admission_reserves_owned_history_cancel_and_fills():
    from stockmarket.core.data.kite_usage import (
        KiteBudgetExceeded, KiteUsageController, KiteUsagePolicy,
    )
    from stockmarket.core.persistence.database import SQLiteDatabase
    from stockmarket.core.persistence.migrations import migrate
    from stockmarket.core.persistence.repositories import Store

    db = SQLiteDatabase()
    try:
        migrate(db)
        usage = KiteUsageController(Store(db).kite_usage,
            KiteUsagePolicy(tracked_request_budget=10, reserve_percent=50), clock=lambda: NOW)

        class BudgetedKite(FakeKite):
            def api_request_json(self, *, method, endpoint, category, purpose,
                                 query=None, form=None, essential=False):
                ticket = usage.begin_request(method=method, endpoint=endpoint,
                    category=category, purpose=purpose, essential=essential)
                value = super().api_request_json(method=method, endpoint=endpoint,
                    category=category, purpose=purpose, query=query, form=form, essential=essential)
                usage.record_response(ticket, 200)
                return value

        adapter, fake = make_adapter(BudgetedKite())
        fake.orders = [{"order_id": "700", "tag": "owned-tag", "status": "OPEN",
                        "quantity": 2, "filled_quantity": 0, "average_price": 0}]
        for _ in range(4):
            adapter.account()
        assert usage.snapshot()["remaining_nonessential_budget"] == 0
        with pytest.raises(KiteBudgetExceeded, match="KITE_NONESSENTIAL_HARD_STOP"):
            adapter.submit_order(make_order())
        with adapter.managed_protection(lambda: ({"700"}, {"NSE:SYNTH"}, False)):
            with pytest.raises(KiteReconciliationError, match="NOT_OWNED"):
                adapter.cancel_order("999")
            assert adapter.authoritative_order_status("700").status is OrderStatus.ACCEPTED
            adapter.cancel_order("700")
            assert not adapter.trades()
        assert fake.calls[-3:] == [
            ("GET", "/orders/700", "protection"),
            ("DELETE", "/orders/regular/700", "protection"),
            ("GET", "/trades", "protection"),
        ]
        with pytest.raises(KiteBudgetExceeded, match="KITE_NONESSENTIAL_HARD_STOP"):
            adapter.quote("XNSE:SYNTH")
        assert usage.snapshot()["remaining_application_budget"] == 2
        fake.holdings_rows = [{"exchange": "NSE", "tradingsymbol": "SYNTH",
                               "quantity": 1, "average_price": 100.0}]
        with adapter.managed_protection(lambda: ({"700"}, {"NSE:SYNTH"}, False)):
            with pytest.raises(KiteReconciliationError, match="HOLDINGS_OWNERSHIP_AMBIGUOUS"):
                adapter.managed_sellable_quantity("XNSE:SYNTH", 2)
        assert not fake.submissions
        assert usage.snapshot()["remaining_application_budget"] == 0
    finally:
        db.close()


def test_provisional_budget_loaded_nse_adapter_replay():
    """Count real budget admissions for a deterministic broker-level workload."""
    from collections import Counter
    from dataclasses import replace
    import json
    import struct

    from stockmarket.core.data.kite_stream import KiteStreamingClient
    from stockmarket.core.data.kite_usage import KiteUsageController, KiteUsagePolicy
    from stockmarket.core.persistence.database import SQLiteDatabase
    from stockmarket.core.persistence.migrations import migrate
    from stockmarket.core.persistence.repositories import Store

    clock = [datetime(2026, 11, 26, 3, 45, tzinfo=timezone.utc)]
    db = SQLiteDatabase()
    try:
        migrate(db)
        policy = KiteUsagePolicy(tracked_request_budget=50_000, reserve_percent=20)
        assert policy.nonessential_limit == 40_000
        usage = KiteUsageController(Store(db).kite_usage, policy, clock=lambda: clock[0])
        counts = Counter()

        class ReplayTransport(FakeKite):
            timeout_after_acceptance = False

            def api_request_json(self, *, method, endpoint, category, purpose,
                                 query=None, form=None, essential=False):
                ticket = usage.begin_request(method=method, endpoint=endpoint,
                    category=category, purpose=purpose, essential=essential)
                route = endpoint
                if endpoint.rsplit("/", 1)[-1].isdigit():
                    route = endpoint.rsplit("/", 1)[0] + "/{order_id}"
                counts[(method, route, category)] += 1
                try:
                    self.quote_at = clock[0]
                    result = super().api_request_json(method=method, endpoint=endpoint,
                        category=category, purpose=purpose, query=query, form=form, essential=essential)
                    if method == "DELETE":
                        self.find(result["order_id"])["status"] = "CANCELLED"
                    if method == "POST" and self.timeout_after_acceptance:
                        self.timeout_after_acceptance = False
                        raise KiteConnectError("KITE_REQUEST_TIMEOUT")
                except KiteConnectError:
                    usage.record_failure(ticket, "TIMEOUT")
                    raise
                usage.record_response(ticket, 200)
                return result

            def find(self, order_id):
                return next(row for row in self.orders if row["order_id"] == order_id)

        transport = ReplayTransport()
        symbols = ("SYNTHA", "SYNTHB", "SYNTHC")
        tokens = dict(zip(symbols, (12341, 12342, 12343)))
        stream = KiteStreamingClient(url_factory=lambda: "wss://synthetic.invalid",
            instrument_tokens=set(tokens.values()), clock=lambda: clock[0])
        stream._connected = True
        instruments = {f"XNSE:{symbol}": KiteInstrumentRecord(
            "NSE", symbol, token, "NSE", "", 1, 0.05, "EQ", {})
            for symbol, token in tokens.items()}
        adapter = KiteBrokerAdapter(transport, instruments, stream=stream, streaming_required=True,
            clock=lambda: clock[0], market_status=lambda code: MarketStatus(code, True, clock[0]))
        adapter.connect()

        def emit_status(order_id, status, filled):
            row = transport.find(order_id)
            row.update(status=status, filled_quantity=filled,
                       average_price=100.0 if filled else 0)
            stream.process_message(json.dumps({"type": "order", "data": row}))
            return adapter.monitor_order_status(order_id, allow_rest=False)

        def managed_order(sequence, symbol, role):
            order = make_order()
            if role != "entry":
                order = make_order(intent=TradeIntent.SELL_TO_CLOSE, side=OrderSide.SELL,
                    order_type=OrderType.STOP_LIMIT if role == "stop" else OrderType.LIMIT,
                    price=94.95 if role == "stop" else 100.0)
            return replace(order, client_order_id=f"{role}-{sequence}",
                           instrument_id=f"XNSE:{symbol}", symbol=symbol, timestamp=clock[0])

        opening_minutes = (0, 1, 2, 60, 61, 62, 120, 121, 122, 180)
        schedules = {minute: sequence for sequence, minute in enumerate(opening_minutes)}
        active = {}
        max_positions = 0
        cancellations = 0
        for minute in range(375):
            if minute in {8, 68, 128}:
                # Model a reconnect boundary requiring authoritative history.
                stream._connected = False
                for stop_id, symbol, _, _ in active.values():
                    with adapter.managed_protection(lambda: ({stop_id}, {f"NSE:{symbol}"}, False)):
                        adapter.authoritative_order_status(stop_id)
                stream._connected = True
            for symbol, token in tokens.items():
                packet = bytearray(184)
                struct.pack_into(">ii", packet, 0, token, 10_000)
                struct.pack_into(">I", packet, 60, int(clock[0].timestamp()))
                stream.process_message(struct.pack(">HH", 1, len(packet)) + packet)
            if minute % 15 == 0:
                adapter.account()
                adapter.positions()
                adapter.holdings()
                adapter.all_orders()
                adapter.trades()
            if minute in schedules:
                sequence = schedules[minute]
                symbol = symbols[sequence % 3]
                entry = managed_order(sequence, symbol, "entry")
                transport.timeout_after_acceptance = sequence in {2, 8}
                try:
                    entry_id = adapter.submit_order(entry)
                except KiteAmbiguousSubmission:
                    tag = adapter._order_tag(entry.client_order_id)
                    entry_id = next(row.broker_order_id for row in adapter.all_orders()
                                    if row.client_order_id == tag)
                owned = {entry_id}
                with adapter.managed_protection(lambda: (owned, {f"NSE:{symbol}"}, False)):
                    for filled in (1, 2):
                        event = emit_status(entry_id, "OPEN" if filled == 1 else "COMPLETE", filled)
                        assert event.filled_quantity == filled
                        transport.fills.append({"trade_id": f"entry-{sequence}-{filled}",
                            "order_id": entry_id, "quantity": 1})
                        assert adapter.trades()[-1]["order_id"] == entry_id
                    stop_id = adapter.submit_order(managed_order(sequence, symbol, "stop"))
                active[sequence] = (stop_id, symbol, entry_id, minute + 12)
                max_positions = max(max_positions, len(active))
            for sequence, (stop_id, symbol, entry_id, closes) in list(active.items()):
                if minute != closes:
                    continue
                owned = {entry_id, stop_id}
                with adapter.managed_protection(lambda: (owned, {f"NSE:{symbol}"}, False)):
                    if sequence in {0, 4, 9}:
                        exit_id = stop_id
                    else:
                        adapter.cancel_order(stop_id)
                        cancellations += 1
                        assert adapter.authoritative_order_status(stop_id).status is OrderStatus.CANCELLED
                        role = "emergency" if sequence in {2, 8} else "target"
                        exit_id = adapter.submit_order(managed_order(sequence, symbol, role))
                        owned.add(exit_id)
                    assert emit_status(exit_id, "COMPLETE", 2).status is OrderStatus.FILLED
                    transport.fills.append({"trade_id": f"exit-{sequence}", "order_id": exit_id,
                                            "quantity": 2})
                    adapter.trades()
                del active[sequence]
            clock[0] += timedelta(minutes=1)

        assert max_positions == 3 and not active
        assert cancellations == 7
        assert transport.submissions == 27
        assert usage.snapshot()["tracked_rest_requests"] == sum(counts.values())
        assert usage.snapshot()["remaining_nonessential_budget"] > 0
        print(json.dumps({"minutes": 375, "entries": 10, "peak_positions": max_positions,
            "total_requests": sum(counts.values()), "requests": [
                {"method": method, "endpoint": route, "category": category, "count": count}
                for (method, route, category), count in sorted(counts.items())]}))
    finally:
        db.close()
