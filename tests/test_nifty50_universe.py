from __future__ import annotations

import pytest

from stockmarket.core.data.kite_instruments import KiteInstrumentRecord
from stockmarket.core.data.nifty50_universe import (
    Nifty50UniverseError, build_nifty50_universe, import_nifty50_csv,
)
from stockmarket.core.markets import default_markets


def _record(symbol: str, token: int, *, exchange="NSE", segment="NSE", kind="EQ"):
    return KiteInstrumentRecord(exchange, symbol, token, segment, "", 1, 0.05, kind, {})


def test_official_constituent_csv_joins_only_valid_cash_equity_mappings():
    source = ("Company Name,Industry,Symbol,Series\n"
              "Example Ltd,Technology,EXAMPLE,EQ\n").encode()
    imported = import_nifty50_csv(source, (_record("EXAMPLE", 123),), expected_count=1)
    assert imported.constituents[0].instrument_id == "XNSE:EXAMPLE"
    assert imported.constituents[0].instrument_token == 123
    assert len(imported.source_sha256) == 64


@pytest.mark.parametrize("records,code", [
    ((), "NIFTY50_MAPPING_MISSING"),
    ((_record("EXAMPLE", 1, kind="FUT"),), "NIFTY50_MAPPING_MISSING"),
    ((_record("EXAMPLE", 1), _record("EXAMPLE", 2)), "NIFTY50_MAPPING_AMBIGUOUS"),
])
def test_import_rejects_missing_or_ambiguous_mapping(records, code):
    source = b"Company Name,Industry,Symbol,Series\nExample,Technology,EXAMPLE,EQ\n"
    with pytest.raises(Nifty50UniverseError, match=code):
        import_nifty50_csv(source, records, expected_count=1)


def test_import_requires_expected_unique_equity_universe():
    with pytest.raises(Nifty50UniverseError, match="CONSTITUENT_COUNT_INVALID"):
        import_nifty50_csv(
            b"Company Name,Industry,Symbol,Series\nExample,Technology,EXAMPLE,EQ\n",
            (_record("EXAMPLE", 1),), expected_count=50)


def test_nifty50_can_be_registered_as_a_market_scanner_universe():
    imported = import_nifty50_csv(
        b"Company Name,Industry,Symbol,Series\nExample,Technology,EXAMPLE,EQ\n",
        (_record("EXAMPLE", 1),), expected_count=1)
    definition, instruments = build_nifty50_universe(imported, default_markets().get("IN"))
    assert definition.universe_id == "IN_NIFTY50"
    assert definition.instrument_ids == ("XNSE:EXAMPLE",)
    assert instruments[0].market == "IN"
    assert instruments[0].exchange == "XNSE"
