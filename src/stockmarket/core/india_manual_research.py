"""Local recommendations and an operator-entered journal for India research."""

from datetime import timedelta
from decimal import Decimal
import json

from .data.provider import DataProviderError
from .india_charges import estimate_cnc_leg
from .market_profiles import default_research_sessions
from .models import TradeIntent
from .strategies.orb_vwap import OrbVwapStrategy


JOURNAL_ID = "india-manual-journal"


def evaluate_watch(instrument, provider, markets, now, *, slippage_bps):
    row = {"symbol": instrument.symbol, "decision": "DATA_UNAVAILABLE"}
    if provider is None:
        return row
    try:
        quote = provider.get_quote(instrument)
        if not timedelta(0) <= now - quote.timestamp <= timedelta(seconds=60):
            return row
        bars = provider.get_ohlcv(instrument, "5m", now - timedelta(days=7), now)
        signal = OrbVwapStrategy().evaluate(
            instrument, bars, default_research_sessions(markets)["IN"], as_of=now)
    except (DataProviderError, ValueError, TypeError, KeyError):
        return row
    if signal.intent is not TradeIntent.BUY:
        return {**row, "decision": "HOLD", "detail": list(signal.reasons)}
    entry, target, stop = signal.entry_price, signal.take_profit, signal.stop_loss
    quantity = int(Decimal("5000") // Decimal(str(entry)))
    if not quantity:
        return {**row, "decision": "REJECT", "detail": "POSITION_LIMIT"}
    charges = (estimate_cnc_leg(quantity, entry, sell=False, delivery=False)
               + estimate_cnc_leg(quantity, target, sell=True, delivery=False))
    net = quantity * (target - entry) - charges - quantity * (entry + target) * slippage_bps / 10000
    return {**row, "decision": "BUY" if net > 0 and quote.price >= entry else
            ("REJECT" if net <= 0 else "HOLD"), "entry": entry, "quantity": quantity,
            "target": target, "stop_loss": stop, "estimated_charges": charges,
            "expected_net_pnl": round(net, 2), "data_source": provider.name}


def journal(audit):
    return [{"recorded_at": row["timestamp"], **json.loads(row["payload"])}
            for row in audit.entries(JOURNAL_ID)]


def record_fill(store, *, symbol, side, quantity, price, operator_reference):
    with store.db.transaction():
        rows = journal(store.audit)
        if any(row["reference"] == operator_reference for row in rows):
            raise ValueError("Fill reference already recorded")
        position = [row for row in rows if row["symbol"] == symbol]
        open_quantity = sum(row["quantity"] if row["side"] == "BUY" else -row["quantity"]
                            for row in position)
        if (side == "BUY" and open_quantity) or (side == "SELL" and quantity != open_quantity):
            raise ValueError("Record one BUY and its full closing SELL per position")
        fees = estimate_cnc_leg(quantity, price, sell=side == "SELL", delivery=False)
        net = None
        if side == "SELL":
            entry = next(row for row in reversed(position) if row["side"] == "BUY")
            net = round((price - entry["price"]) * quantity - fees - entry["estimated_charges"], 2)
        fill = {"symbol": symbol, "side": side, "quantity": quantity, "price": price,
                "reference": operator_reference, "provenance": "USER_ENTERED",
                "estimated_charges": fees, "estimated_net_pnl": net}
        store.audit.append("operator", "INDIA_MANUAL_FILL_RECORDED", "manual_fill", JOURNAL_ID, fill)
        return fill
