"""After-close India research only. No trading API or AI clients."""
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from time import monotonic, sleep
from types import SimpleNamespace

import pandas as pd

from scripts import india_historical_learning as annual
from scripts import india_opportunity_observer as observer
from scripts.india_opportunity_learning import CAL, IST, START, grid, write_report
from scripts.upstox_historical_backfill import candle_csv
from stockmarket.core.ai.historical_learning import ROOT, annual_learning
from stockmarket.core.data.provider import DataProviderError
from stockmarket.core.paper_worker import PaperWorkerLease
from stockmarket.core.persistence.repositories import Store
from scripts.actual_market_paper_close import india_watch_close

BASE = ROOT / "IN" / "daily-learning"
CONFIG = Path("config/india-daily-learning.json")
STATE = BASE / "status.json"
LEDGER = annual.LEDGER


def settings():
    config = observer.read(CONFIG)
    for key, maximum in (("close_query_timeout_seconds", 120), ("attempts_per_run", 4),
                         ("retry_delay_seconds", 30)):
        if type(config[key]) is not int or not 1 <= config[key] <= maximum:
            raise ValueError(f"Invalid daily learning setting {key}")
    return config


def stamp():
    return datetime.now(IST).isoformat()


def validated(frame, day):
    if frame.empty or frame.index.tz is None:
        raise ValueError("Missing timestamped candles")
    frame = frame.tz_convert(IST).sort_index()
    rows = frame.loc[frame.index.date == day, list(annual.OHLCV)]
    rows = rows.loc[(rows.index.time >= START) & (rows.index.time < CAL.close_time_on(day))]
    if rows.index.has_duplicates:
        repeats = rows.loc[rows.index.duplicated(keep=False)]
        if (repeats.groupby(level=0).nunique(dropna=False)>1).any().any():
            raise ValueError("Conflicting duplicate candles")
        rows = rows.loc[~rows.index.duplicated()]
    good = annual.complete_days(rows, [day], CAL)
    if day not in good:
        raise ValueError(f"Incomplete or invalid candles for {day}")
    return good[day]


def sessions(first, now):
    for instant in pd.date_range(first, now.date()):
        day = instant.date()
        if CAL.is_covered(day):
            if not CAL.is_trading_day(day) or day in CAL.special_sessions:
                continue
        elif day.weekday() >= 5:
            continue
        if now >= datetime.combine(day, CAL.close_time_on(day), IST) + timedelta(minutes=5):
            yield day


def save_frame(path, bars):
    tmp = path.with_suffix(".tmp")
    bars.to_csv(tmp, index_label="timestamp")
    tmp.replace(path)


def load_new(days, instruments, provider, state):
    """Checkpoint each symbol. Never request a previously committed session."""
    feeds = {"NIFTY50": SimpleNamespace(symbol="NIFTY50", provider_symbol="NSE_INDEX|Nifty 50")}
    feeds.update(instruments)
    feeds.update({s: SimpleNamespace(symbol=s, provider_symbol="NSE_INDEX|"+name)
                  for s, name in annual.BENCHMARKS.items() if s not in feeds})
    for day in days:
        (BASE / str(day)).mkdir(parents=True, exist_ok=True)
    for symbol, inst in feeds.items():
        missing = []
        for day in days:
            path = BASE / str(day) / (symbol+".csv")
            if path.exists():
                try:
                    validated(candle_csv(path), day)
                    continue
                except (ValueError, KeyError):
                    pass
            missing.append(day)
        for day in missing:
            if symbol != "NIFTY50" and (BASE / str(day) / "absent.json").exists():
                continue
            try:
                bars = provider.get_ohlcv(inst, "5m", datetime.combine(day, START, IST),
                                          datetime.combine(day, CAL.close_time_on(day), IST))
            except DataProviderError as exc:
                if symbol == "NIFTY50" and not CAL.is_covered(day) and "no candles" in str(exc):
                    write_report(BASE / str(day) / "absent.json", {"observed":stamp(),"status":"NO_INDEX_DATA"})
                    continue
                raise
            finally:
                sleep(.4)
            save_frame(BASE / str(day) / (symbol+".csv"), validated(bars, day))
            if symbol == "NIFTY50":
                (BASE / str(day) / "absent.json").unlink(missing_ok=True)
    for day in days:
        folder = BASE / str(day)
        if (folder / "absent.json").exists():
            continue
        if not (folder / "data.json").exists():
            write_report(folder / "data.json", dict(session=str(day), updated=stamp(), symbols=sorted(feeds),
                                                     calendar_verified=CAL.is_covered(day)))
        state.update(coverage=str(day), data_updated=observer.read(folder/"data.json")["updated"])
        write_report(STATE, state)


