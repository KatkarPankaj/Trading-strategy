"""Locally reviewed, security-specific continuous-trading close times."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class NseContinuousCutoffs:
    valid_from: date
    valid_through: date
    by_symbol: dict[str, time]
    source: str

    @classmethod
    def load(cls, path: Path, sha256: str, symbols: set[str]) -> NseContinuousCutoffs:
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != sha256.strip().lower():
            raise ValueError("NSE cutoff manifest checksum mismatch")
        raw = json.loads(payload)
        start, end = date.fromisoformat(raw["valid_from"]), date.fromisoformat(raw["valid_through"])
        source = raw["source"]
        cutoffs = {symbol: time.fromisoformat(value)
                   for symbol, value in raw["continuous_close_ist"].items()}
        if start > end or not isinstance(source, str) or not source.startswith((
                "https://www.nseindia.com/", "https://nsearchives.nseindia.com/")):
            raise ValueError("NSE cutoff manifest dates or source are invalid")
        if set(cutoffs) != symbols or any(
                cutoff.tzinfo is not None or not time(9, 15) < cutoff <= time(15, 30)
                for cutoff in cutoffs.values()):
            raise ValueError("NSE cutoff manifest must cover every verified cash symbol exactly")
        return cls(start, end, cutoffs, source)

    def close_at(self, symbol: str, day: date) -> datetime | None:
        cutoff = self.by_symbol.get(symbol)
        if cutoff is None or not self.valid_from <= day <= self.valid_through:
            return None
        return datetime.combine(day, cutoff, tzinfo=ZoneInfo("Asia/Kolkata"))
