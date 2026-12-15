"""Create one subscription-funded advisory review from a closed synthetic session."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from scripts.deploy_india_evidence_when_flat import write_report
from scripts.india_paper_worker_profiles import (
    ROOT, assert_original_listener, flat_check, listener, online, powershell, read_profile,
    request, start, validate_clone, wait_until_healthy,
)
from stockmarket.core.ai.market_audit_learning import GUIDANCE, PAPER_LEARNING_ROOTS
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.india_charges import estimate_cnc_leg, paper_round_trip
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass, Instrument
from stockmarket.core.us_paper_costs import US_PAPER_FRICTION_BPS, us_paper_fee


def trade_observation(db, outcome, profile, market, zone):
    iid = outcome["instrument_id"]
    opened = datetime.fromisoformat(outcome["opened_at"])
    closed = datetime.fromisoformat(outcome["closed_at"])
    entry = outcome["entry_price"]
    buy = outcome["side"] == "LONG"
    qty = outcome["entry_quantity"]
    proposal = db.execute(
        "SELECT p.proposal_payload, s.payload FROM proposal_submissions p "
        "JOIN orders o ON o.client_order_id=p.client_order_id "
        "LEFT JOIN generated_strategy_signals s ON s.signal_id=o.signal_id "
        "WHERE o.instrument_id=? AND o.trade_intent IN ('BUY','SHORT_SELL') "
        "AND o.timestamp<=? ORDER BY o.timestamp DESC LIMIT 1",
        (iid, outcome["opened_at"])).fetchone()
    bracket = json.loads(proposal[0]) if proposal else {}
    generation = json.loads(proposal[1]) if proposal and proposal[1] else {}
    provenance = generation.get("provenance") or {}
    symbol, exchange, region, asset, currency, timezone, tick, lot = db.execute(
        "SELECT symbol, exchange, market, asset_class, currency, timezone, tick_size, lot_size "
        "FROM instruments WHERE instrument_id=?", (iid,)).fetchone()
    instrument = Instrument(iid, symbol, exchange, region, AssetClass(asset), currency, timezone, tick, lot)
    feed = MockProvider({iid: instrument}, synthetic_india=market == "IN", synthetic_us=market == "US",
                        clock=lambda: mark_at)
    mark_at = opened
    moves = [0.0, (outcome["exit_price"] - entry) * (1 if buy else -1)]
    while mark_at <= closed:
        moves.append((feed.get_quote(instrument).price - entry) * (1 if buy else -1))
        mark_at = mark_at.replace(second=0, microsecond=0) + timedelta(minutes=1)
    fee = us_paper_fee if market == "US" else lambda q, p, sell: estimate_cnc_leg(
        q, p, sell=sell, delivery=False, conservative=False)
    friction = US_PAPER_FRICTION_BPS if market == "US" else float(
        profile["environment"]["MAX_SLIPPAGE_BPS"])
    alternatives = {}
    for minutes in (15, 30, 60):
        mark_at = opened + timedelta(minutes=minutes)
        if mark_at >= closed:
            continue
        price = feed.get_quote(instrument).price
        estimate = paper_round_trip(qty, entry, price, buy=buy, slippage=friction / 10000,
                                    fee_estimator=fee)["net_pnl"]
        alternatives[str(minutes)] = round(estimate, 2)
    bar_time = provenance.get("data_timestamp")
    bar_observation = {}
    if bar_time:
        bar = datetime.fromisoformat(bar_time)
        mark_at = bar + timedelta(minutes=5)
        bars = feed.get_ohlcv(instrument, "5m", bar - timedelta(minutes=25), mark_at)
        known = bars.loc[bars.index <= bar]
        if len(known) >= 2:
            history, last = known.iloc[:-1], known.iloc[-1]
            bar_observation = {
                "bar_at": bar.astimezone(zone).isoformat(),
                "minutes_after_bar_close": round((opened - bar).total_seconds() / 60 - 5, 2),
                "prior_completed_bar_return_pct": round((last["close"] / history.iloc[-1]["close"] - 1) * 100, 3),
                "volume_ratio_to_previous_available_bars": round(last["volume"] / history["volume"].mean(), 3),
            }
    batch = db.execute("SELECT payload FROM autonomous_research_runs WHERE run_id=?",
                       (bracket.get("run_id"),)).fetchone()
    receipt = ((json.loads(batch[0]).get("shortlist") or {}).get("learning_receipt") or {}) if batch else {}
    return {
        "symbol": iid.split(":", 1)[-1], "direction": outcome["side"], "quantity": qty,
        "strategy": (outcome.get("attribution") or {}).get("strategy_id"),
        "entry_at": opened.astimezone(zone).isoformat(), "exit_at": closed.astimezone(zone).isoformat(),
        "entry_fill": entry, "exit_fill": outcome["exit_price"], "exit_reason": outcome["exit_reasons"],
        "entry_conditions": outcome["entry_reasons"], "entry_bar_reconstructed": bar_observation,
        "trigger": bracket.get("entry_price"), "target": bracket.get("target_price"),
        "stop": bracket.get("stop_price"),
        "target_distance_from_fill": round(abs(bracket["target_price"] - entry), 4) if bracket.get("target_price") else None,
        "stop_distance_from_fill": round(abs(bracket["stop_price"] - entry), 4) if bracket.get("stop_price") else None,
        "net": round(outcome["net_pnl"], 2), "fees": round(outcome["fees"], 2),
        "slippage_in_fills": round(outcome["slippage"], 2),
        "gross_mfe": round(max(moves) * qty, 2), "gross_mae": round(-min(moves) * qty, 2),
        "counterfactual_fixed_minutes_net": alternatives,
        "entry_learning_version": receipt.get("version"),
    }


def collect(profile, path, market, day, zone):
    tag = "INDIA" if market == "IN" else "US"
    outcomes = [r for r in request(profile, "/paper/outcomes?limit=1000")["outcomes"]
                if datetime.fromisoformat(r["closed_at"]).astimezone(zone).date() == day]
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        shadow = db.execute(
            "SELECT payload FROM audit_log WHERE entity_id=? AND action=? ORDER BY seq DESC LIMIT 1",
            (f"{tag.lower()}-synthetic-shadow-{day}", f"{tag}_SHADOW_SUMMARY")).fetchone()
        if shadow is None:
            return None
        summary = json.loads(shadow[0])
        rows = summary["rows"]
        reports = []
        applied = Counter()
        rejections = Counter()
        for stamp, raw in db.execute("SELECT created_at,payload FROM autonomous_research_runs ORDER BY created_at"):
            if datetime.fromisoformat(stamp).astimezone(zone).date() == day:
                shortlist = json.loads(raw).get("shortlist") or {}
                if shortlist:
                    reports.append((shortlist.get("status"), len(shortlist.get("candidates", []))))
                    if receipt := shortlist.get("learning_receipt"):
                        applied[receipt["version"]] += 1
        for stamp, raw in db.execute("SELECT updated_at,payload FROM autonomous_paper_cycle_candidates"):
            if datetime.fromisoformat(stamp).astimezone(zone).date() != day:
                continue
            trace = json.loads(raw).get("decision_trace") or {}
            if reason := trace.get("reason"):
                rejections[str(reason).split(":", 1)[0]] += 1
        trades = [trade_observation(db, row, profile, market, zone) for row in outcomes]
    cohorts = {}
    for trade, outcome in zip(trades, outcomes):
        version = trade["entry_learning_version"] or "NO_VERIFIED_RECEIPT"
        cohorts.setdefault(version, []).append(outcome["net_pnl"])
    comparison = {
        version: {"closed": len(values), "wins": sum(value > 0 for value in values),
                  "losses": sum(value < 0 for value in values),
                  "net": round(sum(values), 2), "expectancy": round(sum(values) / len(values), 2)}
        for version, values in cohorts.items()
    }
    return {
        "market": market, "session": day.isoformat(), "currency": "INR" if market == "IN" else "USD",
        "source": "SYNTHETIC_SOFTWARE_TEST_ONLY",
        "after_cost_net": round(sum(r["net_pnl"] for r in outcomes), 2),
        "trades": trades, "rejection_row_counts": dict(rejections),
        "research_batch_status_counts": dict(Counter(status for status, _ in reports if status)),
        "shortlist_rows": sum(count for _, count in reports), "shadow_coverage": len(rows),
        "research_batches_by_guidance_version": dict(applied), "trade_cohorts": comparison,
        "shadow_observations": [{
            "symbol": row["symbol"], "samples": row["samples"],
            "decision": (row.get("first_assessment") or row["initial"]).get("decision"),
            "hypothetical_net": row["hypothetical_net_pnl"],
            "exit": (row.get("exit") or {}).get("reason"),
        } for row in rows],
        "method": "Synthetic minute marks and recorded fills for excursions; fixed elapsed exits "
                  "use existing modeled costs and the same entry. Shadow observations are independent "
                  "hypotheses and do not imply executable missed trades. Rejection rows can repeat.",
    }


def analyze(evidence, executable):
    prompt = (
        "Write a short closing analysis of these synthetic paper records. Use only the supplied evidence. "
        "Separate booked trades from shadow hypotheses. Analyze loss/win magnitude, timing, momentum, "
        "volume, bracket distance, costs, excursions and fixed-time alternatives where present. "
        "Treat one session as an exploratory sample, propose verification checks, and do not change "
        "strategy or claim profitability. Do not read files, run tools, or use external data. "
        + json.dumps(evidence, separators=(",", ":"), default=str)
    )
    return subscription_request(prompt, executable)


def subscription_request(prompt, executable):
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in {"OPENAI_API_KEY", "CODEX_API_KEY", "AI_API_KEY", "AI_API_KEY_FILE"}}
    with TemporaryDirectory(prefix="paper-close-codex-") as folder:
        opts = {"cwd": folder, "env": env, "capture_output": True, "encoding": "utf-8", "errors": "replace"}
        login = subprocess.run([executable, "login", "status"], timeout=10, **opts)
        if login.returncode or "Logged in using ChatGPT" not in (login.stdout + login.stderr):
            raise RuntimeError("ChatGPT subscription login unavailable")
        result = subprocess.run(
            [executable, "exec", "--skip-git-repo-check", "--ignore-user-config", "--ephemeral",
             "--sandbox", "read-only", "-c", 'web_search="disabled"', "-"],
            input=prompt, timeout=120, **opts)
        if result.returncode or not result.stdout.strip():
            raise RuntimeError("Subscription closing request unavailable")
        return result.stdout.strip()


def deploy_india_receipts(profile):
    validate_clone(profile)
    before = flat_check(profile)
    pid = assert_original_listener(profile)
    powershell(f"Stop-Process -Id {pid} -ErrorAction Stop")
    deadline = monotonic() + 20
    while online(8004) and monotonic() < deadline:
        sleep(.25)
    start(profile)
    after = wait_until_healthy(profile, before)
    replacement = listener(8004)
    if not replacement or replacement == pid:
        raise RuntimeError("replacement listener is not verified")
    profile["observed_pid"] = replacement
    assert_original_listener(profile)
    write_report(ROOT / "config/india-paper-worker-8004.json", profile)
    return {"status": "DEPLOYED", "worker_pid": replacement, "protection": after["protection"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=("IN", "US"))
    parser.add_argument("--session", type=date.fromisoformat, required=True)
    parser.add_argument("--deploy-india-receipts", action="store_true")
    parser.add_argument("--codex-executable", default="codex")
    args = parser.parse_args()
    market, day = args.market, args.session
    if args.deploy_india_receipts and market != "IN":
        parser.error("the guarded receipt deployment applies only to India 8004")
    info = default_markets().get(market)
    zone = ZoneInfo(info.timezone)
    close = datetime.combine(day, info.close_time_on(day), zone)
    if datetime.now(zone) < close:
        parser.error("closing analysis requires a finished regular session")
    root = PAPER_LEARNING_ROOTS[market]
    profile = read_profile(8004) if market == "IN" else {
        "port": 8000, "environment": {"API_TOKEN_FILE": "secrets/local_dashboard.secret"}}
    ledger = Path(profile["database_path"]) if market == "IN" else root / "us-synthetic-paper.db"
    report_path = root / f"paper-close-learning-{day}.json"
    for _ in range(30):
        try:
            evidence = collect(profile, ledger, market, day, zone)
        except (RuntimeError, OSError, sqlite3.OperationalError):
            evidence = None
        if evidence is not None:
            break
        sleep(10)
    else:
        raise RuntimeError("closed synthetic shadow summary unavailable")
    report = {**evidence, "status": "ANALYSIS_IN_PROGRESS"}
    with report_path.open("x", encoding="utf-8") as claim:
        json.dump(report, claim, default=str)
    try:
        report["analysis"] = analyze(evidence, args.codex_executable)
        ids = ["limited_evidence", "execution_friction", "late_shortlist"]
        if any(row["net"] < 0 for row in evidence["trades"]):
            ids.append("loss_asymmetry")
        if evidence["shadow_coverage"]:
            ids.extend(["discovery_gap", "direction_mismatch"])
        report["guidance_ids"] = ids
        report["guidance"] = [GUIDANCE[key] for key in ids]
        report["available_at"] = datetime.now(zone).isoformat()
        report["guidance_version"] = "paper-close-v1-" + sha256(json.dumps(
            [market, day.isoformat(), report["available_at"], ids]).encode()).hexdigest()[:16]
        report["status"] = "COMPLETE"
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        report.update(status="AI_UNAVAILABLE", error=type(exc).__name__)
    write_report(report_path, report)
    if args.deploy_india_receipts and report["status"] == "COMPLETE":
        try:
            report["receipt_deployment"] = deploy_india_receipts(profile)
        except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            report["receipt_deployment"] = {"status": "BLOCKED_OR_FAILED", "error": str(exc)}
        write_report(report_path, report)
    print(report["status"], report_path)


if __name__ == "__main__":
    main()
