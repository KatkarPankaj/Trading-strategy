"""Fill-time checks for the India experimental paper simulator."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .data.provider import DataProviderError, interval_delta
from .data.quality import completed_intraday_bars
from .india_charges import estimate_cnc_leg, paper_entry_economics
from .models import TradeIntent
from .trade_proposals import TradeProposalService


class IndiaPaperEntryCheck:
    def __init__(self, *, store, signals, provider, instruments, markets, clock,
                 validity, flatten_minutes, slippage_bps, risk_cutoff=None,
                 market="IN", fee_estimator=None, minimum_net_reward_risk=0.0,
                 stop_stress_bps=0.0, remaining_daily_loss=None):
        self.store, self.signals, self.provider = store, signals, provider
        self.instruments, self.markets, self.clock = instruments, markets, clock
        self.validity, self.flatten_minutes = validity, flatten_minutes
        self.slippage = slippage_bps / 10_000
        self.risk_cutoff = risk_cutoff
        self.minimum_net_reward_risk = minimum_net_reward_risk
        self.stop_stress_bps = stop_stress_bps
        self.remaining_daily_loss = remaining_daily_loss
        self.market = market
        self.fee_estimator = fee_estimator or (lambda qty, price, sell: estimate_cnc_leg(
            qty, price, sell=sell, delivery=False, conservative=False))

    def applies(self, order):
        instrument = self.instruments.get(order.instrument_id)
        return (instrument is not None and instrument.market == self.market
                and (self.market != "IN" or instrument.exchange == "XNSE")
                and (order.trade_intent is TradeIntent.BUY or
                     (order.trade_intent is TradeIntent.SHORT_SELL
                      and (self.market == "US" or instrument.shortable is True))))

    def deadline_reason(self, order):
        now = self.clock()
        if now >= order.timestamp + self.validity:
            return "PENDING_ENTRY_EXPIRED"
        session = self.signals.sessions.get(self.market)
        if session is None or not self.markets.is_regular_session(self.market, now):
            return "PENDING_ENTRY_SESSION_CLOSED"
        zone = ZoneInfo(session.timezone)
        day = now.astimezone(zone).date()
        calendar = self.markets.get(self.market).calendar_for(self.instruments[order.instrument_id].exchange)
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
        buy = order.trade_intent is TradeIntent.BUY
        lower, upper = ((signal.stop_loss, signal.take_profit) if buy
                        else (signal.take_profit, signal.stop_loss))
        if lower is None or upper is None or not lower < fill < upper:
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
            fresh = strategy.evaluate(instrument, bars, self.signals.sessions[self.market], as_of=now)
        except (DataProviderError, ValueError, KeyError, TypeError, AttributeError):
            return "PENDING_ENTRY_STRATEGY_DATA_UNAVAILABLE"
        if (fresh.intent is not order.trade_intent or fresh.entry_price is None
                or (trigger_quote < fresh.entry_price if buy else trigger_quote > fresh.entry_price)):
            return "PENDING_ENTRY_STRATEGY_INVALIDATED"
        estimate = paper_entry_economics(
            order.remaining_quantity, fill, signal.take_profit, signal.stop_loss, buy=buy,
            slippage=self.slippage, fee_estimator=self.fee_estimator, stop_stress_bps=self.stop_stress_bps)
        if estimate["net_pnl"] <= 0:
            return "PENDING_ENTRY_NOT_PROFITABLE"
        if estimate["net_reward_risk"] < self.minimum_net_reward_risk:
            return "PENDING_ENTRY_NET_REWARD_RISK_TOO_LOW"
        if (self.remaining_daily_loss is not None
                and estimate["stressed_net_stop_loss"] > self.remaining_daily_loss(now)):
            return "PENDING_ENTRY_DAILY_LOSS_BUDGET_EXCEEDED"
        return None

    def record(self, order, reason, anticipated_fill=None):
        now = self.clock()
        day = now.astimezone(ZoneInfo("Asia/Kolkata" if self.market == "IN" else "America/New_York")).date()
        self.store.audit.append(
            "paper-entry-check", f"{'INDIA' if self.market == 'IN' else 'US'}_PAPER_ENTRY_REVALIDATION",
            f"{'india' if self.market == 'IN' else 'us'}_shadow",
            f"{'india' if self.market == 'IN' else 'us'}-synthetic-shadow-{day}",
            {"instrument_id": order.instrument_id, "client_order_id": order.client_order_id,
             "reason": reason, "anticipated_fill": anticipated_fill}, timestamp=now)
