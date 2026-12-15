"""Deterministic in-memory provider for paper trading, tests and demos. Never touches the network."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from typing import Callable, Mapping
from zoneinfo import ZoneInfo

import pandas as pd

from ..brokers import MarketStatus
from ..markets import MarketRegistry, default_markets
from ..models import Instrument
from .provider import DataUnavailable, MarketDataProvider, Quote, UnsupportedSymbol, interval_delta


class MockProvider(MarketDataProvider):
    name = "mock"
    research_only = True  # not a real feed: rejected for live trading by configuration

    def __init__(
        self,
        instruments: Mapping[str, Instrument],
        bars: Mapping[str, pd.DataFrame] | None = None,
        *,
        markets: MarketRegistry | None = None,
        clock: Callable[[], datetime] | None = None,
        synthetic_india: bool = False,
        synthetic_us: bool = False,
        india_stop_gap_stress: bool = False,
    ) -> None:
        self._instruments = dict(instruments)
        self._bars = dict(bars or {})
        self._quotes: dict[str, Quote] = {}
        self._markets = markets or default_markets()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._synthetic_india = synthetic_india
        self._synthetic_us = synthetic_us
        self._india_stop_gap_stress = india_stop_gap_stress

    def _synthetic(self, instrument: Instrument) -> bool:
        return ((self._synthetic_india and instrument.market == "IN")
                or (self._synthetic_us and instrument.market == "US"))

    def set_quote(self, instrument_id: str, price: float, timestamp: datetime | None = None, **extra: float) -> None:
        self._quotes[instrument_id] = Quote(
            instrument_id, price, timestamp or self._clock(), self.name, **extra)

    def set_bars(self, instrument_id: str, df: pd.DataFrame) -> None:
        self._bars[instrument_id] = df

    def get_instrument(self, symbol: str, market: str | None = None) -> Instrument:
        for inst in self._instruments.values():
            if (inst.symbol == symbol or inst.instrument_id == symbol) and (market is None or inst.market == market.upper()):
                return inst
        raise UnsupportedSymbol(f"unknown instrument {symbol!r}")

    def get_quote(self, instrument: Instrument) -> Quote:
        if self._synthetic(instrument):
            now = self._clock()
            stamp = pd.Timestamp(now).floor("min")
            price, volume = self._synthetic_sample(instrument, stamp)
            return Quote(instrument.instrument_id, price, now, self.name, volume=volume)
        try:
            return self._quotes[instrument.instrument_id]
        except KeyError:
            raise DataUnavailable(
                f"no quote for {instrument.instrument_id}") from None

    def get_ohlcv(self, instrument: Instrument, interval: str, start: datetime, end: datetime) -> pd.DataFrame:
        step = interval_delta(interval)
        if self._synthetic(instrument):
            last = pd.Timestamp(min(end, self._clock())).floor(pd.Timedelta(step))
            history_days = 120 if instrument.market == "US" and step.days else 35
            first = max(pd.Timestamp(start), last - pd.Timedelta(days=history_days)).ceil(pd.Timedelta(step))
            stamps = pd.date_range(first, last, freq=step)
            if instrument.market == "US":
                calendar = self._markets.get("US").calendar_for(instrument.exchange)
                local = stamps.tz_convert(ZoneInfo(instrument.timezone))
                mask = [calendar.is_open(stamp) if step.days == 0
                        else calendar.is_trading_day(stamp.date()) for stamp in local]
                stamps = stamps[mask]
            else:
                local = stamps.tz_convert(ZoneInfo("Asia/Kolkata"))
                minute = local.hour * 60 + local.minute
                if step.days == 0:
                    stamps = stamps[(local.dayofweek < 5) & (minute >= 555) & (minute < 930)]
                else:
                    stamps = stamps[local.dayofweek < 5]
            rows = []
            for stamp in stamps:
                close, volume = self._synthetic_sample(instrument, stamp)
                opening, _ = self._synthetic_sample(instrument, stamp - step)
                tick = Decimal(str(instrument.tick_size))
                rows.append((opening, float(Decimal(str(max(opening, close))) + tick),
                             float(Decimal(str(min(opening, close))) - tick),
                             close, volume))
            return pd.DataFrame(rows, index=stamps, columns=["open", "high", "low", "close", "volume"])
        df = self._bars.get(instrument.instrument_id)
        if df is None:
            raise DataUnavailable(f"no bars for {instrument.instrument_id}")
        # a bar can never be served before it exists
        cutoff = min(end, self._clock())
        return df.loc[(df.index >= start) & (df.index <= cutoff)].copy()

    def _synthetic_sample(self, instrument: Instrument, stamp: pd.Timestamp) -> tuple[float, int]:
        key = instrument.instrument_id.encode()
        base = 100 + int.from_bytes(sha256(key).digest()[:2], "big") % 2400
        minute = int(stamp.timestamp()) // 60
        noise = int.from_bytes(sha256(key + str(minute).encode()).digest()[:2], "big")
        cycle = minute % 193
        if instrument.market == "IN" and not self._india_stop_gap_stress:
            phase = minute % 384
            cycle = min(phase, 384 - phase)
        price = base * (1 + (cycle - 96) / 9000 + (noise % 31 - 15) / 10000)
        ticks = round(price / instrument.tick_size)
        return float(ticks * Decimal(str(instrument.tick_size))), 10_000 + noise

    @property
    def synthetic_india(self) -> bool:
        return self._synthetic_india

    def get_market_status(self, market: str) -> MarketStatus:
        now = self._clock()
        phase = self._markets.phase(market, now)
        return MarketStatus(market.upper(), phase.value == "REGULAR", now, phase.value)
