from datetime import datetime, timedelta, timezone
from html import unescape
import json
import re
from decimal import Decimal

import pytest

from stockmarket.core.india_publisher import (
    entry_confirmation_form, publisher_tag, verified_entry_fills, verified_protective_stop,
    publisher_reconciliation, sell_confirmation_form,
)


NOW = datetime(2026, 12, 1, 6, tzinfo=timezone.utc)
APPROVAL = {
    "approval_id": "offline-approval",
    "expires_at": (NOW + timedelta(minutes=1)).isoformat(),
    "instrument_id": "XNSE:TEST",
    "symbol": "TEST",
    "side": "BUY",
    "quantity": 4,
    "limit_price": "1000.00",
    "status": "PENDING",
}


def test_publisher_requires_an_explicit_browser_submission():
    form = entry_confirmation_form(APPROVAL, publisher_key="offline-test-key", now=NOW)
    assert 'action="https://kite.zerodha.com/connect/basket"' in form
    assert "<script" not in form
    data = re.search(r'name="data" value="([^"]+)"', form)
    order, = json.loads(unescape(data[1]))
    assert (order["transaction_type"], order["product"], order["readonly"]) == ("BUY", "CNC", True)
    assert (order["quantity"], order["price"]) == (4, 1000)
    assert len(order["tag"]) == 20


def test_publisher_preserves_stop_limit_entry_trigger():
    form = entry_confirmation_form(
        APPROVAL | {"order_type": "STOP_LIMIT", "stop_price": 999},
        publisher_key="offline-test-key", now=NOW,
    )
    data = re.search(r'name="data" value="([^"]+)"', form)
    order, = json.loads(unescape(data[1]))
    assert (order["order_type"], order["trigger_price"], order["price"]) == ("SL", 999, 1000)


@pytest.mark.parametrize("changes", [
    {"status": "REJECTED"}, {"expires_at": NOW.isoformat()},
    {"side": "SELL"}, {"quantity": 6}, {"instrument_id": "XBSE:TEST"},
])
def test_publisher_rejects_out_of_scope_entries(changes):
    with pytest.raises(ValueError):
        entry_confirmation_form(APPROVAL | changes, publisher_key="offline-test-key", now=NOW)


def test_publisher_requires_matching_broker_trades_and_rejects_duplicates():
    identity = {"exchange": "NSE", "tradingsymbol": "TEST",
                "transaction_type": "BUY", "product": "CNC", "order_id": "O-1"}
    order = identity | {"tag": publisher_tag(APPROVAL["approval_id"]),
                        "quantity": 4, "filled_quantity": 2}
    trade = identity | {"trade_id": "T-1", "quantity": 2, "average_price": 999}
    assert verified_entry_fills(APPROVAL, [], []) == ()
    assert verified_entry_fills(APPROVAL, [order], [trade]) == (trade,)
    with pytest.raises(ValueError, match="Duplicate"):
        verified_entry_fills(APPROVAL, [order, order], [trade])
    with pytest.raises(ValueError, match="quantities"):
        verified_entry_fills(APPROVAL, [order], [])


def test_manual_stop_verification_fails_closed_on_competing_sale_or_personal_holding():
    stop = {"exchange": "NSE", "tradingsymbol": "TEST", "transaction_type": "SELL",
            "order_id": "stop-1", "product": "CNC", "order_type": "SL",
            "status": "TRIGGER PENDING", "pending_quantity": 2,
            "trigger_price": "99", "price": "98.95"}
    check = dict(symbol="TEST", order_id="stop-1", remaining_quantity=2,
                 stop_trigger=Decimal("99"), personal_symbols=frozenset())
    assert verified_protective_stop(**check, orders=[stop])
    assert not verified_protective_stop(**check, orders=[stop, stop | {"order_id": "other"}])
    assert not verified_protective_stop(**check, orders=[stop | {"status": "CANCELLED"}])
    assert not verified_protective_stop(
        **(check | {"personal_symbols": frozenset({"TEST"})}), orders=[stop])


def test_publisher_fixture_round_trip_requires_cleared_stop_and_verified_charges():
    approval = APPROVAL | {"risk_snapshot": {"stop_loss": 990}}
    identity = {"exchange": "NSE", "tradingsymbol": "TEST", "product": "CNC"}
    buy = identity | {"tag": publisher_tag(approval["approval_id"]), "order_id": "B-1",
                      "transaction_type": "BUY", "quantity": 4, "filled_quantity": 4,
                      "status": "COMPLETE"}
    fill = identity | {"order_id": "B-1", "trade_id": "BT-1", "transaction_type": "BUY",
                       "quantity": 4, "average_price": 999}
    stop = identity | {"order_id": "P-1", "transaction_type": "SELL",
                       "order_type": "SL", "status": "TRIGGER PENDING", "pending_quantity": 4,
                       "trigger_price": 990, "price": 989}
    check = publisher_reconciliation(approval, [buy, stop], [fill], personal_symbols=frozenset(),
                                     stop_order_id="P-1")
    assert check["protected"] and not check["sell_available"]
    options = dict(publisher_key="offline-key", exit_limit=1010,
                   expires_at=NOW + timedelta(minutes=1), now=NOW, personal_symbols=frozenset())
    with pytest.raises(ValueError, match="conflicts"):
        sell_confirmation_form(approval, [buy, stop], [fill], **options)
    cancelled = stop | {"status": "CANCELLED", "pending_quantity": 0}
    form = sell_confirmation_form(approval, [buy, cancelled], [fill], **options)
    data = re.search(r'name="data" value="([^"]+)"', form)
    sell, = json.loads(unescape(data[1]))
    assert sell["quantity"] == 4 and sell["transaction_type"] == "SELL"
    assert sell["tag"] == publisher_tag(approval["approval_id"], sell=True)
    exit_order = identity | {"tag": sell["tag"], "order_id": "S-1", "transaction_type": "SELL",
                             "quantity": 4, "filled_quantity": 4, "status": "COMPLETE"}
    exit_fill = identity | {"order_id": "S-1", "trade_id": "ST-1", "transaction_type": "SELL",
                            "quantity": 4, "average_price": 1011}
    result = publisher_reconciliation(approval, [buy, cancelled, exit_order], [fill, exit_fill],
                                      personal_symbols=frozenset(), exit_limit=1010, confirmed_charges=7.5)
    assert result["remaining"] == 0 and not result["sell_available"]
    assert result["gross_pnl"] == 48 and result["actual_net_pnl"] == 40.5
    with pytest.raises(ValueError, match="personal holdings"):
        sell_confirmation_form(approval, [buy], [fill],
                               **(options | {"personal_symbols": frozenset({"TEST"})}))
