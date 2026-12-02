"""India-only Zerodha adapter over the existing Kite Connect client.

This adapter is intentionally not registered by application bootstrap. Wiring it into an
account remains behind manual-approval, data-permission, database and reconciliation work.
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Protocol
from zoneinfo import ZoneInfo

from ..brokers import (
    BrokerAccount, BrokerAdapter, BrokerDisconnected, BrokerOrderStatus,
    BrokerPosition, BrokerConfigError, MarketStatus,
)
from ..models import OrderSide, OrderStatus, OrderType, PositionSide, TradeIntent
from ..order_management import BrokerRejected, ManagedOrder
from .kite_client import KiteConnectError, parse_kite_timestamp
from .kite_instruments import KiteInstrumentRecord
from .kite_stream import KiteStreamingClient
from .nse_cutoffs import NseContinuousCutoffs


class KiteAPI(Protocol):
    def api_request_json(self, *, method: str, endpoint: str, category: str,
                         purpose: str, query: Mapping[str, str | int] | None = None,
                         form: Mapping[str, str | int | float] | None = None,
                         essential: bool = False) -> object: ...


class KiteAmbiguousSubmission(RuntimeError):
    """The submit outcome is unknown; reconcile with Kite before any retry."""


class KiteReconciliationError(RuntimeError):
    """Broker state cannot be mapped or trusted; new entries must remain blocked."""


_STATUS = {
    "OPEN": OrderStatus.ACCEPTED,
    "TRIGGER PENDING": OrderStatus.ACCEPTED,
    "COMPLETE": OrderStatus.FILLED,
    "CANCELLED": OrderStatus.CANCELLED,
    "REJECTED": OrderStatus.REJECTED,
    "CANCEL PENDING": OrderStatus.CANCEL_PENDING,
}


class KiteBrokerAdapter(BrokerAdapter):
    """Long-only NSE cash-equity adapter with conservative order semantics."""

    name = "zerodha_kite"
    supported_markets = frozenset({"IN"})

    def __init__(
        self,
        client: KiteAPI,
        instruments: Mapping[str, KiteInstrumentRecord],
        *,
        market_status: Callable[[str], MarketStatus],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        quote_timestamp: Callable[[str], datetime] | None = None,
        max_quote_age: timedelta = timedelta(seconds=60),
        max_position_value_inr: float = 5_000,
        stream: KiteStreamingClient | None = None,
        streaming_required: bool = False,
        continuous_cutoffs: NseContinuousCutoffs | None = None,
        personal_symbols: frozenset[str] = frozenset(),
    ) -> None:
        self._client = client
        self._instruments = dict(instruments)
        self._personal_symbols = personal_symbols
        self._by_exchange_symbol = {
            (record.exchange, record.trading_symbol): instrument_id
            for instrument_id, record in self._instruments.items()
        }
        if len(self._by_exchange_symbol) != len(self._instruments):
            raise BrokerConfigError("Kite instrument mapping contains duplicate exchange symbols")
        self._market_status = market_status
        self._continuous_cutoffs = continuous_cutoffs
        self._clock = clock
        self._quote_timestamp = quote_timestamp
        if not isinstance(max_quote_age, timedelta) or max_quote_age <= timedelta(0):
            raise ValueError("max_quote_age must be positive")
        self._max_quote_age = max_quote_age
        if isinstance(max_position_value_inr, bool) or not isinstance(
                max_position_value_inr, (int, float)) or not math.isfinite(
                    float(max_position_value_inr)) or max_position_value_inr <= 0:
            raise ValueError("max_position_value_inr must be finite and positive")
        self._max_position_value_inr = float(max_position_value_inr)
        self._stream = stream
        self._streaming_required = bool(streaming_required)
        if self._streaming_required and self._stream is None:
            raise BrokerConfigError("KITE_STREAM_REQUIRED_BUT_NOT_CONFIGURED")
        self._connected = False
        self._account_equities: dict[str, int] = {}
        self._account_equities_date = None
        self._user_id = ""
        self._protection_scope = ContextVar("kite_managed_protection", default=None)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def execution_environment(self) -> str:
        value = getattr(self._client, "environment", None)
        return str(value).upper() if value in {"production", "sandbox"} else "MOCK"

    @property
    def user_id(self) -> str:
        """Non-secret broker profile identifier used only in sandbox stream auth."""
        return self._user_id

    def connect(self) -> None:
        profile = self._call("GET", "/user/profile", "account", "verify Kite account")
        if not isinstance(profile, dict) or not isinstance(profile.get("user_id"), str) \
                or not profile["user_id"].strip():
            raise KiteReconciliationError("KITE_PROFILE_INVALID")
        self._user_id = profile["user_id"].strip()
        self._connected = True

    def disconnect(self) -> None:
        if self._stream is not None:
            self._stream.stop()
        self._connected = False

    def start_streaming(self, *, timeout: float = 15.0) -> bool:
        if self._stream is None:
            return not self._streaming_required
        self._stream.start()
        return self._stream.wait_until_connected(timeout)

    def stream_health(self) -> Mapping[str, Any]:
        if self._stream is None:
            return {"required": self._streaming_required, "healthy": not self._streaming_required,
                    "connected": False, "error": "KITE_STREAM_NOT_CONFIGURED"}
        return {"required": self._streaming_required, **self._stream.health()}

    def require_stream_healthy(self, instrument_id: str | None = None) -> None:
        if self._streaming_required and not self.stream_health().get("healthy"):
            raise KiteReconciliationError("KITE_STREAM_UNHEALTHY")
        if self._streaming_required and self._stream is not None and instrument_id is not None:
            token = self._verified_instrument(instrument_id).instrument_token
            if self._stream.quote(token, max_age_seconds=self._max_quote_age.total_seconds()) is None:
                raise KiteReconciliationError("KITE_INSTRUMENT_STREAM_QUOTE_STALE")

    def account(self) -> BrokerAccount:
        self._require_connected()
        data = self._call("GET", "/user/margins/equity", "account", "read equity funds")
        if not isinstance(data, dict) or not isinstance(data.get("available"), dict):
            raise KiteReconciliationError("KITE_MARGIN_RESPONSE_INVALID")
        available = data["available"]
        cash = self._number(available.get("cash"), "KITE_CASH_BALANCE_INVALID")
        equity = self._number(data.get("net"), "KITE_EQUITY_BALANCE_INVALID")
        if cash < 0 or equity < 0:
            raise KiteReconciliationError("KITE_NEGATIVE_FUNDS_RESPONSE")
        return BrokerAccount(self._user_id, "INR", equity, {"INR": cash}, cash)

    def positions(self) -> tuple[BrokerPosition, ...]:
        self._require_connected()
        data = self._call("GET", "/portfolio/positions", "reconciliation", "reconcile Kite net positions")
        if not isinstance(data, dict) or not isinstance(data.get("net"), list):
            raise KiteReconciliationError("KITE_POSITION_RESPONSE_INVALID")
        positions: list[BrokerPosition] = []
        for row in data["net"]:
            if not isinstance(row, dict):
                raise KiteReconciliationError("KITE_POSITION_ROW_INVALID")
            quantity = self._integer(row.get("quantity"), "KITE_POSITION_QUANTITY_INVALID")
            if quantity == 0:
                continue
            if quantity < 0:
                raise KiteReconciliationError("KITE_SHORT_POSITION_FOUND")
            exchange = str(row.get("exchange", "")).upper()
            symbol = str(row.get("tradingsymbol", ""))
            instrument_id = self._by_exchange_symbol.get((exchange, symbol))
            if instrument_id is None:
                raise KiteReconciliationError("KITE_POSITION_INSTRUMENT_UNMAPPED")
            record = self._instruments[instrument_id]
            if record.instrument_type != "EQ":
                raise KiteReconciliationError("KITE_NON_EQUITY_POSITION_FOUND")
            side = PositionSide.LONG if quantity > 0 else PositionSide.SHORT
            positions.append(BrokerPosition(
                instrument_id, symbol, side, abs(quantity),
                self._number(row.get("average_price"), "KITE_POSITION_AVERAGE_INVALID"), "INR"))
        return tuple(positions)

    def holdings(self) -> tuple[BrokerPosition, ...]:
        """Read demat holdings separately from intraday/net positions.

        Kite exposes these as distinct portfolios. Keeping them separate avoids silently
        double-counting overnight holdings when the broker's net positions response also
        contains a carry-forward position. Reconciliation must compare both collections.
        """
        self._require_connected()
        data = self._call("GET", "/portfolio/holdings", "reconciliation",
                          "read Kite equity holdings")
        if not isinstance(data, list):
            raise KiteReconciliationError("KITE_HOLDINGS_RESPONSE_INVALID")
        holdings: list[BrokerPosition] = []
        for row in data:
            if not isinstance(row, dict):
                raise KiteReconciliationError("KITE_HOLDING_ROW_INVALID")
            quantity = self._integer(row.get("quantity"), "KITE_HOLDING_QUANTITY_INVALID")
            t1_quantity = self._integer(row.get("t1_quantity", 0), "KITE_HOLDING_T1_QUANTITY_INVALID")
            used_quantity = self._integer(row.get("used_quantity", 0),
                                           "KITE_HOLDING_USED_QUANTITY_INVALID")
            total = quantity + t1_quantity - used_quantity
            if total < 0:
                raise KiteReconciliationError("KITE_NEGATIVE_HOLDING_QUANTITY")
            if total == 0:
                continue
            exchange = str(row.get("exchange", "")).upper()
            symbol = str(row.get("tradingsymbol", ""))
            instrument_id = self._by_exchange_symbol.get((exchange, symbol))
            if exchange == "NSE" and symbol in self._personal_symbols and instrument_id is not None:
                record = self._instruments[instrument_id]
                if (t1_quantity or used_quantity or record.instrument_type != "EQ"
                        or self._integer(row.get("instrument_token"), "KITE_HOLDING_TOKEN_INVALID")
                        != record.instrument_token):
                    raise KiteReconciliationError("KITE_PERSONAL_HOLDING_IDENTITY_OR_SETTLEMENT_AMBIGUOUS")
                instrument_id = f"UNMANAGED:NSE:{symbol}"
            elif instrument_id is None:
                instrument_id = self._outside_universe_holding(exchange, symbol, row)
            elif self._instruments[instrument_id].instrument_type != "EQ":
                raise KiteReconciliationError("KITE_NON_EQUITY_HOLDING_FOUND")
            holdings.append(BrokerPosition(
                instrument_id, symbol, PositionSide.LONG, total,
                self._number(row.get("average_price"), "KITE_HOLDING_AVERAGE_INVALID"), "INR"))
        return tuple(holdings)

    def _outside_universe_holding(
        self, exchange: str, symbol: str, row: Mapping[str, Any],
    ) -> str:
        """Resolve settled off-universe NSE holdings solely for account reconciliation."""
        download = getattr(self._client, "download_instrument_master", None)
        if exchange != "NSE" or not callable(download):
            raise KiteReconciliationError("KITE_HOLDING_INSTRUMENT_UNMAPPED")
        if row.get("t1_quantity", 0) != 0 or row.get("used_quantity", 0) != 0:
            raise KiteReconciliationError("KITE_UNMANAGED_HOLDING_SETTLEMENT_AMBIGUOUS")
        today = self._clock().astimezone(ZoneInfo("Asia/Kolkata")).date()
        if self._account_equities_date != today:
            raw = download()
            if not raw or len(raw) > 64 * 1024 * 1024:
                raise KiteReconciliationError("KITE_ACCOUNT_INSTRUMENT_MASTER_INVALID")
            equities: dict[str, int] = {}
            for record in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
                if (record.get("exchange"), record.get("segment"),
                        record.get("instrument_type")) != ("NSE", "NSE", "EQ"):
                    continue
                ticker = record.get("tradingsymbol")
                token = record.get("instrument_token") or ""
                if ticker and token.isdecimal() and int(token) > 0:
                    equities[ticker] = 0 if ticker in equities else int(token)
            self._account_equities = equities
            self._account_equities_date = today
        token = self._account_equities.get(symbol)
        if not token or self._integer(
                row.get("instrument_token"), "KITE_HOLDING_TOKEN_INVALID") != token:
            raise KiteReconciliationError("KITE_HOLDING_INSTRUMENT_UNMAPPED")
        return f"UNMANAGED:NSE:{symbol}"

    def managed_sellable_quantity(self, instrument_id: str,
                                  expected_managed_quantity: int) -> int:
        """Conservatively prove quantity for the app's single long CNC episode.

        Any same-symbol demat holding makes ownership/sellable attribution ambiguous;
        net position must exactly match the managed episode or exit is refused.
        """
        if isinstance(expected_managed_quantity, bool) or not isinstance(
                expected_managed_quantity, int) or expected_managed_quantity <= 0:
            raise ValueError("expected managed quantity must be positive")
        positions = [p for p in self.positions() if p.instrument_id == instrument_id]
        holdings = [p for p in self.holdings() if p.instrument_id == instrument_id]
        if holdings:
            raise KiteReconciliationError("KITE_SELLABLE_HOLDINGS_OWNERSHIP_AMBIGUOUS")
        if len(positions) != 1 or positions[0].quantity != expected_managed_quantity:
            raise KiteReconciliationError("KITE_MANAGED_POSITION_QUANTITY_MISMATCH")
        return positions[0].quantity

    def verify_settled_cnc_sellable(self, instrument_id: str, expected: int) -> None:
        """Validate broker-side conditions after separate durable ownership proof."""
        record = self._verified_instrument(instrument_id)
        if any(position.instrument_id == instrument_id for position in self.positions()):
            raise KiteReconciliationError("KITE_CARRIED_POSITION_SOURCE_AMBIGUOUS")
        data = self._call("GET", "/portfolio/holdings", "reconciliation", "verify settled CNC authorization")
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise KiteReconciliationError("KITE_HOLDINGS_RESPONSE_INVALID")
        rows = [row for row in data if row.get("tradingsymbol") == record.trading_symbol]
        if len(rows) != 1:
            raise KiteReconciliationError("KITE_SETTLED_HOLDING_OWNERSHIP_AMBIGUOUS")
        row = rows[0]
        zone = ZoneInfo("Asia/Kolkata")
        mtf = row.get("mtf")
        if (row.get("exchange") != "NSE" or row.get("product") != "CNC"
                or row.get("instrument_token") != record.instrument_token or row.get("discrepancy") is not False
                or any(row.get(key) != 0 for key in ("t1_quantity", "used_quantity", "collateral_quantity", "short_quantity"))
                or mtf is not None and (not isinstance(mtf, dict) or mtf.get("quantity") != 0)
                or self._integer(row.get("quantity"), "KITE_SETTLED_QUANTITY_INVALID") != expected
                or self._integer(row.get("realised_quantity"), "KITE_SETTLED_QUANTITY_INVALID") != expected
                or self._integer(row.get("authorised_quantity"), "KITE_SELL_AUTHORIZATION_INVALID") < expected
                or parse_kite_timestamp(row.get("authorised_date")).astimezone(zone).date() != self._clock().astimezone(zone).date()):
            raise KiteReconciliationError("KITE_SETTLEMENT_OR_CNC_AUTHORIZATION_UNVERIFIED")

    def submit_order(self, order: ManagedOrder) -> str:
        self._require_connected()
        if order.instrument_id.removeprefix("XNSE:") in self._personal_symbols:
            raise BrokerRejected("instrument is reserved for operator-confirmed personal holdings")
        session = self.instrument_market_status(order.instrument_id)
        if not session.is_open:
            raise BrokerRejected("India exchange session is not open")
        now = self._clock()
        if not isinstance(session.as_of, datetime) or session.as_of.tzinfo is None \
                or session.as_of.utcoffset() is None or not isinstance(now, datetime) \
                or now.tzinfo is None or now.utcoffset() is None:
            raise BrokerRejected("exchange session and system clock must be timezone-aware")
        session_age = now.astimezone(timezone.utc) - session.as_of.astimezone(timezone.utc)
        if session_age < timedelta(0) or session_age > self._max_quote_age:
            raise BrokerRejected("India exchange session status is stale")
        record = self._verified_instrument(order.instrument_id)
        if order.trade_intent not in {TradeIntent.BUY, TradeIntent.SELL_TO_CLOSE}:
            raise BrokerRejected("India pilot supports long cash-equity entries and exits only")
        if order.side is not (OrderSide.BUY if order.trade_intent is TradeIntent.BUY else OrderSide.SELL):
            raise BrokerRejected("order side does not match trade intent")
        if order.order_type not in {OrderType.LIMIT, OrderType.STOP_LIMIT}:
            raise BrokerRejected("India pilot accepts LIMIT or stop-limit orders only")
        if order.limit_price is None or (order.side is OrderSide.BUY
                and order.quantity * order.limit_price > self._max_position_value_inr):
            raise BrokerRejected("order exceeds the configured India maximum position value")
        if order.trade_intent is TradeIntent.SELL_TO_CLOSE and self.execution_environment == "PRODUCTION":
            tracker = self._protection_scope.get()
            if tracker is None or f"NSE:{record.trading_symbol}" not in tracker()[1]:
                raise KiteReconciliationError("KITE_MANAGED_PROTECTION_SELL_NOT_OWNED")
        self._require_fresh_quote(order.instrument_id)
        self._validate_price(order.limit_price, record.tick_size)
        if order.order_type is OrderType.STOP_LIMIT:
            self._validate_price(order.stop_price, record.tick_size)
            if order.side is OrderSide.BUY and order.limit_price < order.stop_price:
                raise BrokerRejected("buy stop-limit price must be at or above its trigger")
            if order.side is OrderSide.SELL and order.limit_price > order.stop_price:
                raise BrokerRejected("sell stop-limit price must be at or below its trigger")
        tag = self._order_tag(order.client_order_id)
        protective = order.trade_intent is TradeIntent.SELL_TO_CLOSE and self._protection_scope.get() is not None
        existing = [row for row in self._orders(essential=protective)
                    if isinstance(row, dict) and row.get("tag") == tag]
        if len(existing) > 1:
            raise KiteReconciliationError("KITE_DUPLICATE_CLIENT_TAG_FOUND")
        if existing:
            order_id = existing[0].get("order_id")
            if not isinstance(order_id, (str, int)) or not str(order_id):
                raise KiteReconciliationError("KITE_DUPLICATE_ORDER_ID_INVALID")
            return str(order_id)
        form: dict[str, str | int | float] = {
            "exchange": record.exchange,
            "tradingsymbol": record.trading_symbol,
            "transaction_type": order.side.value,
            "order_type": "SL" if order.order_type is OrderType.STOP_LIMIT else "LIMIT",
            "quantity": order.quantity,
            "product": "CNC",
            "validity": "DAY",
            "price": float(order.limit_price),
            "tag": tag,
        }
        if order.order_type is OrderType.STOP_LIMIT:
            form["trigger_price"] = float(order.stop_price)
        try:
            data = self._call("POST", "/orders/regular", "protection" if protective else "orders",
                              "submit India cash order",
                              form=form, essential=protective)
        except KiteConnectError as exc:
            if exc.status_code is None or exc.status_code >= 500:
                raise KiteAmbiguousSubmission(
                    "Kite submission outcome is unknown; reconcile the broker order book before retry") from None
            raise BrokerRejected("Kite rejected the order request") from None
        if not isinstance(data, dict) or not isinstance(data.get("order_id"), (str, int)):
            raise KiteAmbiguousSubmission(
                "Kite response did not confirm an order ID; reconcile before retry")
        return str(data["order_id"])

    def cancel_order(self, broker_order_id: str) -> None:
        self._require_connected()
        self._order_id(broker_order_id)
        self._call("DELETE", f"/orders/regular/{broker_order_id}", "orders", "cancel Kite order")

    def modify_order(self, broker_order_id: str, *, quantity: int | None = None,
                     limit_price: float | None = None, stop_price: float | None = None) -> None:
        self._require_connected()
        self._order_id(broker_order_id)
        form: dict[str, str | int | float] = {}
        if quantity is not None:
            if isinstance(quantity, bool) or quantity <= 0:
                raise ValueError("quantity must be positive")
            form["quantity"] = quantity
        if limit_price is not None:
            form["price"] = limit_price
        if stop_price is not None:
            form["trigger_price"] = stop_price
        if not form:
            raise ValueError("at least one order field must be modified")
        self._call("PUT", f"/orders/regular/{broker_order_id}", "orders", "modify Kite order", form=form)

    @property
    def order_updates(self):
        return self._stream.order_updates if self._stream is not None else None

    def monitor_order_status(self, broker_order_id: str, *,
                             allow_rest: bool) -> BrokerOrderStatus | None:
        if self._stream is not None and not allow_rest:
            return self._stream.order_status(broker_order_id)
        return self.authoritative_order_status(broker_order_id)

    def order_status(self, broker_order_id: str) -> BrokerOrderStatus:
        self._require_connected()
        self._order_id(broker_order_id)
        if self._stream is not None and self.stream_health().get("healthy"):
            cached = self._stream.order_status(broker_order_id)
            if cached is not None:
                return cached
        return self.authoritative_order_status(broker_order_id)

    def authoritative_order_status(self, broker_order_id: str) -> BrokerOrderStatus:
        self._require_connected()
        self._order_id(broker_order_id)
        data = self._call("GET", f"/orders/{broker_order_id}", "reconciliation", "read Kite order history")
        if not isinstance(data, list) or not data or not isinstance(data[-1], dict):
            raise KiteReconciliationError("KITE_ORDER_HISTORY_INVALID")
        return self._status(data[-1])

    def open_orders(self) -> tuple[BrokerOrderStatus, ...]:
        self._require_connected()
        rows = self._orders()
        result = []
        for row in rows:
            if not isinstance(row, dict):
                raise KiteReconciliationError("KITE_ORDER_ROW_INVALID")
            status = self._status(row)
            if status.status in {OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED,
                                 OrderStatus.CANCEL_PENDING}:
                result.append(status)
        return tuple(result)

    def all_orders(self) -> tuple[BrokerOrderStatus, ...]:
        """Return the current-session order book, including completed orders for recovery."""
        self._require_connected()
        rows = self._orders()
        if any(not isinstance(row, dict) for row in rows):
            raise KiteReconciliationError("KITE_ORDER_ROW_INVALID")
        return tuple(self._status(row) for row in rows)

    def trades(self) -> tuple[Mapping[str, Any], ...]:
        self._require_connected()
        data = self._call("GET", "/trades", "reconciliation", "reconcile Kite fills")
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise KiteReconciliationError("KITE_TRADE_RESPONSE_INVALID")
        # Raw provider responses are returned to in-memory reconciliation only.
        return tuple(data)

    def publisher_snapshot(self):
        """Read the broker order and trade books for manual confirmation reconciliation."""
        self._require_connected()
        orders = self._orders()
        if any(not isinstance(row, dict) for row in orders):
            raise KiteReconciliationError("KITE_ORDER_ROW_INVALID")
        return orders, list(self.trades()), self._personal_symbols

    def stream_quote(self, instrument_id: str):
        record = self._verified_instrument(instrument_id)
        if self._stream is None or not self.stream_health().get("healthy"):
            return None
        return self._stream.quote(record.instrument_token, max_age_seconds=30)

    def quote(self, instrument_id: str) -> Mapping[str, Any]:
        self._require_connected()
        record = self._verified_instrument(instrument_id)
        if self._stream is not None and self.stream_health().get("healthy"):
            cached = self._stream.quote(record.instrument_token,
                max_age_seconds=self._max_quote_age.total_seconds())
            if cached is not None:
                return {"instrument_token": cached.instrument_token,
                        "last_price": cached.last_price,
                        "timestamp": cached.timestamp.isoformat(),
                        "data_source": "kite_websocket"}
        # REST remains the bounded fallback for protection/reconciliation while a
        # stream outage blocks all new entries at the execution-service boundary.
        data = self._call("GET", "/quote", "quote", "read Kite exchange quote snapshot",
                          query={"i": f"{record.exchange}:{record.trading_symbol}"})
        if not isinstance(data, dict):
            raise KiteReconciliationError("KITE_QUOTE_RESPONSE_INVALID")
        key = f"{record.exchange}:{record.trading_symbol}"
        value = data.get(key)
        if not isinstance(value, dict) or isinstance(value.get("last_price"), bool) \
                or not isinstance(value.get("last_price"), (int, float)) \
                or not math.isfinite(float(value["last_price"])):
            raise KiteReconciliationError("KITE_QUOTE_VALUE_INVALID")
        timestamp = value.get("timestamp")
        if isinstance(timestamp, str):
            try:
                return {**value, "timestamp": parse_kite_timestamp(timestamp).isoformat()}
            except ValueError:
                raise KiteReconciliationError("KITE_QUOTE_TIMESTAMP_INVALID") from None
        return value

    def cutoff_manifest_covers(self, at: datetime) -> bool:
        day = at.astimezone(ZoneInfo("Asia/Kolkata")).date()
        return (self._continuous_cutoffs is not None
                and self._continuous_cutoffs.valid_from <= day <= self._continuous_cutoffs.valid_through)

    def continuous_close_at(self, instrument_id: str, at: datetime) -> datetime | None:
        record = self._verified_instrument(instrument_id)
        if self._continuous_cutoffs is None:
            return None
        day = at.astimezone(ZoneInfo("Asia/Kolkata")).date()
        return self._continuous_cutoffs.close_at(record.trading_symbol, day)

    def instrument_market_status(self, instrument_id: str) -> MarketStatus:
        status = self.market_status("IN")
        if self.execution_environment != "PRODUCTION":
            return status
        close = self.continuous_close_at(instrument_id, status.as_of)
        if close is None:
            return MarketStatus("IN", False, status.as_of, "CONTINUOUS_CUTOFF_UNVERIFIED")
        if status.as_of >= close:
            return MarketStatus("IN", False, status.as_of, "CONTINUOUS_TRADING_CLOSED")
        return status

    def market_status(self, market: str) -> MarketStatus:
        if market != "IN":
            raise ValueError("Kite adapter only supports India market")
        return self._market_status(market)

    def _orders(self, *, essential: bool = False) -> list[object]:
        data = self._call("GET", "/orders", "protection" if essential else "reconciliation",
                          "reconcile Kite order book", essential=essential)
        if not isinstance(data, list):
            raise KiteReconciliationError("KITE_ORDERBOOK_INVALID")
        return data

    def tick_size(self, instrument_id: str) -> float:
        """Return the verified instrument tick for price-safe protective orders."""
        return float(self._verified_instrument(instrument_id).tick_size)

    def request_budget_status(self) -> Mapping[str, Any]:
        reader = getattr(self._client, "request_budget_status", None)
        if not callable(reader):
            raise KiteReconciliationError("KITE_REQUEST_BUDGET_STATUS_UNAVAILABLE")
        status = reader()
        if not isinstance(status, Mapping):
            raise KiteReconciliationError("KITE_REQUEST_BUDGET_STATUS_INVALID")
        return status

    @contextmanager
    def managed_protection(self, ownership):
        """Apply the coordinator's current durable managed-order/episode ownership."""
        token = self._protection_scope.set(ownership)
        try:
            yield
        finally:
            self._protection_scope.reset(token)

    @contextmanager
    def ordinary_request_budget(self):
        token = self._protection_scope.set(None)
        try:
            yield
        finally:
            self._protection_scope.reset(token)

    def _call(self, method: str, endpoint: str, category: str, purpose: str,
              *, query: Mapping[str, str | int] | None = None,
              form: Mapping[str, str | int | float] | None = None,
              essential: bool = False) -> object:
        ownership = self._protection_scope.get()
        if ownership is not None:
            order_ids, symbols, uncertain = ownership()
            if method == "GET" and endpoint in {"/orders", "/trades", "/portfolio/positions",
                                                  "/portfolio/holdings", "/user/margins/equity"}:
                essential = bool(order_ids or symbols or uncertain)
            elif method == "GET" and endpoint == "/quote":
                essential = bool(query and query.get("i") in symbols)
            elif (method == "GET" and endpoint.startswith("/orders/")
                  or method in {"DELETE", "PUT"} and endpoint.startswith("/orders/regular/")):
                if endpoint.rsplit("/", 1)[-1] not in order_ids:
                    raise KiteReconciliationError("KITE_MANAGED_PROTECTION_ORDER_NOT_OWNED")
                if method == "PUT" and (not form or set(form) != {"price"}):
                    raise KiteReconciliationError("KITE_PROTECTION_MODIFY_PRICE_ONLY")
                essential = True
            elif method == "POST" and endpoint == "/orders/regular" and form:
                if form.get("transaction_type") != "SELL" or (
                        f"NSE:{form.get('tradingsymbol')}" not in symbols):
                    raise KiteReconciliationError("KITE_MANAGED_PROTECTION_SELL_NOT_OWNED")
                essential = True
        if essential:
            category = "protection"
        try:
            return self._client.api_request_json(method=method, endpoint=endpoint,
                category=category, purpose=purpose, query=query, form=form,
                essential=essential)
        except KiteConnectError:
            raise
        except (TimeoutError, ConnectionError, OSError):
            if method == "POST":
                raise KiteAmbiguousSubmission("Kite submit outcome is unknown; reconcile before retry") from None
            raise KiteReconciliationError("KITE_CONNECTION_FAILED") from None

    def _require_connected(self) -> None:
        if not self._connected:
            raise BrokerDisconnected("Kite adapter is disconnected")

    def _verified_instrument(self, instrument_id: str) -> KiteInstrumentRecord:
        record = self._instruments.get(instrument_id)
        # Initial pilot is deliberately NSE cash equities only. BSE remains blocked
        # until its own official calendar evidence and mappings are reviewed.
        if record is None or record.exchange != "NSE" \
                or record.segment != "NSE" \
                or record.instrument_type != "EQ" or record.lot_size != 1:
            raise BrokerRejected("instrument is not a verified NSE cash equity")
        return record

    @staticmethod
    def _status(row: Mapping[str, Any]) -> BrokerOrderStatus:
        order_id = str(row.get("order_id") or "")
        if not order_id:
            raise KiteReconciliationError("KITE_ORDER_ID_MISSING")
        raw_status = str(row.get("status") or "").upper()
        filled = KiteBrokerAdapter._integer(row.get("filled_quantity", 0), "KITE_FILL_QUANTITY_INVALID")
        quantity = KiteBrokerAdapter._integer(row.get("quantity", 0), "KITE_ORDER_QUANTITY_INVALID")
        status = _STATUS.get(raw_status)
        if status is OrderStatus.ACCEPTED and 0 < filled < quantity:
            status = OrderStatus.PARTIALLY_FILLED
        if status is None:
            raise KiteReconciliationError("KITE_ORDER_STATUS_UNKNOWN")
        average = row.get("average_price")
        average_price = None if average in (None, 0, 0.0) else KiteBrokerAdapter._number(
            average, "KITE_AVERAGE_FILL_PRICE_INVALID")
        tag = row.get("tag")
        client_id = str(tag or "")
        error = "broker rejected order" if status is OrderStatus.REJECTED else None
        return BrokerOrderStatus(order_id, client_id, status, quantity, filled, average_price,
                                 error, raw_status, updated_at=KiteBrokerAdapter.order_timestamp(row))

    @staticmethod
    def order_timestamp(row: Mapping[str, Any]) -> datetime | None:
        value = (row.get("exchange_update_timestamp") or row.get("exchange_timestamp")
                 or row.get("order_timestamp"))
        if value is None:
            return None
        try:
            return parse_kite_timestamp(value)
        except (TypeError, ValueError):
            raise KiteReconciliationError("KITE_ORDER_TIMESTAMP_INVALID") from None

    @staticmethod
    def _order_tag(client_order_id: str) -> str:
        return "c" + hashlib.sha256(client_order_id.encode("utf-8")).hexdigest()[:19]

    @staticmethod
    def _order_id(value: str) -> None:
        if not isinstance(value, str) or not value.isdigit() or len(value) > 24:
            raise ValueError("broker order ID is invalid")

    @staticmethod
    def _number(value: object, code: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)):
            raise KiteReconciliationError(code)
        return float(value)

    @staticmethod
    def _integer(value: object, code: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise KiteReconciliationError(code)
        return value

    @classmethod
    def _validate_price(cls, value: float | None, tick_size: float) -> None:
        if value is None:
            raise BrokerRejected("limit and trigger prices are required")
        price = cls._number(value, "KITE_ORDER_PRICE_INVALID")
        if price <= 0 or tick_size <= 0 or not math.isclose(
                price / tick_size, round(price / tick_size), rel_tol=1e-8, abs_tol=1e-8):
            raise BrokerRejected("order price must be positive and aligned to exchange tick size")

    def _require_fresh_quote(self, instrument_id: str) -> None:
        quote = self.quote(instrument_id)
        raw_timestamp = quote.get("timestamp")
        if not isinstance(raw_timestamp, str) or not raw_timestamp.strip():
            raise BrokerRejected("Kite quote timestamp is missing")
        try:
            quote_at = parse_kite_timestamp(raw_timestamp.strip())
        except ValueError:
            raise BrokerRejected("Kite quote timestamp is invalid") from None
        now = self._clock()
        if not isinstance(now, datetime) \
                or now.tzinfo is None or now.utcoffset() is None:
            raise BrokerRejected("quote and system timestamps must be timezone-aware")
        self._require_recent_timestamp(quote_at, now, "Kite exchange quote")
        if self._quote_timestamp is not None:
            observer_at = self._quote_timestamp(instrument_id)
            if not isinstance(observer_at, datetime) or observer_at.tzinfo is None \
                    or observer_at.utcoffset() is None:
                raise BrokerRejected("independent quote timestamp must be timezone-aware")
            self._require_recent_timestamp(observer_at, now, "independent quote")

    def _require_recent_timestamp(self, timestamp: datetime, now: datetime, source: str) -> None:
        age = now.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)
        if age < timedelta(0) or age > self._max_quote_age:
            raise BrokerRejected(f"{source} is stale or timestamped in the future")

