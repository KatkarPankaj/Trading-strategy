"""Explicit, resumable private historical acquisition using the existing Upstox adapter."""

import argparse
from calendar import monthrange
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
from time import sleep
from types import SimpleNamespace

import pandas as pd

from scripts.upstox_quantitative_pilot import IST, MANIFEST, ROOT
from stockmarket.core.data.upstox import DataUnavailable, UpstoxProvider


def candle_csv(path):
    candles = pd.read_csv(path)
    candles.index = pd.to_datetime(candles.pop("timestamp"), utc=True).dt.tz_convert(IST)
    return candles.sort_index()


def five_minute_cache(instrument, dates, calendar, output, provider, *, old_cache, optional=False):
    """Reuse complete one-minute windows; request only monthly ranges still missing."""
    from scripts.india_historical_learning import complete_days, five_minute_bars

    raw = [candle_csv(path) for path in sorted(old_cache.glob(f"{instrument.symbol}-????-??-??-????-??-??.csv"))]
    if raw:
        minute = pd.concat(raw).sort_index()
        minute = minute[~minute.index.duplicated(keep=False)]
        cached = five_minute_bars(minute)
    else:
        cached = pd.DataFrame()
    by_month = {}
    for day in dates:
        by_month.setdefault(day.strftime("%Y-%m"), []).append(day)
    missing, issues, verified = [], {}, 0
    for month, requested in by_month.items():
        path = output / f"{instrument.symbol}-{month}.csv"
        existing = candle_csv(path) if path.is_file() else pd.DataFrame()
        fallback = cached.loc[cached.index.date >= requested[0]] if not cached.empty else cached
        combined = pd.concat([fallback, existing]).sort_index(kind="stable")
        combined = combined[~combined.index.duplicated(keep="last")]
        complete = complete_days(combined, requested, calendar)
        gaps = [day for day in requested if day not in complete]
        if gaps:
            try:
                fresh = provider.get_ohlcv(instrument, "5m", datetime.combine(gaps[0], time.min, IST),
                                           datetime.combine(gaps[-1], time.max, IST)).tz_convert(IST)
            except DataUnavailable as exc:
                issues[month] = str(exc)
                if "HTTP 401" in str(exc) or "HTTP 429" in str(exc) or ("HTTP 403" in str(exc) and not optional):
                    raise
            else:
                if fresh.index.is_unique:
                    combined = pd.concat([combined, fresh]).sort_index(kind="stable")
                    combined = combined[~combined.index.duplicated(keep="last")]
            sleep(.35)
            complete = complete_days(combined, requested, calendar)
        verified += len(complete)
        missing.extend(day.isoformat() for day in requested if day not in complete)
        if not combined.empty:
            period = combined.loc[combined.index.strftime("%Y-%m") == month]
            draft = path.with_suffix(".tmp")
            period.to_csv(draft, index_label="timestamp")
            draft.replace(path)
    return {"complete": verified, "expected": len(dates), "missing": missing, "provider_issues": issues}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    if not args.start <= args.end < datetime.now(IST).date():
        parser.error("Use an ordered range ending before the current session")
    rows = json.loads(MANIFEST.read_text(encoding="utf-8"))
    instruments = {row["symbol"]: SimpleNamespace(**row) for row in rows}
    token = Path("secrets/upstockssecret.txt").read_text(encoding="utf-8-sig").strip()
    provider = UpstoxProvider(instruments, token, markets=None)
    output = ROOT / "historical-12m-1m"
    output.mkdir(parents=True, exist_ok=True)
    start = args.start
    while start <= args.end:
        end = min(args.end, start.replace(day=monthrange(start.year, start.month)[1]))
        for symbol, instrument in instruments.items():
            path = output / f"{symbol}-{start}-{end}.csv"
            if path.is_file():
                continue
            try:
                frame = provider.get_ohlcv(instrument, "1m", datetime.combine(start, time.min, IST),
                                           datetime.combine(end, time.max, IST))
            except DataUnavailable as exc:
                if str(exc) != "Upstox returned no candles in the requested window":
                    raise
                print(f"{symbol} {start} to {end}: no candles", flush=True)
            else:
                if not frame.empty and frame.index.is_unique:
                    draft = path.with_suffix(".tmp")
                    frame.to_csv(draft, index_label="timestamp")
                    draft.replace(path)
            sleep(1)
        print(f"Window {start} to {end}: {len(list(output.glob(f'*-{start}-{end}.csv')))} files", flush=True)
        start = end + timedelta(days=1)


if __name__ == "__main__":
    main()
