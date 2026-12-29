"""Adapt a persisted AI plan to the existing paper signal and proposal lifecycle."""

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite
from zoneinfo import ZoneInfo

from ..ai.trading_plan import TradingPlan
from ..models import AssetClass, Signal, SignalSide, TradeIntent
from .base import StrategyMetadata
from .orb_vwap import OrbVwapConfig, _tick_price


class AIPlanStrategy:
    name = "ai_plan"
    metadata = StrategyMetadata(version="1.0.0", supported_markets=frozenset({"IN", "US"}),
                                supported_asset_classes=frozenset({AssetClass.EQUITY}))
    version = metadata.version

    def __init__(self, slippage_bps=20, *, require_profit_exit=False, fallback_reward_risk=2.5):
        self.config = OrbVwapConfig()
        self.slippage = slippage_bps / 10_000
        self.require_profit_exit = require_profit_exit
        if not isfinite(fallback_reward_risk) or fallback_reward_risk < 0:
            raise ValueError("Fallback target reward-to-risk must be finite and nonnegative")
        self.fallback_reward_risk = fallback_reward_risk

    def evaluate(self, instrument, bars, session, *, as_of, candidate=None, quote=None):
        at = bars.index[-1].to_pydatetime()

        def hold(reason):
            return Signal(instrument.instrument_id, instrument.symbol, at, self.name, SignalSide.HOLD,
                          reasons=(reason,))

        if not candidate or not candidate.get("plan") or quote is None:
            return hold((candidate or {}).get("relative_validation") or "AI_PLAN_EVIDENCE_UNAVAILABLE")
        plan = TradingPlan.model_validate(candidate["plan"])
        direction = candidate.get("direction")
        if direction not in {"LONG", "SHORT"} or (direction == "SHORT" and instrument.shortable is not True):
            return hold("AI_PLAN_DIRECTION_UNAVAILABLE")
        if not session.is_before_entry_cutoff(as_of):
            return hold("AI_PLAN_ENTRY_CUTOFF")
        buy = direction == "LONG"
        plan = self.with_profit_target(instrument, plan, direction)
        if plan is None:
            return hold("AI_PLAN_TARGET_REQUIRED")
        book = quote.ask if buy else quote.bid
        if instrument.market == "IN" and (quote.bid is None or quote.ask is None):
            return hold("AI_PLAN_BOOK_UNAVAILABLE")
        reference = quote.price if book is None else book
        day = as_of.astimezone(ZoneInfo(instrument.timezone)).date()
        reason = plan.entry_blocker(
            direction=direction, now=as_of, cutoff=datetime.combine(day, session.entry_cutoff, session.zone),
            quote_at=quote.timestamp, last=quote.price,
            executable=reference * (1 + self.slippage if buy else 1 - self.slippage),
            quote_limit=self.config.max_bar_age, close=float(bars.close.iloc[-1]), close_at=at,
            bar_interval=timedelta(minutes=5))
        if reason:
            return hold(reason)
        if candidate.get("entry_condition") in {"BREAKOUT", "BREAKDOWN"}:
            recent = bars.loc[bars.index <= as_of - timedelta(minutes=5)].tail(4)
            if len(recent) != 4 or any(recent.index[i] - recent.index[i - 1] != timedelta(minutes=5)
                                      for i in range(1, 4)):
                return hold("COMPLETED_CANDLE_EVIDENCE_UNAVAILABLE")
            close_at = recent.index[-1]
            if not timedelta(minutes=5) <= as_of - close_at < timedelta(minutes=10):
                return hold("COMPLETED_CANDLE_EVIDENCE_UNAVAILABLE")
            mean_volume = recent.volume.iloc[:-1].mean()
            volume_ratio = recent.volume.iloc[-1] / mean_volume if mean_volume > 0 else 0
            if not volume_ratio >= candidate["relative_volume_min"]:
                return hold("RELATIVE_VOLUME_BELOW_THRESHOLD")
            confirmed_close = recent.close.iloc[-1]
            trigger = plan.confirmations[0].level
            if not (confirmed_close > trigger if buy else confirmed_close < trigger):
                return hold("RELATIVE_BREAK_NOT_CONFIRMED")
        entry = plan.entry_low if buy else plan.entry_high
        if not all(instrument.is_valid_price(price) for price in (entry, plan.stop)) or (
                plan.target is not None and not instrument.is_valid_price(plan.target)):
            return hold("AI_PLAN_PRICE_OFF_TICK")
        return Signal(instrument.instrument_id, instrument.symbol, at, self.name,
                      SignalSide.BUY if buy else SignalSide.SELL, entry_price=entry,
                      stop_loss=plan.stop, take_profit=plan.target, reasons=("AI_PLAN_CONFIRMED",),
                      invalidation_conditions=tuple(plan.invalidation),
                      intent=TradeIntent.BUY if buy else TradeIntent.SHORT_SELL)

    def with_profit_target(self, instrument, plan, direction):
        if not self.require_profit_exit:
            return plan
        buy = direction == "LONG"
        edge = Decimal(str(plan.entry_high if buy else plan.entry_low))
        target = plan.target
        if target is not None and instrument.is_valid_price(target) and plan.bracket_valid(direction):
            return plan
        if not self.fallback_reward_risk:
            return None
        derived = edge + (edge - Decimal(str(plan.stop))) * Decimal(str(self.fallback_reward_risk))
        target = _tick_price(float(derived), instrument.tick_size, ROUND_CEILING if buy else ROUND_FLOOR)
        candidate = plan.model_copy(update={"target": target})
        return candidate if instrument.is_valid_price(target) and candidate.bracket_valid(direction) else None
