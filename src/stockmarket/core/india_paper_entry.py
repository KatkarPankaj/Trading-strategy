"""Fill-time checks for the India experimental paper simulator."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .data.provider import DataProviderError, interval_delta
from .data.quality import completed_intraday_bars
from .ai.trading_plan import TradingPlan
from .india_charges import estimate_cnc_leg, paper_entry_economics
from .models import TradeIntent
from .trade_proposals import TradeProposalService


class IndiaPaperEntryCheck:
    def __init__(self, *, store, signals, provider, instruments, markets, clock,
                 validity, flatten_minutes, slippage_bps, risk_cutoff=None,
                 market="IN", fee_estimator=None, minimum_net_reward_risk=0.0,
                 stop_stress_bps=0.0, remaining_daily_loss=None, use_stressed_reward_risk=False,
                 entry_book=None, entry_permission=None):
        self.store, self.signals, self.provider = store, signals, provider
        self.instruments, self.markets, self.clock = instruments, markets, clock
        self.validity, self.flatten_minutes = validity, flatten_minutes
        self.slippage = slippage_bps / 10_000
        self.risk_cutoff = risk_cutoff
        self.minimum_net_reward_risk = minimum_net_reward_risk
        self.stop_stress_bps = stop_stress_bps
        self.use_stressed_reward_risk = use_stressed_reward_risk
        self.reward_risk_metric = "stressed_net_reward_risk" if use_stressed_reward_risk else "net_reward_risk"
        self.remaining_daily_loss = remaining_daily_loss
        self.market = market
        self.direct_risk_budget = None
        self.direct_watch_current = None
        self.entry_book = entry_book
        self.entry_permission = entry_permission
        self.preload_watch_candles = False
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
        if self.entry_permission is not None and (reason := self.entry_permission()):
            return reason
        now = self.clock()
        if order.strategy == "ai_plan":
            candidate = self._ai_candidate(order)
            if candidate is None:
                return "AI_PLAN_PROVENANCE_UNAVAILABLE"
            try:
                plan = TradingPlan.model_validate(candidate["plan"])
            except (ValueError, KeyError):
                return "AI_PLAN_PROVENANCE_UNAVAILABLE"
            if now >= plan.expires_at:
                return "AI_PLAN_EXPIRED"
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

    def _ai_candidate(self, order):
        stored = self.store.signal_generations.get_by_signal(str(order.signal_id))
        if stored is None or stored.get("instrument_id") != order.instrument_id:
            return None
        return stored["payload"].get("ai_shortlist")

    def prepare_watch_candles(self, order):
        if not self.preload_watch_candles or not self.applies(order) or order.strategy != "ai_plan":
            return None
        candidate = self._ai_candidate(order)
        if not candidate or candidate.get("original_decision") != "WATCH" or self.deadline_reason(order):
            return None
        at = self.clock()
        try:
            return self.provider.get_ohlcv(self.instruments[order.instrument_id], "5m",
                                           at - timedelta(hours=6), at)
        except DataProviderError:
            return None

    def __call__(self, order, anticipated_fill, trigger_quote, *, watch_candles=None):
        if not self.applies(order):
            return None
        reason = self.deadline_reason(order)
        if reason or anticipated_fill is None:
            if reason:
                self.record(order, reason)
            return reason
        reason = self._validate(order, anticipated_fill, trigger_quote, watch_candles=watch_candles)
        self.record(order, reason or "PENDING_ENTRY_REVALIDATED", anticipated_fill)
        return reason

    def _validate(self, order, fill, trigger_quote, *, watch_candles=None):
        now = self.clock()
        original = self.store.signals.get(str(order.signal_id)) if order.signal_id else None
        strategy = self.signals.strategies.get(order.strategy)
        if original is None or strategy is None or original["instrument_id"] != order.instrument_id:
            return "PENDING_ENTRY_ORIGINAL_SIGNAL_UNAVAILABLE"
        sell_side_factor = 1.0
        try:
            signal = TradeProposalService._signal_from_row(original)
        except (KeyError, TypeError, ValueError):
            return "PENDING_ENTRY_ORIGINAL_SIGNAL_UNAVAILABLE"
        buy = order.trade_intent is TradeIntent.BUY
        if self.direct_risk_budget is not None and order.strategy == "ai_plan":
            return self._validate_direct(order, signal, fill, buy, watch_candles=watch_candles)
        lower, upper = ((signal.stop_loss, signal.take_profit) if buy
                        else (signal.take_profit, signal.stop_loss))
        if lower is None or upper is None or not lower < fill < upper:
            return "PENDING_ENTRY_PRICE_OUTSIDE_PROTECTION"
        instrument = self.instruments[order.instrument_id]
        try:
            interval = strategy.config.interval
            step = interval_delta(interval)
            window = max(timedelta(days=1), step * (strategy.config.volume_ma_window + 2))
            start = now - window
            if self.entry_book is not None:
                session = self.signals.sessions[self.market]
                local_day = now.astimezone(session.zone).date()
                start = max(start, datetime.combine(local_day, session.market_open, session.zone))
            bars = self.provider.get_ohlcv(instrument, interval, start, now)
            bars = completed_intraday_bars(bars, interval, now)
            if bars.empty:
                return "PENDING_ENTRY_STRATEGY_DATA_UNAVAILABLE"
            if order.strategy == "ai_plan" or self.use_stressed_reward_risk:
                if self.entry_book is not None:
                    try:
                        quote = self.entry_book(instrument, buy=buy, quantity=order.remaining_quantity)
                    except DataProviderError as exc:
                        return getattr(exc, "issues", (exc.code,))[0]
                    now = self.clock()
                else:
                    quote = self.provider.get_quote(instrument)
                if self.market == "IN" and (quote.bid is None or quote.ask is None):
                    return "PENDING_ENTRY_EXECUTABLE_BOOK_UNAVAILABLE"
                if quote.bid is not None and quote.ask is not None:
                    if not 0 < quote.bid <= quote.ask:
                        return "PENDING_ENTRY_EXECUTABLE_BOOK_UNAVAILABLE"
                    half_spread = (quote.ask - quote.bid) / (quote.ask + quote.bid)
                    if self.entry_book is None:
                        sell_side_factor = 1 - half_spread if buy else 1 + half_spread
            if order.strategy == "ai_plan":
                candidate = self._ai_candidate(order)
                if self.entry_book is not None:
                    from .ai.relative_plan import watch_condition

                    if (candidate.get("original_decision") != "WATCH" or self.direct_watch_current is None
                            or not self.direct_watch_current(candidate, now)):
                        return "AI_WATCH_INVALIDATED_OR_SUPERSEDED"
                    if blocker := watch_condition(candidate, bars, self.signals.sessions[self.market], now):
                        return blocker
                plan = TradingPlan.model_validate(candidate["plan"])
                plan = strategy.with_profit_target(instrument, plan, "LONG" if buy else "SHORT")
                if plan is None:
                    return "AI_PLAN_TARGET_REQUIRED"
                reason = plan.entry_blocker(
                    direction="LONG" if buy else "SHORT", now=now, cutoff=plan.expires_at,
                    quote_at=quote.timestamp, last=quote.price, executable=fill,
                    quote_limit=strategy.config.max_bar_age, close=float(bars.close.iloc[-1]),
                    close_at=bars.index[-1].to_pydatetime(), bar_interval=step)
                if reason:
                    return reason
                if not buy and instrument.shortable is not True:
                    return "AI_PLAN_SHORT_UNAVAILABLE"
                if (candidate.get("direction") != ("LONG" if buy else "SHORT")
                        or plan.stop != signal.stop_loss or plan.target != signal.take_profit):
                    return "AI_PLAN_PROVENANCE_MISMATCH"
                fresh = signal
            else:
                fresh = strategy.evaluate(instrument, bars, self.signals.sessions[self.market], as_of=now)
        except (DataProviderError, ValueError, KeyError, TypeError, AttributeError):
            return "PENDING_ENTRY_STRATEGY_DATA_UNAVAILABLE"
        if (fresh.intent is not order.trade_intent or fresh.entry_price is None
                or (trigger_quote < fresh.entry_price if buy else trigger_quote > fresh.entry_price)):
            return "PENDING_ENTRY_STRATEGY_INVALIDATED"
        estimate = paper_entry_economics(
            order.remaining_quantity, fill, signal.take_profit * sell_side_factor,
            signal.stop_loss * sell_side_factor, buy=buy,
            slippage=self.slippage, fee_estimator=self.fee_estimator, stop_stress_bps=self.stop_stress_bps)
        if estimate["net_pnl"] <= 0:
            return "PENDING_ENTRY_NOT_PROFITABLE"
        if estimate[self.reward_risk_metric] < self.minimum_net_reward_risk:
            return "PENDING_ENTRY_NET_REWARD_RISK_TOO_LOW"
        if (self.remaining_daily_loss is not None
                and estimate["stressed_net_stop_loss"] > self.remaining_daily_loss(now)):
            return "PENDING_ENTRY_DAILY_LOSS_BUDGET_EXCEEDED"
        return None

    def _validate_direct(self, order, signal, fill, buy, *, watch_candles=None):
        instrument = self.instruments[order.instrument_id]
        try:
            candidate = self._ai_candidate(order)
            plan = TradingPlan.model_validate(candidate["plan"])
            quote = self.provider.get_quote(instrument)
            at = self.clock()
            direction = "LONG" if buy else "SHORT"
            if (candidate.get("decision") != ("BUY" if buy else "SHORT")
                    or candidate.get("direction") != direction or plan.stop != signal.stop_loss
                    or (not buy and instrument.shortable is not True)):
                return "AI_PLAN_PROVENANCE_MISMATCH"
            target = signal.take_profit
            if target is None or not instrument.is_valid_price(target):
                return "AI_PLAN_TARGET_REQUIRED"
            plan = plan.model_copy(update={"target": target})
            if not min(plan.stop, target) < fill < max(plan.stop, target):
                return "PENDING_ENTRY_PRICE_OUTSIDE_PROTECTION"
            if quote.provider != "upstox" or not quote.bid or not quote.ask or not 0 < quote.bid <= quote.ask:
                return "PENDING_ENTRY_EXECUTABLE_BOOK_UNAVAILABLE"
            blocker = plan.entry_blocker(direction=direction, now=at, cutoff=plan.expires_at,
                                         quote_at=quote.timestamp, last=quote.price, executable=fill,
                                         quote_limit=timedelta(seconds=30))
            if blocker:
                return blocker
            if candidate.get("original_decision") == "WATCH":
                from .ai.relative_plan import watch_condition

                if self.direct_watch_current is not None and not self.direct_watch_current(candidate, at):
                    return "AI_WATCH_INVALIDATED_OR_SUPERSEDED"
                bars = watch_candles if self.preload_watch_candles else self.provider.get_ohlcv(
                    instrument, "5m", at - timedelta(hours=6), at)
                if bars is None:
                    return "PENDING_ENTRY_STRATEGY_DATA_UNAVAILABLE"
                if blocker := watch_condition(candidate, bars, self.signals.sessions[self.market], at):
                    return blocker
            spread = (quote.ask - quote.bid) / (quote.ask + quote.bid)
            factor = 1 - spread if buy else 1 + spread
            costs = paper_entry_economics(
                order.remaining_quantity, fill, target * factor, plan.stop * factor,
                buy=buy, slippage=self.slippage, fee_estimator=self.fee_estimator,
                stop_stress_bps=self.stop_stress_bps)
            if costs["net_pnl"] <= 0 or costs[self.reward_risk_metric] < self.minimum_net_reward_risk:
                return "PENDING_ENTRY_NET_PROFIT_POLICY_NOT_MET"
            if self.remaining_daily_loss is None:
                return "DIRECT_RISK_BUDGET_UNAVAILABLE"
            if costs["stressed_net_stop_loss"] > min(self.direct_risk_budget(), self.remaining_daily_loss(at)):
                return "PENDING_ENTRY_DAILY_OR_TRADE_LOSS_BUDGET_EXCEEDED"
        except (DataProviderError, ValueError, KeyError, TypeError, AttributeError):
            return "PENDING_ENTRY_STRATEGY_DATA_UNAVAILABLE"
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
