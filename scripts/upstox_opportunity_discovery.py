"""Fixed-time Nifty 50 opportunity discovery on private Upstox minutes."""

from datetime import time
from hashlib import sha256
import json
from pathlib import Path
import runpy

import numpy as np
import pandas as pd

ROOT = Path("outputs/india-upstox-paper")
MASTER = Path("config/instruments_india_upstox_nifty50.json")
CHARGES = Path(__file__).resolve().parents[1] / "src/stockmarket/core/india_charges.py"
estimate_cnc_leg = runpy.run_path(str(CHARGES))["estimate_cnc_leg"]
HORIZONS = (5, 15, 30, 60, 120)
FEATURES = ("r5", "r15", "r30", "rv20", "rvol", "vwap_gap", "opening_move", "minute",
            "market_r15", "relative_r15")
HALF_SPREAD, SLIP = .0005, .002
TRAIN_END, VALIDATION_END, TEST_END = "2026-05-31", "2026-06-30", "2026-08-31"


def load(symbol):
    paths = [path for folder in ("historical-12m-1m", "historical-pilot-1m")
             for path in sorted((ROOT / folder).glob(f"{symbol}-*.csv"))]
    frame = pd.concat(pd.read_csv(path, index_col="timestamp", parse_dates=True) for path in paths)
    frame = frame.sort_index().tz_convert("Asia/Kolkata").between_time("09:15", "15:29")
    if not frame.index.is_unique or not np.isfinite(frame.to_numpy()).all():
        raise ValueError(f"Invalid data for {symbol}")
    return frame


def split(day):
    if day <= TRAIN_END:
        return "train"
    if day <= VALIDATION_END:
        return "validation"
    if day <= TEST_END:
        return "test"
    return "historical_context_only"


def fee(quantity, price, sell):
    return estimate_cnc_leg(quantity, price, sell=sell, delivery=False, conservative=False)


def observations(symbol, day, candles):
    if (len(candles) != 375 or candles.index[0].time() != time(9, 15)
            or not candles.index.to_series().diff().iloc[1:].eq(pd.Timedelta(minutes=1)).all()):
        return []
    o, h, lo, c, v = (candles[name].to_numpy() for name in ("open", "high", "low", "close", "volume"))
    turnover = np.cumsum(((h + lo + c) / 3) * v)
    volume = np.cumsum(v)
    rows = []
    for i in range(30, 375 - min(HORIZONS), 30):
        seen = i - 1
        prior = v[i - 30:i - 5].mean()
        if prior <= 0 or volume[seen] <= 0 or o[i] <= 0:
            continue
        start_fill = o[i] * (1 + HALF_SPREAD) * (1 + SLIP)
        size = int(25_000 / start_fill)
        if not size:
            continue
        entry_fee = fee(size, start_fill, False)
        row = {
            "symbol": symbol, "session": day, "split": split(day), "decision_at": candles.index[i],
            "last_completed_bar_start": candles.index[seen], "minute": i,
            "r5": c[seen] / c[seen - 5] - 1, "r15": c[seen] / c[seen - 15] - 1,
            "r30": c[seen] / o[0] - 1 if i == 30 else c[seen] / c[seen - 30] - 1,
            "rv20": np.std(np.diff(np.log(c[i - 21:i]))), "rvol": v[i - 5:i].mean() / prior,
            "vwap_gap": c[seen] / (turnover[seen] / volume[seen]) - 1,
            "opening_move": c[seen] / o[0] - 1, "label_qty": size,
            "label_entry_fill": start_fill, "label_entry_fee": entry_fee,
        }
        for horizon in HORIZONS:
            end = i + horizon
            if end >= len(candles):
                continue
            exit_fill = o[end] * (1 - HALF_SPREAD) * (1 - SLIP)
            row[f"end_{horizon}"] = candles.index[end]
            row[f"mfe_{horizon}"] = h[i:end].max() / o[i] - 1
            row[f"mae_{horizon}"] = lo[i:end].min() / o[i] - 1
            row[f"net_{horizon}"] = size * (exit_fill - start_fill) - entry_fee - fee(size, exit_fill, True)
        rows.append(row)
    return rows


def statistics(frame, pred, frames):
    valid = frame.assign(score=pred).sort_values(
        ["decision_at", "score", "symbol"], ascending=[True, False, True])
    bucket = valid.groupby("decision_at", sort=False)
    top = bucket.head(3)
    chosen = top[top.score > 0]
    if (chosen.groupby("decision_at").size() > 3).any():
        raise AssertionError("Portfolio position cap breached")
    net = chosen.net_30.to_numpy()
    past = 100_000.0
    high = past
    drawdown = 0.0
    for at, orders in chosen.groupby("decision_at", sort=True):
        marks = np.zeros(30)
        for row in orders.itertuples():
            close = frames[row.symbol].loc[at:row.end_30].close.iloc[:30].to_numpy()
            liquidation = close * (1 - HALF_SPREAD) * (1 - SLIP)
            marks += row.label_qty * (liquidation - row.label_entry_fill) - row.label_entry_fee - np.array([
                fee(row.label_qty, price, True) for price in liquidation
            ])
        for equity in (*tuple(past + marks), past + orders.net_30.sum()):
            high = max(high, equity)
            drawdown = max(drawdown, high - equity)
        past += orders.net_30.sum()
    gains, losses = net[net > 0].sum(), -net[net < 0].sum()
    return {
        "decision_slots": len(bucket), "trades": len(net),
        "trade_coverage": round(len(net) / (3 * len(bucket)), 4),
        "top3_profitable_fraction_without_abstention": round(float((top.net_30 > 0).mean()), 4),
        "top3_net_expectancy_without_abstention": round(float(top.net_30.mean()), 2),
        "selected_net_expectancy": round(float(net.mean()), 2) if len(net) else None,
        "selected_net_pnl": round(float(net.sum()), 2),
        "profit_factor": round(float(gains / losses), 4) if losses else None,
        "portfolio_max_drawdown_inr": round(float(drawdown), 2),
    }


