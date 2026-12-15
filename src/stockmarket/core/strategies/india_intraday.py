"""Completed-bar India paper setups sharing existing ORB stop/target construction."""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from ..data import DataQualityError, validate_bars
from ..data.provider import interval_delta
from ..market_session import MarketSession
from ..models import AssetClass, Instrument, Signal, SignalSide
from .base import StrategyMetadata
from .orb_vwap import OrbVwapConfig, entry_signal


INDIA_INTRADAY_SETUPS = ("india_momentum", "india_trend_pullback", "india_range_reversion")
US_INTRADAY_SETUPS = ("us_momentum", "us_trend_pullback", "us_range_reversion")


class IndiaIntradayStrategy:
    version = "1.0.0"
    metadata = StrategyMetadata(
        version=version, supported_markets=frozenset({"IN"}),
        supported_asset_classes=frozenset({AssetClass.EQUITY}))

    def __init__(self, name: str, config: OrbVwapConfig) -> None:
        if name not in (*INDIA_INTRADAY_SETUPS, *US_INTRADAY_SETUPS) or config.interval != "5m":
            raise ValueError("Expected a supported five-minute intraday setup")
        self.name, self.config = name, config
        self.market = "US" if name in US_INTRADAY_SETUPS else "IN"
        self.metadata = StrategyMetadata(
            version=self.version, supported_markets=frozenset({self.market}),
            supported_asset_classes=frozenset({AssetClass.EQUITY}))

    def evaluate(self, instrument: Instrument, bars: pd.DataFrame,
                 session: MarketSession, *, as_of: datetime, diagnostics: list[str] | None = None) -> Signal:
        if instrument.market != self.market or instrument.timezone != session.timezone:
            raise ValueError("The setup requires its configured market and local session")
        step = interval_delta(self.config.interval)
        report = validate_bars(bars, self.config.interval, timezone=instrument.timezone,
                               now=as_of, max_age=self.config.max_bar_age)
        if not report.ok:
            raise DataQualityError(report.issues)
        at = bars.index[-1].to_pydatetime()

        def hold(reason: str) -> Signal:
            if diagnostics is not None and reason != "NO_APPLICABLE_SETUP":
                diagnostics.append(reason)
            return Signal(instrument_id=instrument.instrument_id, symbol=instrument.symbol,
                          timestamp=at, strategy=self.name, side=SignalSide.HOLD, reasons=(reason,))

        if at + step > as_of or not session.is_before_entry_cutoff(as_of):
            return hold("OUTSIDE_COMPLETED_ENTRY_WINDOW")
        local = bars.index.tz_convert(session.zone)
        day = bars.loc[(local.date == local[-1].date()) & (local.time >= session.market_open)
                       & (local.time < session.market_close)]
        window = self.config.volume_ma_window
        if len(day) < max(window + 1, 21) or day.index[-1] != bars.index[-1]:
            return hold("INSUFFICIENT_SESSION_HISTORY")
        day = day.iloc[-max(window + 1, 21):]
        if not day.index.to_series().diff().dropna().eq(step).all():
            return hold("GAPPED_SESSION_HISTORY")
        closes = day.close
        last, previous = float(closes.iloc[-1]), float(closes.iloc[-2])
        fast = closes.rolling(5).mean()
        slow = closes.rolling(20).mean()
        moves = closes.iloc[-10:].diff().dropna()
        path = float(moves.abs().sum())
        efficiency = abs(float(moves.sum())) / path if path else 0.0
        prior_volume = float(day.volume.iloc[-window - 1:-1].mean())
        if prior_volume <= 0 or not instrument.is_valid_price(last):
            return hold("INVALID_SETUP_INPUT")
        if self.name.endswith("_momentum"):
            volume = float(day.volume.iloc[-1]) >= prior_volume * self.config.volume_spike_threshold
            longs = {"volume_confirmed": volume, "consecutive_rising_closes": last > previous > closes.iloc[-3],
                     "fast_above_slow": fast.iloc[-1] > slow.iloc[-1]}
            shorts = {"volume_confirmed": volume, "consecutive_falling_closes": last < previous < closes.iloc[-3],
                      "fast_below_slow": fast.iloc[-1] < slow.iloc[-1]}
            reason = "MOMENTUM_WITH_VOLUME"
        elif self.name.endswith("_trend_pullback"):
            longs = {"trend_aligned": fast.iloc[-1] > slow.iloc[-1] > slow.iloc[-2],
                     "directional_efficiency": efficiency >= 0.25,
                     "pullback_touched_fast": day.low.iloc[-2] <= fast.iloc[-2],
                     "pullback_held_slow": previous >= slow.iloc[-2],
                     "continuation": last > fast.iloc[-1] and last > previous}
            shorts = {"trend_aligned": fast.iloc[-1] < slow.iloc[-1] < slow.iloc[-2],
                      "directional_efficiency": efficiency >= 0.25,
                      "pullback_touched_fast": day.high.iloc[-2] >= fast.iloc[-2],
                      "pullback_held_slow": previous <= slow.iloc[-2],
                      "continuation": last < fast.iloc[-1] and last < previous}
            reason = "PULLBACK_CONTINUATION"
        else:
            prior = closes.iloc[-21:-1]
            mean, deviation = float(prior.mean()), float(prior.std(ddof=0))
            lower, upper = mean - 1.5 * deviation, mean + 1.5 * deviation
            room = last * self.config.take_profit_pct
            longs = {"range_efficiency": efficiency <= 0.35, "band_reentry": previous < lower < last,
                     "room_to_mean": mean - last >= room}
            shorts = {"range_efficiency": efficiency <= 0.35, "band_reentry": previous > upper > last,
                      "room_to_mean": last - mean >= room}
            reason = "RANGE_REENTRY_WITH_ROOM_TO_MEAN"
        long, short = all(longs.values()), all(shorts.values())
        short_enabled = self.config.allow_short and instrument.shortable is True
        if not long and not (short and short_enabled):
            if diagnostics is not None:
                diagnostics.extend(f"long:{key}" for key, passed in longs.items() if not passed)
                if short_enabled:
                    diagnostics.extend(f"short:{key}" for key, passed in shorts.items() if not passed)
            return hold("NO_APPLICABLE_SETUP")
        return entry_signal(
            self.name, instrument, at, SignalSide.BUY if long else SignalSide.SELL, last,
            (reason,), stop_loss_pct=self.config.stop_loss_pct,
            take_profit_pct=self.config.take_profit_pct,
            invalidation=("Setup no longer holds at entry revalidation",))
