"""Strict importer for the official NSE Nifty 50 constituent CSV.

The caller must obtain the CSV from NSE's published constituent link. This module is
offline and deterministic: it neither downloads market data nor guesses Kite mappings.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from .kite_instruments import KiteInstrumentRecord
from ..markets import MarketDefinition
from ..models import AssetClass, Instrument
from ..scanner import UniverseDefinition


class Nifty50UniverseError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Nifty50Constituent:
    instrument_id: str
    symbol: str
    name: str
    industry: str
    instrument_token: int
    tick_size: float
    lot_size: int


@dataclass(frozen=True, slots=True)
class Nifty50Import:
    constituents: tuple[Nifty50Constituent, ...]
    source_sha256: str


def import_nifty50_csv(
    content: bytes,
    instruments: tuple[KiteInstrumentRecord, ...],
    *,
    expected_count: int = 50,
) -> Nifty50Import:
    """Join official Nifty symbols to one NSE cash-equity Kite master row each.

    Any missing/ambiguous/security-type mismatch rejects the import as a whole. It is
    unsafe to silently hand a partial or guessed universe to candidate research.
    """
    import hashlib

    if not isinstance(content, bytes) or not content or len(content) > 2_000_000:
        raise Nifty50UniverseError("NIFTY50_SOURCE_SIZE_INVALID")
    if isinstance(expected_count, bool) or not isinstance(expected_count, int) or expected_count < 1:
        raise ValueError("expected_count must be positive")
    try:
        reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""))
        fields = {str(field).strip().casefold() for field in (reader.fieldnames or [])}
        if not {"symbol", "company name", "industry", "series"}.issubset(fields):
            raise Nifty50UniverseError("NIFTY50_COLUMNS_INVALID")
        # Normalize headers because official downloads may vary in capitalization.
        rows = [{str(k).strip().casefold(): (v or "").strip()
                 for k, v in row.items() if k is not None} for row in reader]
    except (UnicodeDecodeError, csv.Error):
        raise Nifty50UniverseError("NIFTY50_CSV_INVALID") from None

    selected = [row for row in rows if row.get("series", "").upper() == "EQ"]
    symbols = [row.get("symbol", "").upper() for row in selected]
    if len(selected) != expected_count or any(not symbol for symbol in symbols):
        raise Nifty50UniverseError("NIFTY50_CONSTITUENT_COUNT_INVALID")
    if len(set(symbols)) != len(symbols):
        raise Nifty50UniverseError("NIFTY50_SYMBOL_DUPLICATE")

    by_symbol: dict[str, list[KiteInstrumentRecord]] = {}
    for record in instruments:
        if record.exchange == "NSE" and record.instrument_type == "EQ" \
                and record.segment == "NSE" and record.lot_size == 1:
            by_symbol.setdefault(record.trading_symbol.upper(), []).append(record)
    result: list[Nifty50Constituent] = []
    for row, symbol in zip(selected, symbols, strict=True):
        matches = by_symbol.get(symbol, [])
        if len(matches) != 1:
            reason = "MAPPING_MISSING" if not matches else "MAPPING_AMBIGUOUS"
            raise Nifty50UniverseError(f"NIFTY50_{reason}:{symbol}")
        record = matches[0]
        result.append(Nifty50Constituent(
            instrument_id=f"XNSE:{record.trading_symbol}",
            symbol=record.trading_symbol,
            name=row.get("company name", ""),
            industry=row.get("industry", ""),
            instrument_token=record.instrument_token,
            tick_size=record.tick_size,
            lot_size=record.lot_size,
        ))
    return Nifty50Import(tuple(result), hashlib.sha256(content).hexdigest())


def build_nifty50_universe(imported: Nifty50Import, market: MarketDefinition
                           ) -> tuple[UniverseDefinition, tuple[Instrument, ...]]:
    """Convert an already validated NSE constituent/master join into scanner inputs."""
    if market.code.upper() != "IN" or "XNSE" not in market.mics:
        raise Nifty50UniverseError("NIFTY50_MARKET_MUST_INCLUDE_XNSE")
    instruments = []
    for item in imported.constituents:
        if item.instrument_id != f"XNSE:{item.symbol}" or item.lot_size != 1:
            raise Nifty50UniverseError("NIFTY50_CANONICAL_MAPPING_INVALID")
        instruments.append(market.instrument(
            item.symbol, mic="XNSE", asset_class=AssetClass.EQUITY,
            tick_size=item.tick_size, lot_size=item.lot_size, name=item.name,
            industry=item.industry or None, provider_symbol=item.symbol,
            shortable=None, country="India", active=True, tradable=True))
    if len(instruments) != len(imported.constituents) or not instruments:
        raise Nifty50UniverseError("NIFTY50_UNIVERSE_EMPTY_OR_INCOMPLETE")
    if len({item.instrument_id for item in instruments}) != len(instruments):
        raise Nifty50UniverseError("NIFTY50_INSTRUMENT_DUPLICATE")
    definition = UniverseDefinition(
        universe_id="IN_NIFTY50", name="Reviewed NSE Nifty 50 cash equities",
        markets=("IN",), asset_classes=(AssetClass.EQUITY,),
        instrument_ids=tuple(item.instrument_id for item in instruments))
    return definition, tuple(instruments)
