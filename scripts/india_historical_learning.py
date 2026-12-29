"""Private India annual candle backfill, chronological replay and forward comparison."""

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from time import sleep
from types import SimpleNamespace

import pandas as pd

from scripts.india_market_opportunity_audit import IST, LIMITS, SESSION, STRATEGIES, fee
from scripts.india_reviewer_audit import metrics
from scripts.india_trade_shadow_replay import write_report
from scripts.upstox_historical_backfill import candle_csv, five_minute_cache
from scripts.upstox_quantitative_pilot import MANIFEST, ROOT as UPSTOX_ROOT
from stockmarket.core.ai.historical_learning import ROOT, has_validation_evidence
from stockmarket.core.ai.india_watch_replay import STEP, _exit
from stockmarket.core.data.provider import DataProviderError, DataQualityError
from stockmarket.core.data.upstox import UpstoxProvider
from stockmarket.core.india_charges import paper_entry_economics
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass
from stockmarket.core.paper_worker import PaperWorkerLease
from stockmarket.core.security import get_secret
from stockmarket.core.sizing import size_position

LEARNING = ROOT / "IN" / "annual-intraday"
CACHE = UPSTOX_ROOT / "historical-12m-5m"
LEDGER = Path("outputs/india-ai-watch-paper-v2/paper.db")
SCOPE = "IN_REAL_MARKET_UPSTOX_AI_LED_DIRECT_EXPERIMENT_WATCH_V2"
CHANGE = date(2026, 9, 30)
NSE_DECEMBER_2025 = frozenset(date(2025, 12, day) for day in (23, 24, 26, 29, 30, 31))
DECEMBER_2025_SOURCE = "https://nsearchives.nseindia.com/content/circulars/CMTR65587.pdf"
MEMBERSHIP_CHANGE_SOURCE = "https://www.niftyindices.com/Press_Release/ind_prs10082026.pdf"
BENCHMARKS = {"NIFTY50": "Nifty 50", "NIFTYBANK": "Nifty Bank", "NIFTYIT": "Nifty IT",
              "NIFTYPHARMA": "Nifty Pharma", "NIFTYAUTO": "Nifty Auto", "NIFTYMETAL": "Nifty Metal"}
ASSUMPTIONS = {"reference": (.002, 2.0), "stressed_execution": (.0035, 2.0), "reward_risk_1_5": (.002, 1.5)}
OHLCV = ("open", "high", "low", "close", "volume")


def five_minute_bars(minute):
    groups = minute.resample("5min")
    aggregated = groups.agg(dict(zip(OHLCV, ("first", "max", "min", "last", "sum"))))
    return aggregated.loc[groups.close.count().eq(5)]


def complete_days(frame, dates, calendar):
    if frame.empty:
        return {}
    dates = set(dates)
    result = {}
    for day, group in frame.groupby(frame.index.date):
        if day not in dates:
            continue
        bounds = pd.date_range(datetime.combine(day, calendar.open_time, IST),
                               datetime.combine(day, calendar.close_time_on(day), IST),
                               freq="5min", inclusive="left")
        rows = group.loc[(group.index >= bounds[0]) & (group.index <= bounds[-1]), list(OHLCV)]
        valid = (rows.notna().all(axis=1) & (rows.abs() != float("inf")).all(axis=1)
                 & (rows[["open", "high", "low", "close"]] > 0).all(axis=1)
                 & (rows.high >= rows[["open", "close", "low"]].max(axis=1))
                 & (rows.low <= rows[["open", "close"]].min(axis=1)) & (rows.volume >= 0))
        if len(rows) == len(bounds) and rows.index.equals(bounds) and valid.all():
            result[day] = rows
    return result


def membership(symbol, day, reviewed=None):
    if reviewed is not None and day in reviewed:
        return symbol in reviewed[day]
    return day < CHANGE if symbol == "WIPRO" else day >= CHANGE if symbol == "BSE" else True


def session_calendar(start, end, calendar):
    days = pd.date_range(start, end).date
    regular = [day for day in days
               if day in NSE_DECEMBER_2025
               or (calendar.is_trading_day(day) and day not in calendar.special_sessions
                   and calendar.close_time_on(day) == calendar.close_time)]
    uncovered = [str(day) for day in days if not calendar.is_covered(day)
                 and not date(2025, 12, 23) <= day <= date(2025, 12, 31)]
    return regular, uncovered


