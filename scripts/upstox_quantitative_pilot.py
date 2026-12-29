"""Private Upstox candle pilot. All outcomes are retrospective and advisory."""

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, time
import json
from pathlib import Path

import pandas as pd

from scripts.india_market_opportunity_audit import IST, replay
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass


ROOT = Path("outputs/india-upstox-paper")
MANIFEST = Path("config/instruments_india_upstox_nifty50.json")


def load_symbol(symbol, folder):
    chunks = [pd.read_csv(path, index_col="timestamp", parse_dates=True)
              for path in sorted(folder.glob(f"{symbol}-*.csv"))]
    if not chunks:
        raise ValueError(f"No candle files for {symbol}")
    frame = pd.concat(chunks).sort_index().tz_convert(IST)
    if not frame.index.is_unique:
        raise ValueError(f"Duplicate timestamps for {symbol}")
    return frame.between_time("09:15", "15:29")


def sessions(frame):
    return {str(day) for day, group in frame.groupby(frame.index.date)
            if len(group) == 375 and group.index[0].time() == time(9, 15)
            and group.index[-1].time() == time(15, 29)
            and group.index.to_series().diff().dropna().eq(pd.Timedelta(minutes=1)).all()}


def evaluate_symbol(args):
    row, folder, dates, checkpoints = args
    symbol = row["symbol"]
    checkpoint = checkpoints / f"{symbol}.json"
    if checkpoint.is_file():
        return json.loads(checkpoint.read_text(encoding="utf-8"))
    frame = load_symbol(symbol, folder)
    values = dict(row)
    market = default_markets().get(values.pop("market"))
    instrument = market.instrument(asset_class=AssetClass(values.pop("asset_class")), **values)
    records = []
    for date in dates:
        day = datetime.fromisoformat(date).date()
        start = datetime.combine(day, time(9, 45), IST)
        close = datetime.combine(day, time(15, 30), IST)
        for strategy, result in replay(frame.loc[:close], instrument, start, close).items():
            records.append({"date": date, "strategy": strategy, **result})
    pending = checkpoint.with_suffix(".tmp")
    pending.write_text(json.dumps(records), encoding="utf-8")
    pending.replace(checkpoint)
    return records


def summarize(records):
    grouped = defaultdict(list)
    for row in records:
        grouped[row["strategy"]].append(row)
    metrics = {}
    for strategy, rows in grouped.items():
        trades = [row["trade"] for row in rows if row["trade"]]
        net = [trade["net"] for trade in trades if "net" in trade]
        gains = sum(pnl for pnl in net if pnl > 0)
        losses = -sum(pnl for pnl in net if pnl < 0)
        metrics[strategy] = {
            "symbol_sessions": len(rows), "closed": len(net),
            "unclosed_at_cutoff": len(trades) - len(net),
            "net_inr": round(sum(net), 2),
            "expectancy_inr": round(sum(net) / len(net), 2) if net else None,
            "profit_factor": round(gains / losses, 4) if losses else None,
        }
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=ROOT / "historical-pilot-1m")
    parser.add_argument("--output", type=Path, default=ROOT / "quantitative-pilot-v1")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    rows = json.loads(MANIFEST.read_text(encoding="utf-8"))
    dates = sorted(set.intersection(*(sessions(load_symbol(row["symbol"], args.folder)) for row in rows)))
    if len(dates) < 30:
        raise ValueError(f"Only {len(dates)} complete common regular sessions")
    dates = dates[-30:]
    args.output.mkdir(parents=True, exist_ok=True)
    from hashlib import sha256

    files = [MANIFEST, Path(__file__), Path("scripts/india_market_opportunity_audit.py"),
             *sorted(args.folder.glob("*.csv"))]
    inputs = {"dates": dates, "sha256": {str(path): sha256(path.read_bytes()).hexdigest() for path in files}}
    manifest = args.output / "inputs.json"
    if manifest.exists() and json.loads(manifest.read_text(encoding="utf-8")) != inputs:
        raise ValueError("Frozen inputs changed. Use a new output path.")
    manifest.write_text(json.dumps(inputs), encoding="utf-8")
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(evaluate_symbol, [(row, args.folder, dates, args.output) for row in rows]))
    records = [record for result in results for record in result]
    report = {
        "status": "RETROSPECTIVE_SHADOW_ONLY", "sessions": dates, "symbols": len(rows),
        "development": summarize([row for row in records if row["date"] in dates[:18]]),
        "validation": summarize([row for row in records if row["date"] in dates[18:24]]),
        "test": summarize([row for row in records if row["date"] in dates[24:]]),
        "limitations": ["Present-day membership", "Independent first-trade samples rather than portfolio results",
                        "Modeled spread and slippage without historical order books", "No external transmission"],
    }
    (args.output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