def daily_replay(day, previous, instruments, frozen_at):
    """Reuse annual strategy replay only for the new date and its 21-bar context."""
    folder = BASE / str(day)
    receipt = folder / "learning.json"
    if receipt.exists():
        return observer.read(receipt)
    if not (folder / "data.json").exists():
        raise ValueError("Candle coverage not committed")
    checkpoint = folder / "replay"
    checkpoint.mkdir(exist_ok=True)
    rows = []
    for symbol, instrument in instruments.items():
        cached = checkpoint / (symbol+".json")
        if not cached.exists():
            prior = BASE / str(previous) / (symbol+".csv")
            if not prior.exists():
                prior = annual.CACHE / f"{symbol}-{previous:%Y-%m}.csv"
            context = validated(candle_csv(prior), previous).tail(21)
            current = validated(candle_csv(folder/(symbol+".csv")), day)
            replay = annual.replay_session(instrument, pd.concat([context, current]), day, all_slots=True)
            write_report(cached, replay)
        rows.extend(observer.read(cached))
    start = datetime.combine(day, START, IST).astimezone(annual.timezone.utc)
    rankings = annual.saved_rankings(LEDGER, start, start+timedelta(days=1))
    result = dict(session=str(day), previous=str(previous), updated=stamp(), status="SHADOW_ONLY",
                  fold="forward" if day > frozen_at.date() else "retrospective",
                  external_ai_permitted=False, signals=len(rows), metrics=annual.summarize(rows),
                  selectors=annual.compare_selectors(rows, rankings))
    write_report(receipt, result)
    return result


class CloseReader:
    """Independent read-only WAL connection with its own deadline per snapshot."""
    def __init__(self, path, timeout):
        if not 1 <= timeout <= 120:
            raise ValueError("Invalid close timeout")
        self.conn = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.5, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.timeout = timeout

    def close(self):
        self.conn.close()

    @contextmanager
    def read_snapshot(self):
        deadline = monotonic() + self.timeout
        self.conn.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        try:
            self.conn.execute("BEGIN")
            yield
        finally:
            self.conn.set_progress_handler(None, 0)
            self.conn.rollback()

    def query(self, sql, params=()):
        if not self.conn.in_transaction:
            with self.read_snapshot():
                return self.query(sql, params)
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]


class SavedCandles:
    def get_ohlcv(self, instrument, interval, start, end):
        day = start.date()
        bars = validated(candle_csv(BASE / str(day) / (instrument.symbol+".csv")), day)
        return bars.loc[start:end]


def close_record(day):
    for file in sorted((LEDGER.parent/"closing-evidence").glob(f"{day}-actual-close-v1-*.json")):
        item = observer.read(file)
        if item.get("scope")==annual.SCOPE and item.get("session")==str(day) and item.get("local_learning"):
            return item
    return None


def recover(day, instruments, timeout):
    if existing := close_record(day):
        return existing
    request = LEDGER.parent / "close-requests" / f"{day}.json"
    if not request.exists():
        return None
    job = observer.read(request)
    end = datetime.fromisoformat(job["close_at"]).astimezone(IST)
    if end.date()!=day or end > datetime.now(IST):
        raise ValueError("Invalid closing request")
    session = replace(annual.SESSION, entry_cutoff=time.fromisoformat(job["entry_cutoff"]))
    with closing(CloseReader(LEDGER, timeout)) as reader:
        return india_watch_close(Store(reader), LEDGER, SavedCandles(),
                                 {"XNSE:"+s:i for s,i in instruments.items()}, session, end,
                                 query_timeout=timeout, **job["options"])


def publish_observations(day, frozen, inst):
    """Feed the existing observer from the validated cache without repeating provider calls."""
    final = observer.HOME / f"{day}.json"
    if final.exists() or day <= datetime.fromisoformat(frozen["frozen_at"]).date():
        return
    frames = {symbol: grid(candle_csv(BASE/str(day)/(symbol+".csv")), day)
              for symbol in ["NIFTY50", *frozen["symbols"]]}
    paper = observer.snapshot(day)
    observer.validate_risks(paper, frames)
    rows = [row for symbol in frozen["symbols"] for row in observer.episodes(
        symbol, inst[symbol], day, frames[symbol], frames["NIFTY50"], "forward")]
    write_report(final, dict(version=frozen["version"], session=str(day), fold="forward", paper=paper,
                             complete=True, calendar_verified=CAL.is_covered(day), missing=[], observed=len(frames),
                             rows=rows, collected_at=stamp()))