def simulate_signal(instrument, signal, bars, at, flatten, config):
    delay = at + STEP
    if delay not in bars.index or delay.time() >= SESSION.entry_cutoff:
        return None
    opening = bars.loc[delay]
    buy = signal.intent.order_side.value == "BUY"
    sign = 1 if buy else -1
    slip, min_rr = config
    if bars.loc[at - STEP, "volume"] <= 0 or sign * (opening.open - signal.entry_price) < 0:
        return None
    fill = opening.open * (1 + sign * slip)
    stop, target = signal.stop_loss, signal.take_profit
    if not all(value is not None for value in (stop, target)) or not min(stop, target) < fill < max(stop, target):
        return None
    quantity = size_position(instrument, signal.intent.order_side, entry_price=fill, stop_price=stop,
                             equity=100_000, available_cash=95_000, limits=LIMITS,
                             gross_exposure=0, sector_exposure=0).quantity
    if quantity <= 0:
        return None
    costs = paper_entry_economics(quantity, fill, target, stop, buy=buy, slippage=slip,
                                 fee_estimator=fee, stop_stress_bps=40)
    if (costs["net_pnl"] <= 0 or costs["stressed_net_reward_risk"] < min_rr
            or costs["stressed_net_stop_loss"] > 2_000):
        return None
    result = _exit(bars.loc[(bars.index >= delay) & (bars.index < flatten)], delay,
                   fill, stop, target, quantity, sign, slip, flatten, target_buffer=instrument.tick_size)
    if result["status"] == "CLOSED":
        return {**result, "direction": "LONG" if buy else "SHORT",
                "notional": round(quantity * fill, 2), "expected_net_rr": costs["stressed_net_reward_risk"]}
    return None


def replay_session(instrument, frame, day, *, all_slots=False):
    open_at = datetime.combine(day, SESSION.market_open, IST)
    flatten = datetime.combine(day, SESSION.square_off, IST)
    history = pd.concat([frame.loc[frame.index < open_at].tail(21), frame.loc[open_at:flatten]])
    rows = []
    done = set()
    for at in pd.date_range(datetime.combine(day, time(9, 45), IST),
                            datetime.combine(day, SESSION.entry_cutoff, IST), freq="15min", inclusive="left"):
        known = history.loc[:at - STEP]
        if known.empty or known.index[-1] != at - STEP:
            continue
        for name, strategy in STRATEGIES.items():
            if not all_slots and all((name, config) in done for config in ASSUMPTIONS):
                continue
            try:
                signal = strategy.evaluate(instrument, known, SESSION, as_of=at)
            except DataQualityError:
                continue
            if not signal.intent.is_entry or (signal.intent.order_side.value == "SELL" and not instrument.shortable):
                continue
            for configuration, costs in ASSUMPTIONS.items():
                if (name, configuration) in done or (all_slots and configuration != "reference"):
                    continue
                result = simulate_signal(instrument, signal, history, at, flatten, costs)
                rows.append({"session": day.isoformat(), "decision_at": at.isoformat(), "symbol": instrument.symbol,
                             "strategy": name, "configuration": configuration, "score": float(signal.confidence or 0),
                             "direction": "LONG" if signal.intent.order_side.value == "BUY" else "SHORT",
                             **(result or {"status": "NO_MODELED_FILL"})})
                if result and not all_slots:
                    done.add((name, configuration))
    return rows


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["strategy"], row["configuration"], row["direction"]].append(row)
    result = []
    for (strategy, config, side), entries in sorted(groups.items()):
        trades = [row for row in entries if row["status"] == "CLOSED"]
        stats = metrics(trades)
        result.append({"strategy": strategy, "configuration": config, "direction": side,
                       "signals": len(entries), "trade_sessions": len({row["session"] for row in trades}),
                       **stats, "win_rate": stats["winners"] / len(trades) if trades else None,
                       "mean_trade_notional": round(sum(row["notional"] for row in trades) / len(trades), 2)
                       if trades else None})
    return result


