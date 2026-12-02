"""Fill-time checks for the India experimental paper simulator."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .data.provider import DataProviderError, interval_delta
from .data.quality import completed_intraday_bars
from .india_charges import estimate_cnc_leg
from .models import TradeIntent
from .trade_proposals import TradeProposalService


class IndiaPaperEntryCheck:
    def __init__(self, *, store, signals, provider, instruments, markets, clock,
                 validity, flatten_minutes, slippage_bps, risk_cutoff=None):
        self.store, self.signals, self.provider = store, signals, provider
        self.instruments, self.markets, self.clock = instruments, markets, clock
        self.validity, self.flatten_minutes = validity, flatten_minutes
        self.slippage = slippage_bps / 10_000
        self.risk_cutoff = risk_cutoff

    def applies(self, order):
        return order.instrument_id.startswith("XNSE:") and order.trade_intent is TradeIntent.BUY

    def deadline_reason(self, order):
        now = self.clock()
        if now >= order.timestamp + self.validity:
            return "PENDING_ENTRY_EXPIRED"
        session = self.signals.sessions.get("IN")
        if session is None or not self.markets.is_regular_session("IN", now):
            return "PENDING_ENTRY_SESSION_CLOSED"
        zone = ZoneInfo(session.timezone)
        day = now.astimezone(zone).date()
        calendar = self.markets.get("IN").calendar_for("XNSE")
        close = datetime.combine(day, calendar.close_time_on(day), zone)
        cutoff = min(datetime.combine(day, session.entry_cutoff, zone),
                     close - timedelta(minutes=self.flatten_minutes))
        if self.risk_cutoff is not None:
            cutoff = min(cutoff, datetime.combine(day, self.risk_cutoff, zone))
        if now >= cutoff:
            return "PENDING_ENTRY_CUTOFF_REACHED"
        return None

    def __call__(self, order, anticipated_fill, trigger_quote):
        if not self.applies(order):
            return None
        reason = self.deadline_reason(order)
        if reason or anticipated_fill is None:
            if reason:
                self.record(order, reason)
            return reason
        reason = self._validate(order, anticipated_fill, trigger_quote)
        self.record(order, reason or "PENDING_ENTRY_REVALIDATED", anticipated_fill)
        return reason

    def _validate(self, order, fill, trigger_quote):
        now = self.clock()
        original = self.store.signals.get(str(order.signal_id)) if order.signal_id else None
        strategy = self.signals.strategies.get(order.strategy)
        if original is None or strategy is None or original["instrument_id"] != order.instrument_id:
            return "PENDING_ENTRY_ORIGINAL_SIGNAL_UNAVAILABLE"
        try:
            signal = TradeProposalService._signal_from_row(original)
        except (KeyError, TypeError, ValueError):
            return "PENDING_ENTRY_ORIGINAL_SIGNAL_UNAVAILABLE"
        if signal.stop_loss is None or signal.take_profit is None or not signal.stop_loss < fill < signal.take_profit:
            return "PENDING_ENTRY_PRICE_OUTSIDE_PROTECTION"
        instrument = self.instruments[order.instrument_id]
        try:
            interval = strategy.config.interval
            step = interval_delta(interval)
            window = max(timedelta(days=1), step * (strategy.config.volume_ma_window + 2))
            bars = self.provider.get_ohlcv(instrument, interval, now - window, now)
            bars = completed_intraday_bars(bars, interval, now)
            if bars.empty:
                return "PENDING_ENTRY_STRATEGY_DATA_UNAVAILABLE"
            fresh = strategy.evaluate(instrument, bars, self.signals.sessions["IN"], as_of=now)
        except (DataProviderError, ValueError, KeyError, TypeError, AttributeError):
            return "PENDING_ENTRY_STRATEGY_DATA_UNAVAILABLE"
        if fresh.intent is not TradeIntent.BUY or fresh.entry_price is None or trigger_quote < fresh.entry_price:
            return "PENDING_ENTRY_STRATEGY_INVALIDATED"
        qty = order.remaining_quantity
        exit_price = signal.take_profit * (1 - self.slippage)
        fees = (estimate_cnc_leg(qty, fill, sell=False, delivery=False, conservative=False)
                + estimate_cnc_leg(qty, exit_price, sell=True, delivery=False, conservative=False))
        if (exit_price - fill) * qty <= fees:
            return "PENDING_ENTRY_NOT_PROFITABLE"
        return None

    def record(self, order, reason, anticipated_fill=None):
        now = self.clock()
        day = now.astimezone(ZoneInfo("Asia/Kolkata")).date()
        self.store.audit.append(
            "paper-entry-check", "INDIA_PAPER_ENTRY_REVALIDATION", "india_shadow",
            f"india-synthetic-shadow-{day}",
            {"instrument_id": order.instrument_id, "client_order_id": order.client_order_id,
             "reason": reason, "anticipated_fill": anticipated_fill}, timestamp=now)
