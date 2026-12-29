"""Structured public-research plans and local evidence checks for paper evaluation."""

from datetime import datetime, timedelta
from math import isfinite
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveFloat, model_validator

from ..india_charges import paper_entry_economics


class EntryConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    kind: Literal["LAST_AT_OR_ABOVE", "LAST_AT_OR_BELOW", "CLOSE_AT_OR_ABOVE", "CLOSE_AT_OR_BELOW"]
    level: PositiveFloat


class TradingPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    entry_low: PositiveFloat
    entry_high: PositiveFloat
    worst_executable_entry: PositiveFloat
    target: PositiveFloat | None
    stop: PositiveFloat
    holding_minutes: int = Field(ge=1, le=120)
    expires_at: AwareDatetime
    confirmations: list[EntryConfirmation] = Field(min_length=1, max_length=3)
    invalidation: list[str] = Field(min_length=1, max_length=4)
    invalidate_last_at: PositiveFloat

    @model_validator(mode="after")
    def validate_range(self):
        if not self.entry_low <= self.worst_executable_entry <= self.entry_high:
            raise ValueError("Worst executable price must be inside the entry range")
        if any(not item.strip() for item in self.invalidation):
            raise ValueError("Invalidation conditions must contain text")
        return self

    def bracket_valid(self, direction: Literal["LONG", "SHORT"]) -> bool:
        if direction == "LONG":
            return (self.stop <= self.invalidate_last_at < self.entry_low <= self.entry_high
                    and (self.target is None or self.entry_high < self.target))
        return (self.entry_low <= self.entry_high < self.invalidate_last_at <= self.stop
                and (self.target is None or self.target < self.entry_low))

    def entry_blocker(
        self, *, direction: Literal["LONG", "SHORT"], now: datetime, cutoff: datetime,
        quote_at: datetime, last: float, executable: float, quote_limit: timedelta,
        close: float | None = None, close_at: datetime | None = None,
        bar_interval: timedelta = timedelta(minutes=5),
    ) -> str | None:
        if now >= min(self.expires_at, cutoff):
            return "AI_PLAN_EXPIRED"
        if not self.bracket_valid(direction):
            return "AI_PLAN_INVALID_BRACKET"
        if not timedelta() <= now - quote_at <= quote_limit or not (
            isfinite(last) and isfinite(executable) and last > 0 and executable > 0
        ):
            return "AI_PLAN_QUOTE_UNAVAILABLE"
        if (last <= self.invalidate_last_at if direction == "LONG" else last >= self.invalidate_last_at):
            return "AI_PLAN_INVALIDATED"
        if not self.entry_low <= executable <= self.entry_high or (
            executable > self.worst_executable_entry if direction == "LONG"
            else executable < self.worst_executable_entry
        ):
            return "AI_PLAN_EXECUTABLE_PRICE_OUTSIDE_RANGE"
        for confirmation in self.confirmations:
            observed = last
            if confirmation.kind.startswith("CLOSE"):
                if close is None or not isfinite(close) or close <= 0 or close_at is None or not (
                    bar_interval <= now - close_at < 2 * bar_interval
                ):
                    return "AI_PLAN_COMPLETED_BAR_UNAVAILABLE"
                observed = close
            if (observed < confirmation.level if confirmation.kind.endswith("ABOVE")
                    else observed > confirmation.level):
                return "AI_PLAN_WAITING_FOR_CONFIRMATION"
        return None

    def after_cost_entry(
        self, *, direction: Literal["LONG", "SHORT"], bid: float, ask: float, quantity: int,
        slippage: float, fee_estimator, stop_stress_bps: float, minimum_net_reward_risk: float,
        loss_budget: float, short_allowed: bool, **evidence,
    ) -> tuple[str | None, dict[str, float] | None]:
        """Evaluate the Python-sized order; this method grants no execution authorization."""
        buy = direction == "LONG"
        if not buy and not short_allowed:
            return "AI_PLAN_SHORT_UNAVAILABLE", None
        if self.target is None:
            return "AI_PLAN_TARGET_REQUIRED", None
        if not all(isfinite(value) for value in (bid, ask, slippage, stop_stress_bps,
                                                  minimum_net_reward_risk, loss_budget)) or not (
            0 < bid <= ask and 0 <= slippage < 1 and 0 <= stop_stress_bps < 10_000
            and minimum_net_reward_risk >= 0 and loss_budget >= 0 and quantity > 0
        ):
            return "AI_PLAN_COST_INPUTS_UNAVAILABLE", None
        fill = ask * (1 + slippage) if buy else bid * (1 - slippage)
        reason = self.entry_blocker(direction=direction, executable=fill, **evidence)
        if reason:
            return reason, None
        half_spread = (ask - bid) / (ask + bid)
        close_side = 1 - half_spread if buy else 1 + half_spread
        costs = paper_entry_economics(
            quantity, fill, self.target * close_side, self.stop * close_side, buy=buy,
            slippage=slippage, fee_estimator=fee_estimator, stop_stress_bps=stop_stress_bps)
        if costs["net_pnl"] <= 0:
            return "AI_PLAN_EXPECTED_NET_PROFIT_NON_POSITIVE", costs
        if costs["net_reward_risk"] < minimum_net_reward_risk:
            return "AI_PLAN_NET_REWARD_RISK_TOO_LOW", costs
        if costs["stressed_net_stop_loss"] > loss_budget:
            return "AI_PLAN_LOSS_BUDGET_EXCEEDED", costs
        return None, costs
