"""Score the four existing strategies at the same fixed times as the discovery study."""

from concurrent.futures import ProcessPoolExecutor
import json

import pandas as pd

from scripts.india_market_opportunity_audit import BAR, SESSION, STRATEGIES, bars
from scripts.upstox_opportunity_discovery import MASTER, ROOT, load, statistics
from stockmarket.core.data import DataQualityError
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass


def evaluate(args):
    meta, entries = args
    values = dict(meta)
    market = default_markets().get(values.pop("market"))
    instrument = market.instrument(asset_class=AssetClass(values.pop("asset_class")), **values)
    frame = load(instrument.symbol)
    samples = bars(frame)
    by_day = {str(day): data for day, data in samples.groupby(samples.index.date)}
    scores = []
    errors = 0
    for row in entries.itertuples():
        completed = by_day[row.session].loc[:row.decision_at - BAR]
        for name, strategy in STRATEGIES.items():
            try:
                signal = strategy.evaluate(instrument, completed, SESSION, as_of=row.decision_at)
            except DataQualityError:
                errors += 1
                continue
            if signal.intent.is_entry and signal.intent.order_side.value == "BUY":
                scores.append((row.Index, name, signal.confidence))
    return scores, errors


def main():
    output = ROOT / "opportunity-discovery-v1"
    features = pd.read_csv(output / "features.csv.gz", index_col="observation_id")
    labels = pd.read_csv(output / "outcomes.csv.gz", index_col="observation_id")
    test = features[features.split == "test"].join(labels).dropna(subset=["net_30"])
    for column in ("decision_at", "end_30"):
        test[column] = pd.to_datetime(test[column], utc=True).dt.tz_convert("Asia/Kolkata")
    manifest = json.loads(MASTER.read_text(encoding="utf-8"))
    with ProcessPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(evaluate, [(meta, test[test.symbol == meta["symbol"]]) for meta in manifest]))
    signal_scores = {name: {} for name in STRATEGIES}
    for rows, _ in results:
        for index, name, confidence in rows:
            signal_scores[name][index] = confidence
    symbols = test.loc[test.index.isin({index for scores in signal_scores.values() for index in scores}), "symbol"]
    frames = {symbol: load(symbol) for symbol in symbols.unique()}
    report = {"scope": "Existing long signals with the common 30-minute cost and exit policy",
              "data_quality_exceptions": sum(errors for _, errors in results), "strategies": {}}
    for name, scores in signal_scores.items():
        ranked = test.index.map(scores).fillna(-1).to_numpy()
        report["strategies"][name] = {
            "long_signals": len(scores), **statistics(test, ranked, frames)}
    (output / "strategy-controls.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
