"""Local India shadow observer. Read-only paper snapshots; candle reads only after close."""
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import sleep
from types import SimpleNamespace

import numpy as np

from scripts.india_historical_learning import LEDGER, SCOPE, UpstoxProvider
from scripts.india_opportunity_learning import (
    HOME, IST, CAL, MANIFEST, RULES, START, SCENARIOS, _instruments, episodes, freeze,
    grid, slot, tables, write_report,
)
from stockmarket.core.data.provider import DataProviderError


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def protocol(now):
    history = read(HOME / "historical.json")
    if history["version"] != freeze():
        raise ValueError("Frozen research implementation differs")
    path = HOME / "protocol.json"
    version = sha256(Path(__file__).read_bytes() + history["version"].encode()).hexdigest()
    if not path.exists():
        write_report(path, dict(version=version, frozen_at=now.isoformat(), rules=RULES,
                                symbols=sorted(x["symbol"] for x in read(MANIFEST))))
    frozen = read(path)
    if frozen["version"] != version:
        raise ValueError("New protocol required")
    return frozen, history


def snapshot(day):
    start = datetime.combine(day, time.min, IST).astimezone(timezone.utc)
    bounds = (start.isoformat(), (start+timedelta(days=1)).isoformat())
    with closing(sqlite3.connect(LEDGER.resolve().as_uri()+"?mode=ro", uri=True, timeout=.5)) as db:
        db.execute("BEGIN")
        binding = db.execute("SELECT payload FROM audit_log WHERE action='PAPER_WORKER_BOUND' "
                             "ORDER BY seq DESC LIMIT 1").fetchone()
        if not binding or json.loads(binding[0]).get("data_scope") != SCOPE:
            raise ValueError("Wrong paper ledger")
        risks = []
        for stamp, status, reason, payload in db.execute(
                "SELECT evaluated_at,status,reason,payload FROM risk_evaluations "
                "WHERE evaluated_at>=? AND evaluated_at<? ORDER BY evaluated_at", bounds):
            row = json.loads(payload)
            p = row.get("provenance") or {}
            costs = p.get("expected_round_trip_after_costs") or {}
            risks.append(dict(at=stamp, symbol=row.get("symbol"), side=row.get("side"), status=status,
                              reason=reason, entry=row.get("entry_price"), stop=row.get("stop_price"),
                              target=(p.get("signal_summary") or {}).get("target_price"),
                              stressed_rr=costs.get("stressed_net_reward_risk")))
        trades = []
        for payload, in db.execute("SELECT payload FROM paper_outcomes WHERE closed_at>=? AND closed_at<?", bounds):
            row = json.loads(payload)
            trade = {k: row.get(k) for k in ("instrument_id", "side", "opened_at", "closed_at", "entry_price",
                                             "exit_price", "gross_pnl", "fees", "net_pnl")}
            ids = row.get("fill_ids") or []
            fills = [db.execute("SELECT price,quantity,fee,side FROM fills WHERE fill_id=?", (k,)).fetchone()
                     for k in ids]
            trade["reconciled"] = False
            if fills and all(fills) and len(set(ids)) == len(ids) and row.get("net_pnl") is not None:
                cash = sum(price*q*(1 if side=="SELL" else -1)-fee for price,q,fee,side in fills)
                flat = sum(q*(1 if side=="SELL" else -1) for _,q,_,side in fills)==0
                trade["reconciled"] = flat and abs(cash-row["net_pnl"]) < .02
            trades.append(trade)
        filled = db.execute("SELECT count(*) FROM fills WHERE timestamp>=? AND timestamp<?", bounds).fetchone()[0]
        last = db.execute("SELECT MAX(updated_at) FROM autonomous_paper_cycles WHERE created_at>=? AND created_at<?",
                          bounds).fetchone()[0]
    return dict(session=str(day), last_cycle=last, fills=filled, closed=len(trades), trades=trades, risks=risks,
                net_inr=round(sum(t["net_pnl"] for t in trades), 2),
                reconciled=sum(t["reconciled"] for t in trades))


def validate_risks(paper, frames):
    for item in paper["risks"]:
        item["review"] = "insufficient_evidence"
        bars = frames.get(item["symbol"])
        if bars is None or not all(item[k] for k in ("target", "stop", "entry")):
            continue
        # Never attribute a move earlier in the decision candle to the decision.
        at = datetime.fromisoformat(item["at"]).astimezone(IST)
        first = slot(at.time())+1
        path = bars[first:min(first+24, slot(time(15, 20)))]
        if not len(path) or not np.isfinite(path).all() or item["side"] not in ("BUY", "SELL"):
            continue
        buy = item["side"] == "BUY"
        item["review"] = "neither"
        for _, high, low, _, _ in path:
            if (low <= item["stop"] if buy else high >= item["stop"]):
                item["review"] = "stop_first"
                break
            if (high >= item["target"] if buy else low <= item["target"]):
                item["review"] = "target_first"
                break


