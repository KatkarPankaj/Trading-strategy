"""Shared account-level credit guard for Twelve Data markets outside US monitoring."""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from .provider import MarketDataProvider, Quote
from .twelvedata_budget import TwelveDataBudget
from ..brokers import MarketStatus
from ..models import Instrument


class TwelveDataQuotaProvider(MarketDataProvider):
    """Charge requests to the shared Twelve Data account ledger before network I/O.

    The US monitoring adapter uses the same ledger and reserves its projected
    monitoring/research capacity. This wrapper gives the India process a smaller
    daily share so its requests cannot silently consume the US learning budget.
    """

    def __init__(
        self,
        provider: MarketDataProvider,
        budget: TwelveDataBudget,
        *,
        minute_limit: int,
        daily_limit: int,
        daily_baseline: int,
    ) -> None:
        if min(minute_limit, daily_limit) < 1 or daily_baseline < 0:
            raise ValueError("invalid shared Twelve Data quota settings")
        self._provider = provider
        self._budget = budget
        self._minute_limit = minute_limit
        self._daily_limit = daily_limit
        self._daily_baseline = daily_baseline
        self.name = provider.name
        self.research_only = True

    def get_instrument(self, symbol: str, market: str | None = None) -> Instrument:
        return self._provider.get_instrument(symbol, market)

    def get_quote(self, instrument: Instrument) -> Quote:
        self._reserve()
        return self._provider.get_quote(instrument)

    def get_ohlcv(
        self, instrument: Instrument, interval: str, start: datetime, end: datetime,
    ) -> pd.DataFrame:
        self._reserve()
        return self._provider.get_ohlcv(instrument, interval, start, end)

    def get_market_status(self, market: str) -> MarketStatus:
        return self._provider.get_market_status(market)

    def _reserve(self) -> None:
        self._budget.reserve(
            credits=1,
            minute_limit=self._minute_limit,
            daily_limit=self._daily_limit,
            daily_baseline=self._daily_baseline,
            reserved_minute=0,
            reserved_day=0,
        )

    def close(self) -> None:
        close = getattr(self._provider, "close", None)
        if callable(close):
            close()