def update(now, state, cfg):
    frozen, _ = observer.protocol(now)
    instruments = {k:v for k,v in annual._instruments().items() if k in frozen["symbols"]}
    if len(instruments) != 50:
        raise ValueError("Frozen India universe mismatch")
    last = date.fromisoformat(state["coverage"])
    pending = list(sessions(last+timedelta(days=1), now))[:5]
    if pending:
        state["stage"] = "candles"
        token = Path("secrets/upstockssecret.txt").read_text(encoding="utf-8-sig").strip()
        with closing(annual.UpstoxProvider(instruments, token, markets=None)) as provider:
            load_new(pending, instruments, provider, state)
    state["stage"] = "close"
    through = date.fromisoformat(state["coverage"])
    requests = LEDGER.parent/"close-requests"
    for job in sorted(requests.glob("????-??-??.json")):
        day = date.fromisoformat(job.stem)
        if day <= through and not close_record(day):
            state.update(close_session=str(day), close_status="RUNNING", close_version=None)
            write_report(STATE, state)
            recover(day, instruments, cfg["close_query_timeout_seconds"])
    report = close_record(through)
    state.update(close_session=str(through), close_status=report["status"] if report else "NO_REQUEST",
                 close_version=report["version"] if report else None)
    write_report(STATE, state)
    state["stage"] = "replay"
    previous = date.fromisoformat(state["learned_through"])
    while previous < through:
        day = next((d for d in sessions(previous+timedelta(days=1), now)
                    if d <= through and not (BASE/str(d)/"absent.json").exists()), None)
        if not day:
            raise ValueError("No validated successor for the learning checkpoint")
        publish_observations(day, frozen, instruments)
        learned = daily_replay(day, previous, instruments, datetime.fromisoformat(state["started"]))
        state.update(learned_through=str(day), learning_updated=learned["updated"], latest_fold=learned["fold"])
        write_report(STATE, state)
        previous = day
    state["stage"] = "observer"
    if through==now.date() and (observer.HOME/f"{through}.json").exists():
        observer.refresh(now)


def retry(state, cfg, action):
    maximum = cfg["attempts_per_run"]
    for attempt in range(1, maximum+1):
        state.update(status="RUNNING", attempt=attempt, maximum=maximum, last_attempt=stamp())
        write_report(STATE, state)
        try:
            action()
        except Exception as exc:
            # Do not persist credentials, URLs or provider response bodies.
            detail = type(exc).__name__
            if isinstance(exc, (sqlite3.Error, ValueError, DataProviderError)) and str(exc):
                detail += " " + str(exc).splitlines()[0][:120]
            state.update(status="RETRY_PENDING" if attempt<maximum else "FAILED",
                         failure=f"{state.get('stage','setup')} · {detail}", failure_at=stamp())
            if state.get("stage")=="close":
                state["close_status"] = "FAILED"
            write_report(STATE, state)
            if attempt == maximum:
                raise
            sleep(cfg["retry_delay_seconds"]*attempt)
        else:
            state.update(status="COMPLETE", stage="idle", last_success=stamp())
            write_report(STATE, state)
            return


def main():
    now = datetime.now(IST)
    if now.time() < time(15,35):
        observer.refresh(now)
        return
    BASE.mkdir(parents=True, exist_ok=True)
    with closing(PaperWorkerLease(str(BASE/"collector"), machine_wide=True)):
        _, history = annual_learning()
        if history.get("market")!="IN" or history.get("status")!="SHADOW_ONLY":
            raise ValueError("Missing frozen India study")
        state = observer.read(STATE) if STATE.exists() else {}
        state.setdefault("started", stamp())
        state.setdefault("coverage", history["through"])
        state.setdefault("learned_through", history["through"])
        state.setdefault("data_updated", history["available_at"])
        state.setdefault("learning_updated", history["available_at"])
        cfg = settings()
        retry(state, cfg, lambda: update(now, state, cfg))


if __name__ == "__main__":
    main()
