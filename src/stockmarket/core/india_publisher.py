"""Prepare an India cash-equity handoff for confirmation in Kite."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from html import escape
from typing import Any, Mapping


def publisher_tag(approval_id: str, *, sell: bool = False) -> str:
    return ("ms" if sell else "mp") + hashlib.sha256(approval_id.encode()).hexdigest()[:18]


def verified_entry_fills(
    approval: Mapping[str, Any], orders: list[Mapping[str, Any]], trades: list[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    """Match a Publisher buy to the order book and its actual trade records."""
    return _verified_fills(approval, orders, trades, sell=False)


def _verified_fills(approval, orders, trades, *, sell):
    side = "SELL" if sell else "BUY"
    matching = [row for row in orders if row.get("tag") == publisher_tag(approval["approval_id"], sell=sell)]
    if not matching:
        return ()
    if len(matching) != 1:
        raise ValueError("Duplicate Publisher order tag")
    order = matching[0]
    if (not order.get("order_id") or order.get("exchange") != "NSE"
            or order.get("tradingsymbol") != approval["symbol"]
            or order.get("transaction_type") != side or order.get("product") != "CNC"
            or order.get("quantity") != approval["quantity"]):
        raise ValueError("Publisher order differs from approved entry")
    fills = tuple(row for row in trades if row.get("order_id") == order["order_id"])
    identities = set()
    limit = Decimal(str(approval["limit_price"]))
    for fill in fills:
        identity = fill.get("trade_id")
        price = Decimal(str(fill["average_price"]))
        quantity = fill.get("quantity")
        if (not identity or identity in identities or fill.get("exchange") != "NSE"
                or fill.get("tradingsymbol") != approval["symbol"]
                or fill.get("transaction_type") != side or fill.get("product") != "CNC"
                or type(quantity) is not int or quantity <= 0
                or not price.is_finite() or price <= 0
                or (price < limit if sell else price > limit)):
            raise ValueError("Publisher trade attribution is ambiguous")
        identities.add(identity)
    total = sum(fill["quantity"] for fill in fills)
    if total != order.get("filled_quantity") or total > approval["quantity"]:
        raise ValueError("Publisher order and trade quantities differ")
    return fills


def publisher_reconciliation(
    approval, orders, trades, *, personal_symbols, stop_order_id=None,
    exit_limit=None, confirmed_charges=None,
):
    """Derive ownership and P&L from same-session broker evidence without placing orders."""
    symbol = approval["symbol"]
    if symbol in personal_symbols:
        raise ValueError("Publisher cannot manage personal holdings")
    buys = verified_entry_fills(approval, orders, trades)
    bought = sum(row["quantity"] for row in buys)
    sells = ()
    sale_tag = publisher_tag(approval["approval_id"], sell=True)
    sale_exists = any(row.get("tag") == sale_tag for row in orders)
    if any(row.get("exchange") == "NSE" and row.get("tradingsymbol") == symbol
           and row.get("transaction_type") == "SELL" and row.get("tag") != sale_tag
           and row.get("filled_quantity", 0) for row in orders):
        raise ValueError("Unattributed SELL fills require operator reconciliation")
    if sale_exists:
        if exit_limit is None or not bought:
            raise ValueError("Publisher SELL has no verified BUY or stored exit limit")
        sells = _verified_fills(approval | {"quantity": bought, "limit_price": exit_limit},
                                orders, trades, sell=True)
    remaining = bought - sum(row["quantity"] for row in sells)
    active_sales = any(row.get("exchange") == "NSE" and row.get("tradingsymbol") == symbol
                       and row.get("transaction_type") == "SELL"
                       and row.get("status") not in {"COMPLETE", "REJECTED", "CANCELLED"}
                       for row in orders)
    buy_open = any(row.get("tag") == publisher_tag(approval["approval_id"])
                   and row.get("status") not in {"COMPLETE", "REJECTED", "CANCELLED"} for row in orders)
    trigger = (approval.get("risk_snapshot") or {}).get("stop_loss")
    protected = bool(stop_order_id and trigger is not None and verified_protective_stop(
        symbol=symbol, order_id=stop_order_id, remaining_quantity=remaining,
        stop_trigger=Decimal(str(trigger)), orders=orders, personal_symbols=personal_symbols))
    gross = net = None
    if bought and remaining == 0 and not buy_open:
        def turnover(fills):
            return sum(Decimal(str(row["average_price"])) * row["quantity"] for row in fills)
        gross = turnover(sells) - turnover(buys)
        if confirmed_charges is not None:
            charges = Decimal(str(confirmed_charges))
            if not charges.is_finite() or charges < 0:
                raise ValueError("Invalid confirmed charges")
            net = gross - charges
    return {"bought": bought, "remaining": remaining, "protected": protected,
            "buy_trade_ids": [row["trade_id"] for row in buys],
            "sell_trade_ids": [row["trade_id"] for row in sells],
            "sell_available": bool(remaining and not active_sales and not buy_open and not sale_exists),
            "gross_pnl": float(gross) if gross is not None else None,
            "actual_net_pnl": float(net) if net is not None else None}


def verified_protective_stop(
    *, symbol: str, order_id: str, remaining_quantity: int, stop_trigger: Decimal,
    orders: list[Mapping[str, Any]], personal_symbols: frozenset[str],
) -> bool:
    """Verify a manually placed stop against the current broker order book."""
    if (symbol in personal_symbols or remaining_quantity <= 0
            or not stop_trigger.is_finite() or stop_trigger <= 0):
        return False
    active = [
        order for order in orders
        if order.get("exchange") == "NSE" and order.get("tradingsymbol") == symbol
        and order.get("transaction_type") == "SELL"
        and str(order.get("status", "")).upper() not in {"COMPLETE", "CANCELLED", "REJECTED"}
    ]
    if len(active) != 1:
        return False
    stop = active[0]
    try:
        trigger = Decimal(str(stop["trigger_price"]))
        price = Decimal(str(stop["price"]))
    except (KeyError, ArithmeticError):
        return False
    return (
        stop.get("order_id") == order_id and stop.get("product") == "CNC"
        and stop.get("order_type") == "SL" and stop.get("status") == "TRIGGER PENDING"
        and stop.get("pending_quantity") == remaining_quantity
        and trigger.is_finite() and trigger == stop_trigger and price.is_finite() and 0 < price <= trigger
    )


def sell_confirmation_form(approval, orders, trades, *, publisher_key, personal_symbols,
                           exit_limit, expires_at, now):
    """Prepare a manual exit only after verified fills and no competing sale."""
    if now >= expires_at:
        raise ValueError("Publisher exit confirmation expired")
    reconciliation = publisher_reconciliation(
        approval, orders, trades, personal_symbols=personal_symbols)
    price = Decimal(str(exit_limit))
    if not reconciliation["sell_available"] or not price.is_finite() or price <= 0:
        raise ValueError("Publisher SELL is unavailable or conflicts with a broker order")
    return _confirmation_form(publisher_key, [{
        "exchange": "NSE", "tradingsymbol": approval["symbol"], "transaction_type": "SELL",
        "order_type": "LIMIT", "product": "CNC", "validity": "DAY", "variety": "regular",
        "quantity": reconciliation["remaining"], "price": float(price),
        "readonly": True, "tag": publisher_tag(approval["approval_id"], sell=True),
    }])


def _confirmation_form(publisher_key, basket):
    if not publisher_key.strip():
        raise ValueError("A Kite Publisher app key is required")
    return (
        '<form method="post" target="_blank" action="https://kite.zerodha.com/connect/basket">'
        f'<input type="hidden" name="api_key" value="{escape(publisher_key, quote=True)}">'
        f'<input type="hidden" name="data" value="{escape(json.dumps(basket), quote=True)}">'
        '<button type="submit">Accept and review in Zerodha</button></form>'
    )


def entry_confirmation_form(
    approval: Mapping[str, Any], *, publisher_key: str, now: datetime,
) -> str:
    """Render one explicit browser action from a fresh, risk-checked entry."""
    expires = datetime.fromisoformat(approval["expires_at"])
    if expires <= now or approval.get("status") != "PENDING":
        raise ValueError("Publisher entry requires a current pending approval")
    instrument_id = approval["instrument_id"]
    symbol = approval["symbol"]
    if instrument_id != f"XNSE:{symbol}" or approval.get("side") != "BUY":
        raise ValueError("Publisher entry requires an NSE cash-equity buy")
    quantity = approval["quantity"]
    price = Decimal(str(approval["limit_price"]))
    if (type(quantity) is not int or quantity < 1 or not price.is_finite()
            or price <= 0 or price * quantity > 5000):
        raise ValueError("Publisher entry requires a valid quantity and limit within INR 5,000")
    if not publisher_key.strip():
        raise ValueError("A Kite Publisher app key is required")
    order_type = approval.get("order_type", "LIMIT")
    if order_type not in {"LIMIT", "STOP_LIMIT"}:
        raise ValueError("Unsupported Publisher order type")
    tag = publisher_tag(approval["approval_id"])
    basket = [{
        "exchange": "NSE", "tradingsymbol": symbol, "transaction_type": "BUY",
        "order_type": "SL" if order_type == "STOP_LIMIT" else "LIMIT",
        "product": "CNC", "validity": "DAY",
        "variety": "regular", "quantity": quantity, "price": float(price),
        "readonly": True, "tag": tag,
    }]
    if order_type == "STOP_LIMIT":
        trigger = Decimal(str(approval["stop_price"]))
        if not trigger.is_finite() or not 0 < trigger <= price:
            raise ValueError("Invalid Publisher stop-limit trigger")
        basket[0]["trigger_price"] = float(trigger)
    return _confirmation_form(publisher_key, basket)