def saved_rankings(ledger, start, end):
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
        binding = db.execute("SELECT payload FROM audit_log WHERE action='PAPER_WORKER_BOUND' "
                             "ORDER BY seq DESC LIMIT 1").fetchone()
        if not binding or json.loads(binding[0]).get("data_scope") != SCOPE:
            raise ValueError("Unexpected India Watch ledger binding")
        saved = db.execute("SELECT payload FROM autonomous_research_runs WHERE as_of>=? AND as_of<? "
                           "AND status IN ('COMPLETE','PARTIAL') "
                           "AND json_extract(payload,'$.shortlist.status')='RESEARCH_COMPLETE'",
                           (start.isoformat(), end.isoformat())).fetchall()
    candidates = []
    for raw, in saved:
        shortlist = json.loads(raw)["shortlist"]
        if shortlist.get("evaluated_at"):
            candidates.append((datetime.fromisoformat(shortlist["evaluated_at"]), shortlist.get("candidates", ())))
    return sorted(candidates, key=lambda item: item[0])


def compare_selectors(rows, rankings, *, count=5):
    """Use only published, unexpired research at an identical strategy decision."""
    groups = defaultdict(list)
    for row in rows:
        groups[row["decision_at"], row["strategy"]].append(row)
    selected = {"deterministic": [], "ai_assisted": []}
    matched = 0
    for (stamp, _), choices in sorted(groups.items()):
        at = datetime.fromisoformat(stamp)
        snapshot = next(((published, candidates) for published, candidates in reversed(rankings)
                         if timedelta() <= at - published < timedelta(minutes=60)), None)
        if snapshot is None:
            continue
        _, candidates = snapshot
        ranks = {(item["instrument_id"].split(":", 1)[-1], item.get("direction")): item["rank"]
                 for item in candidates if item.get("decision") in {"BUY", "SHORT", "WATCH"}
                 and item.get("rank") is not None and item.get("expires_at")
                 and at < datetime.fromisoformat(item["expires_at"])}
        matched += 1
        selected["deterministic"].extend(sorted(choices, key=lambda row: (-row["score"], row["symbol"]))[:count])
        ai_choices = [row for row in choices if (row["symbol"], row["direction"]) in ranks]
        selected["ai_assisted"].extend(sorted(ai_choices, key=lambda row: ranks[row["symbol"], row["direction"]])[:count])
    return {"matched_strategy_slots": matched, "metrics": {key: summarize(value) for key, value in selected.items()}}


def load_cached(symbol, folder):
    chunks = [candle_csv(path) for path in sorted(folder.glob(f"{symbol}-????-??.csv"))]
    return pd.concat(chunks).sort_index() if chunks else pd.DataFrame()


def _instruments():
    rows = json.loads(MANIFEST.read_text(encoding="utf-8"))
    rows.append({**next(row for row in rows if row["symbol"] == "INFY"), "symbol": "WIPRO",
                 "name": "Wipro Ltd.", "provider_symbol": "NSE_EQ|INE075A01022"})
    market = default_markets().get("IN")
    instruments = {}
    for row in rows:
        values = {key: value for key, value in row.items() if key not in {"market", "asset_class"}}
        instruments[row["symbol"]] = market.instrument(asset_class=AssetClass(row["asset_class"]), **values)
    return instruments


def _protocol(end):
    end_stamp = pd.Timestamp(end)
    start = (end_stamp - pd.DateOffset(years=1) + pd.Timedelta(days=1)).date()
    validation = (end_stamp - pd.DateOffset(months=4) + pd.Timedelta(days=1)).date()
    test = (end_stamp - pd.DateOffset(months=2) + pd.Timedelta(days=1)).date()
    return {"start": str(start), "end": str(end), "validation_start": str(validation), "test_start": str(test),
            "forward_after": datetime.now(timezone.utc).isoformat(), "assumptions": ASSUMPTIONS,
            "selection": "Top five per matched strategy slot; confidence versus recorded AI rank",
            "schedule": "15-minute observation slots, five-minute candles, entry at next bar open",
            "historical_sources": [DECEMBER_2025_SOURCE, MEMBERSHIP_CHANGE_SOURCE],
            "known_prior_research_sessions": _prior_research_sessions(),
            "history_sha256": sha256(MANIFEST.read_bytes()).hexdigest()}