def collect(day, frozen, paper):
    instruments = _instruments()
    token = Path("secrets/upstockssecret.txt").read_text(encoding="utf-8-sig").strip()
    provider = UpstoxProvider(instruments, token, markets=None)
    frames, missing = {}, []
    try:
        for symbol in ["NIFTY50", *frozen["symbols"]]:
            inst = (SimpleNamespace(provider_symbol="NSE_INDEX|Nifty 50")
                    if symbol == "NIFTY50" else instruments[symbol])
            try:
                raw = provider.get_ohlcv(inst, "5m", datetime.combine(day, START, IST),
                                         datetime.combine(day, time(15, 30), IST)).tz_convert(IST)
                bars = grid(raw, day)
                if not np.isfinite(bars).all():
                    missing.append(symbol)
                frames[symbol] = bars
            except DataProviderError as exc:
                missing.append(symbol)
                if symbol == "NIFTY50" or any(code in str(exc) for code in ("401", "403", "429")):
                    break
            sleep(.5)
    finally:
        provider.close()
    validate_risks(paper, frames)
    complete = len(frames)==len(frozen["symbols"])+1 and not missing
    fold = "forward" if day > datetime.fromisoformat(frozen["frozen_at"]).date() else "retrospective"
    rows = []
    if "NIFTY50" in frames:
        for symbol in frozen["symbols"]:
            if symbol in frames:
                rows.extend(episodes(symbol, instruments[symbol], day, frames[symbol], frames["NIFTY50"], fold))
    return dict(version=frozen["version"], session=str(day), fold=fold, paper=paper, complete=complete,
                calendar_verified=CAL.is_covered(day), missing=missing, observed=len(frames), rows=rows,
                collected_at=datetime.now(IST).isoformat())


def rank(stats):
    """Rank by development only. Later splits can veto but cannot select a better rule."""
    cells = {(r["rule"], r["fold"], r["execution"], r["cohort"]): r for r in stats if r["by"]=="rule"}
    ranking = []
    for rule in RULES:
        base = cells.get((rule,"development","adverse","all"), {})
        failures = set()
        for fold in ("development","validation","forward"):
            for scenario in SCENARIOS:
                cell = cells.get((rule,fold,scenario,"passed"), {})
                if (cell.get("n", 0)<30 or cell.get("independent_dates", 0)<10
                        or cell.get("unresolved") or cell.get("target_hits", 0)<5):
                    failures.add(fold+" insufficient evidence")
                elif cell["daily_score"] <= 0 or cell["expectancy"] <= 0:
                    failures.add(fold+" weak net results")
        ranking.append(dict(rule=rule, score=base.get("daily_score"), eligible=not failures,
                            reason=", ".join(sorted(failures)) or "independent evidence available"))
    return sorted(ranking, key=lambda x: x["score"] if x["score"] is not None else -1e9, reverse=True)


def refresh(now):
    frozen, history = protocol(now)
    day = now.date()
    paper = snapshot(day)
    write_report(HOME / (str(day)+".paper.json"), paper)
    final = HOME / (str(day)+".json")
    if (now.time() >= time(16) and day.weekday()<5 and not final.exists()
            and (not CAL.is_covered(day) or CAL.is_trading_day(day))):
        result = collect(day, frozen, paper)
        write_report(final if result["complete"] else HOME / (str(day)+".partial.json"), result)
    rows, dates = [], []
    for file in sorted(HOME.glob("????-??-??.json")):
        data = read(file)
        if data["version"] != frozen["version"] or not data["complete"]:
            continue
        if data["fold"]=="forward":
            dates.append(data["session"])
            rows.extend(data["rows"])
    stats = tables(rows, {"forward":dates})
    ranking = rank(history["tables"]+stats)
    watch = []
    for r in stats:
        if (r["by"]=="symbol" and r["cohort"]=="passed" and r["execution"]=="adverse"
                and r["n"]>=30 and r["target_hits"]>=5 and r["daily_score"] is not None
                and r["daily_score"]>0 and r["expectancy"]>0 and not r["unresolved"]
                and any(x["eligible"] and x["rule"]==r["rule"] for x in ranking)):
            watch.append(r)
    if final.exists():
        reviewed = read(final)["paper"]
        if reviewed["risks"] and len(reviewed["risks"]) == len(paper["risks"]):
            paper["risks"] = reviewed["risks"]
    write_report(HOME / "latest.json", dict(status="SHADOW_ONLY", market="IN", external_ai_permitted=False,
                 version=frozen["version"], updated_at=now.isoformat(), forward_dates=dates, tables=stats,
                 ranking=ranking, watch=sorted(watch,key=lambda x:x["daily_score"],reverse=True),
                 paper=paper,
                 close_status="complete" if final.exists() else "partial" if now.time()>=time(16) else "pending"))


if __name__ == "__main__":
    refresh(datetime.now(IST))
