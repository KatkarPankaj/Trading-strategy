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


def make_adapter(fake=None, *, open_market=True, quote_at=NOW, independent_quote=True):
    fake = fake or FakeKite()
    record = KiteInstrumentRecord("NSE", "SYNTH", 12345, "NSE", "", 1,
                                  0.05, "EQ", {})
    adapter = KiteBrokerAdapter(
        fake, {"XNSE:SYNTH": record},
        market_status=lambda market: MarketStatus(market, open_market, NOW, "REGULAR"),
        clock=lambda: NOW,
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