def main():
    output = ROOT / "opportunity-discovery-v1"
    output.mkdir(exist_ok=True)
    report_file = output / "summary.json"
    if report_file.exists():
        raise RuntimeError("Holdout already evaluated. Read the existing report.")
    symbols = [item["symbol"] for item in json.loads(MASTER.read_text(encoding="utf-8"))]
    frames = {symbol: load(symbol) for symbol in symbols}
    records = [row for symbol, frame in frames.items() for day, candles in frame.groupby(frame.index.date)
               for row in observations(symbol, str(day), candles)]
    data = pd.DataFrame(records).sort_values(["decision_at", "symbol"])
    data["market_r15"] = data.groupby("decision_at").r15.transform("median")
    data["relative_r15"] = data.r15 - data.market_r15
    # Full-universe cross sections only, so missing symbols never alter model inputs or ranks.
    data = data[data.groupby("decision_at").symbol.transform("size") == len(symbols)].reset_index(drop=True)
    data.index.name = "observation_id"
    inputs = data[["symbol", "session", "split", "decision_at", "last_completed_bar_start", *FEATURES]]
    inputs.to_csv(output / "features.csv.gz")
    data[[col for col in data if col.startswith(("end_", "mfe_", "mae_", "net_", "label_"))]].to_csv(
        output / "outcomes.csv.gz")
    eligible = data.dropna(subset=["net_30"])
    train, validation, test = (eligible[eligible.split == name] for name in ("train", "validation", "test"))
    assert train.end_30.max() < validation.decision_at.min() and validation.end_30.max() < test.decision_at.min()
    x, y = train[list(FEATURES)].to_numpy(), train.net_30.to_numpy()
    mean, std = x.mean(axis=0), x.std(axis=0)
    std[std == 0] = 1

    def design(matrix):
        return np.c_[np.ones(len(matrix)), (matrix - mean) / std]

    linear = np.linalg.lstsq(design(x), y, rcond=None)[0]
    import lightgbm as lgb
    import xgboost as xgb

    xgb_model = xgb.train({"max_depth": 3, "eta": .05, "seed": 42, "nthread": 2},
                          xgb.DMatrix(x, label=y, nthread=2), num_boost_round=80)
    lgb_model = lgb.train({"objective": "regression", "num_leaves": 8, "learning_rate": .05,
                           "seed": 42, "num_threads": 2, "verbosity": -1},
                          lgb.Dataset(x, label=y), num_boost_round=80)
    xgb_model.save_model(output / "xgboost.ubj")
    lgb_model.save_model(str(output / "lightgbm.txt"))
    report = {"status": "SHADOW_ONLY", "symbols": len(symbols), "observations": len(data),
              "protocol_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
              "split_dates": [TRAIN_END, VALIDATION_END, TEST_END],
              "limitations": ["Current-membership panel", "Historical spread is a proxy",
                              "Only 30-minute non-overlapping outcomes train models",
                              "Portfolio uses 3 simultaneous slots and minute marks, without live risk gates"],
              "splits": {}}
    for name, fold in (("validation", validation), ("test", test)):
        pred_x = fold[list(FEATURES)]
        preds = {"constant": np.repeat(y.mean(), len(fold)), "momentum": fold.relative_r15.to_numpy() * 25_000,
                 "linear": design(pred_x.to_numpy()) @ linear}
        preds["xgboost"] = xgb_model.predict(xgb.DMatrix(pred_x.to_numpy(), nthread=2))
        preds["lightgbm"] = lgb_model.predict(pred_x.to_numpy(), num_threads=2)
        report["splits"][name] = {"sessions": int(fold.session.nunique()),
                                  "models": {key: statistics(fold, pred, frames) for key, pred in preds.items()}}
    conditions = {}
    for feature in ("relative_r15", "rvol", "rv20", "vwap_gap"):
        low, high = train[feature].quantile([.2, .8])
        conditions[feature] = []
        for label, subset in (("bottom", test[test[feature] <= low]), ("top", test[test[feature] >= high])):
            conditions[feature].append({"bucket": label, "rows": len(subset),
                                        "net_expectancy": round(float(subset.net_30.mean()), 2),
                                        "profitable_fraction": round(float((subset.net_30 > 0).mean()), 4)})
    report["test_conditions_fixed_from_training"] = conditions
    report["test_horizons"] = {
        str(h): {"rows": len(subset), "profitable_fraction": float((subset[f"net_{h}"] > 0).mean()),
                 "median_mfe": float(subset[f"mfe_{h}"].median()), "median_mae": float(subset[f"mae_{h}"].median()),
                 "net_expectancy": float(subset[f"net_{h}"].mean())}
        for h in HORIZONS for subset in [data[data.split == "test"].dropna(subset=[f"net_{h}"])]}
    with report_file.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    print(json.dumps(report))


if __name__ == "__main__":
    main()