def _prior_research_sessions():
    """Exclude dates already visible in local study reports or paper review archives."""
    prior = set()
    for pattern in ("*/summary.json", "*/inputs.json"):
        for path in UPSTOX_ROOT.glob(pattern):
            data = json.loads(path.read_text(encoding="utf-8"))
            for key in ("sessions", "dates"):
                for value in data.get(key, ()):
                    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                        prior.add(value)
    for directory, pattern in ((Path("outputs/india-market-audit"), "audit-????-??-??-*.json"),
                               (LEDGER.parent / "closing-evidence", "????-??-??-*.json")):
        for path in directory.glob(pattern):
            stamp = re.search(r"\d{4}-\d{2}-\d{2}", path.name)
            if stamp:
                prior.add(stamp[0])
    if LEDGER.is_file():
        with closing(sqlite3.connect(LEDGER.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            for stamp, in db.execute("SELECT DISTINCT substr(evaluation_as_of,1,10) FROM generated_strategy_signals"):
                if stamp:
                    prior.add(stamp)
    return sorted(prior)


def _reviewed_membership(path, instruments):
    if path is None:
        return {}, []
    report = json.loads(path.read_text(encoding="utf-8"))
    sessions = {}
    for stamp, symbols in report["sessions"].items():
        if len(set(symbols)) != 50 or not set(symbols) <= instruments.keys():
            raise ValueError("Reviewed membership needs 50 uniquely mapped instruments per session")
        sessions[date.fromisoformat(stamp)] = set(symbols)
    sources = report["source_references"]
    if not sources or not all(isinstance(ref, str) and ref.strip() for ref in sources):
        raise ValueError("Reviewed historical membership requires source references")
    return sessions, sources


def _qualified_findings(observed, folds, boundaries, membership_sources):
    if not membership_sources:
        return []
    names = ("development", "validation", "test")
    indexes = {name: {(r["strategy"], r["configuration"], r["direction"]): r for r in observed[name]}
               for name in names}
    results = []
    for key in sorted(set.intersection(*(set(indexes[name]) for name in names))):
        statistics = {name: indexes[name][key] for name in names}
        evidence = {
            "pattern_id": ":".join(("IN", *key)), "strategy": key[0], "configuration": key[1],
            "direction": key[2], "price_evidence": "REAL_MARKET_HISTORICAL", "point_in_time_membership": True,
            "point_in_time_features": True, "test_frozen_before_replay": True,
            "covered_sessions": sorted({row["session"] for name in names for row in folds[name]
                                        if (row["strategy"], row["configuration"], row["direction"]) == key
                                        and row["status"] == "CLOSED"}),
            "source_references": membership_sources, "external_ai_permitted": False,
            "folds": {name: {"start": str(window[0]), "end": str(window[1]),
                             "sample": statistics[name]["closed_trades"],
                             "expectancy": statistics[name]["net_expectancy_inr"],
                             "profit_factor": statistics[name]["profit_factor"]}
                      for name, window in zip(names, boundaries)},
        }
        if has_validation_evidence(evidence):
            results.append({**evidence, "validation_status": "VALIDATED_SHADOW_ONLY", "statistics": statistics})
    return results


def run(args):
    output = LEARNING if args.version == "default" else LEARNING / args.version
    output.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    protocol_file = output / "protocol.json"
    membership_hash = sha256(args.membership.read_bytes()).hexdigest() if args.membership else None
    if not protocol_file.exists():
        write_report(protocol_file, {**_protocol(args.end), "membership_sha256": membership_hash})
    protocol = json.loads(protocol_file.read_text(encoding="utf-8"))
    if "known_prior_research_sessions" not in protocol:
        protocol.update(known_prior_research_sessions=_prior_research_sessions(),
                        historical_sources=[DECEMBER_2025_SOURCE, MEMBERSHIP_CHANGE_SOURCE])
        write_report(protocol_file, protocol)
    if protocol.get("membership_sha256") != membership_hash:
        raise ValueError("Historical membership inputs differ from the frozen study")
    if protocol.get("assumptions") != {name: list(values) for name, values in ASSUMPTIONS.items()}:
        raise ValueError("Execution assumptions differ from the frozen study")
    write_report(LEARNING / "latest.json", {"version": args.version})
    start, end, validation, test = (date.fromisoformat(protocol[key]) for key in (
        "start", "end", "validation_start", "test_start"))
    through = max(args.end, end)
    calendar = default_markets().get("IN").calendar_for("XNSE")
    sessions, uncovered = session_calendar(start, through, calendar)
    instruments = _instruments()
    reviewed, membership_sources = _reviewed_membership(args.membership, instruments)
    equity_symbols = set(instruments)
    feeds = {**instruments, **{symbol: SimpleNamespace(symbol=symbol, provider_symbol="NSE_INDEX|" + name)
                             for symbol, name in BENCHMARKS.items()}}
    coverage = {}
    progress = {"status": "DOWNLOADING", "protocol": protocol, "instruments_completed": 0,
                "instruments_total": len(feeds), "uncovered_calendar_dates": uncovered}
    write_report(output / "progress.json", progress)
    try:
        provider = None
        if not args.cached_only:
            secret = get_secret("UPSTOX_ANALYTICS_TOKEN", required=False)
            token = secret.reveal() if secret else Path("secrets/upstockssecret.txt").read_text(encoding="utf-8-sig").strip()
            provider = UpstoxProvider(instruments, token, markets=None)
        for symbol, instrument in feeds.items():
            dates = [day for day in sessions if symbol not in equity_symbols or membership(symbol, day, reviewed)]
            if provider:
                coverage[symbol] = five_minute_cache(
                    instrument, dates, calendar, CACHE, provider, old_cache=UPSTOX_ROOT / "historical-12m-1m",
                    optional=symbol not in equity_symbols)
            else:
                available = complete_days(load_cached(symbol, CACHE), dates, calendar)
                coverage[symbol] = {"complete": len(available), "expected": len(dates),
                                    "missing": [str(day) for day in dates if day not in available]}
            progress.update(instruments_completed=len(coverage), last_instrument=symbol,
                            coverage={key: {"complete": value["complete"], "expected": value["expected"]}
                                      for key, value in coverage.items()})
            write_report(output / "progress.json", progress)
    except (OSError, DataProviderError) as exc:
        reason = str(exc) if isinstance(exc, DataProviderError) else type(exc).__name__
        write_report(output / "progress.json", {**progress, "status": "DATA_ACCESS_BLOCKED", "reason": reason})
        print(reason, flush=True)
        return False
    write_report(output / "coverage.json", coverage)
    frozen_id = sha256(protocol_file.read_bytes() +
                       Path(__file__).read_bytes()).hexdigest()[:12]
    checkpoints = output / frozen_id
    checkpoints.mkdir(exist_ok=True)
    historical, forward = [], []
    progress.update(status="REPLAYING", symbols_replayed=0, symbols_to_replay=len(instruments))
    write_report(output / "progress.json", progress)
    for symbol, instrument in instruments.items():
        frame = load_cached(symbol, CACHE)
        complete = complete_days(frame, [day for day in sessions if membership(symbol, day, reviewed)], calendar)
        for month, dates in _months(complete).items():
            checkpoint = checkpoints / f"{symbol}-{month}.json"
            cached = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else {}
            for day in dates:
                key = str(day)
                context = pd.concat([frame.loc[frame.index.date < day].tail(21), complete[day]])
                fingerprint = sha256(pd.util.hash_pandas_object(context, index=True).values.tobytes()).hexdigest()
                old = cached.get(key) or {}
                if old.get("sha256") != fingerprint:
                    cached[key] = {"sha256": fingerprint, "rows": replay_session(
                        instrument, context, day, all_slots=day > end)}
                (historical if day <= end else forward).extend(cached[key]["rows"])
            write_report(checkpoint, cached)
        progress["symbols_replayed"] += 1
        write_report(output / "progress.json", progress)
    folds = {"development": [], "validation": [], "test": []}
    prior = set(protocol["known_prior_research_sessions"])
    for row in historical:
        day = date.fromisoformat(row["session"])
        if day >= validation and row["session"] in prior:
            continue
        folds["development" if day < validation else "validation" if day < test else "test"].append(row)
    frozen_at = datetime.fromisoformat(protocol["forward_after"])
    future_rows = [row for row in forward if datetime.fromisoformat(row["decision_at"]) > frozen_at]
    rankings = saved_rankings(LEDGER, datetime.combine(end + timedelta(days=1), time.min, IST).astimezone(timezone.utc),
                              datetime.combine(through + timedelta(days=1), time.min, IST).astimezone(timezone.utc))
    comparison = compare_selectors(future_rows, rankings)
    observations = {key: summarize(value) for key, value in folds.items()}
    historical_sessions = [day for day in sessions if day <= end]
    verified_membership = bool(historical_sessions and all(day in reviewed for day in historical_sessions))
    coverage_ok = not uncovered and not any(date.fromisoformat(day) <= end for symbol in instruments
                                            for day in coverage[symbol]["missing"])
    boundaries = ((start, validation - timedelta(days=1)), (validation, test - timedelta(days=1)), (test, end))
    findings = _qualified_findings(observations, folds, boundaries,
                                   membership_sources if verified_membership and coverage_ok else [])
    report = {"status": "SHADOW_ONLY", "market": "IN", "protocol": protocol, "through": str(through),
              "available_at": datetime.now(timezone.utc).isoformat(), "coverage": coverage,
              "fold_metrics": observations, "forward_comparison": comparison,
              "forward_status": "OBSERVED" if comparison["matched_strategy_slots"] else "AWAITING_FORWARD_SESSIONS",
              "validated_findings": findings, "external_ai_permitted": False,
              "point_in_time_membership": verified_membership,
              "complete_historical_equity_coverage": coverage_ok,
              "prior_research_sessions_excluded": sorted(str(day) for day in historical_sessions
                                                          if day >= validation and str(day) in prior),
              "confidence": "HELD_OUT_SHADOW_EVIDENCE" if findings else "INSUFFICIENT_FOR_VALIDATED_FINDINGS",
              "limitations": ["Corporate-action continuity is unverified." if verified_membership else
                              "Known WIPRO/BSE rebalance applied; full historical constituent and corporate-action history is unverified.",
                              "Observational stock-session cohorts, no portfolio simulation or historical order-book fills.",
                              "Uses existing deterministic strategies; active AI Plan has no reconstructed historical recommendations.",
                              "No short simulation for instruments without verified short eligibility.",
                              "Benchmarks and sector candles are context only. Missing bars exclude affected stock sessions.",
                              "Known previously inspected sessions are excluded from the two holdout folds."]}
    write_report(output / "report.json", report)
    write_report(output / "progress.json", {**progress, "status": "COMPLETE_SHADOW_REPORT"})
    print(json.dumps({"status": report["status"], "through": report["through"],
                      "forward_status": report["forward_status"]}), flush=True)
    return True


def _months(days):
    result = defaultdict(list)
    for day in days:
        result[day.strftime("%Y-%m")].append(day)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end", type=date.fromisoformat, default=datetime.now(IST).date() - timedelta(days=1))
    parser.add_argument("--cached-only", action="store_true")
    parser.add_argument("--membership", type=Path, help="Reviewed per-session symbol lists and source references")
    parser.add_argument("--version", default="default", help="New explicit version for a changed membership input")
    parser.add_argument("--status", action="store_true", help="Read local progress without starting the job")
    parser.add_argument("--follow", action="store_true", help="After the initial run, update after each NSE close")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9-]{1,48}", args.version):
        parser.error("Use a version with letters, numbers or hyphens")
    if args.status:
        from stockmarket.core.ai.historical_learning import annual_learning

        progress, report = annual_learning()
        print(json.dumps(progress or {"status": "NOT_STARTED"}))
        return
    if args.end >= datetime.now(IST).date():
        parser.error("Initial range must end before today's session")
    LEARNING.mkdir(parents=True, exist_ok=True)
    lease = PaperWorkerLease(str(LEARNING / "annual"), machine_wide=True)
    try:
        success = run(args)
        while args.follow and success:
            sleep(60)
            now = datetime.now(IST)
            calendar = default_markets().get("IN").calendar_for("XNSE")
            if (now.date() > args.end and calendar.is_trading_day(now.date())
                    and now.time() >= time(16)):
                args.end = now.date()
                success = run(args)
    finally:
        lease.close()
    if not success:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
