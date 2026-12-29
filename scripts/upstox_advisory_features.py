"""Build private point-in-time pilot features and compare local advisory baselines."""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.india_orb_compare import fee, paper_round_trip
from scripts.upstox_quantitative_pilot import MANIFEST, ROOT, load_symbol, sessions


FEATURES = ["return_5m", "return_15m", "realized_volatility_20m", "relative_volume_5m"]


def features(symbol, frame, dates):
    records = []
    for day, candles in frame.groupby(frame.index.date):
        if str(day) not in dates:
            continue
        close, volume = candles["close"], candles["volume"]
        feature_rows = pd.DataFrame({
            "return_5m": close.pct_change(5), "return_15m": close.pct_change(15),
            "realized_volatility_20m": close.pct_change().rolling(20).std(),
            "relative_volume_5m": volume.rolling(5).sum() / (5 * volume.shift(5).rolling(20).mean()),
        }).replace([np.inf, -np.inf], np.nan)
        for i in range(29, len(candles) - 31, 30):
            row = feature_rows.iloc[i]
            if row.isna().any():
                continue
            buy, sell = (float(candles["open"].iloc[j]) for j in (i + 1, i + 31))
            quantity = int(25_000 / (buy * 1.002))
            if quantity < 1:
                continue
            result = paper_round_trip(quantity, buy * 1.002, sell, buy=True, slippage=.002, fee_estimator=fee)
            records.append({
                "symbol": symbol, "session": str(day), "observed_bar_start": candles.index[i],
                "decision_at": candles.index[i + 1], "label_end": candles.index[i + 31],
                **row.to_dict(), "outcome_net_inr": result["net_pnl"],
                "outcome_return": result["net_pnl"] / (quantity * buy),
            })
    return records


def score(pred, actual):
    traded = actual[pred > 0]
    return {
        "observations": len(actual), "positive_predictions": len(traded),
        "sign_accuracy": round(float(np.mean((pred > 0) == (actual > 0))), 4),
        "net_return_mean_when_selected": round(float(traded.mean()), 7) if len(traded) else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=ROOT / "historical-pilot-1m")
    parser.add_argument("--output", type=Path, default=ROOT / "quantitative-pilot-features-v1")
    args = parser.parse_args()
    symbols = [row["symbol"] for row in json.loads(MANIFEST.read_text(encoding="utf-8"))]
    frames = {symbol: load_symbol(symbol, args.folder) for symbol in symbols}
    dates = sorted(set.intersection(*(sessions(frame) for frame in frames.values())))[-30:]
    if len(dates) != 30:
        raise ValueError("The feature pilot requires 30 complete common sessions")
    data = pd.DataFrame([record for symbol, frame in frames.items() for record in features(symbol, frame, dates)])
    train = data[data.session.isin(dates[:18])]
    fit_x, fit_y = train[FEATURES].to_numpy(), train.outcome_return.to_numpy()
    center, scale = fit_x.mean(axis=0), fit_x.std(axis=0)
    scale[scale == 0] = 1
    def design(x):
        return np.column_stack((np.ones(len(x)), (x - center) / scale))

    coefficients = np.linalg.lstsq(design(fit_x), fit_y, rcond=None)[0]
    try:
        from xgboost import XGBRegressor
    except ImportError:
        tree = None
    else:
        tree = XGBRegressor(n_estimators=50, max_depth=2, learning_rate=.05, n_jobs=1, random_state=0)
        tree.fit(fit_x, fit_y)
    report = {"status": "ADVISORY_FIXED_HORIZON", "sessions": dates, "rows": len(data), "folds": {},
              "scope": "Independent 30-minute long outcomes. No strategy exits, portfolio constraints or historical depth."}
    for name, days in (("validation", dates[18:24]), ("test", dates[24:])):
        fold = data[data.session.isin(days)]
        x, actual = fold[FEATURES].to_numpy(), fold.outcome_return.to_numpy()
        report["folds"][name] = {
            "always_positive": score(np.ones(len(x)), actual),
            "momentum_sign": score(fold.return_15m.to_numpy(), actual),
            "linear_regression": score(design(x) @ coefficients, actual),
            "xgboost": score(tree.predict(x), actual) if tree else "NOT_INSTALLED",
        }
    args.output.mkdir(parents=True, exist_ok=True)
    data.to_csv(args.output / "features.csv", index=False)
    (args.output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
