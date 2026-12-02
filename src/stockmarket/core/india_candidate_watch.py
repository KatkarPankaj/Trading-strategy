"""Persistent, strategy-derived India watches driven by cached Kite quotes."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from .india_live_execution import IndiaLiveExecutionBlocked

_log = logging.getLogger(__name__)


class IndiaCandidateWatch:
    def __init__(self, executor, research, signals, proposals, *, research_interval_seconds: int = 0,
                 scheduled_instruments: tuple[str, ...] = ()):
        self.executor = executor
        self.research = research
        self.signals = signals
        self.proposals = proposals
        self.db = executor.ledger.db
        self._stop = threading.Event()
        self._thread = None
        self._research_thread = None
        self._research_lock = threading.Lock()
        self._research_interval = research_interval_seconds
        self._scheduled_instruments = scheduled_instruments
        self.db.execute("""CREATE TABLE IF NOT EXISTS india_candidate_watch (
            run_id TEXT NOT NULL, instrument_id TEXT NOT NULL, session TEXT NOT NULL,
            trigger_price DOUBLE PRECISION NOT NULL, expires_at TEXT NOT NULL,
            status TEXT NOT NULL, evaluation_at TEXT, detail TEXT,
            PRIMARY KEY (run_id, instrument_id), UNIQUE (session, instrument_id))""")

    def refresh_shortlist(self) -> dict:
        """Research independently of trading and derive watch triggers from strategy previews."""
        if not self.executor.settings.data_retention_permission_confirmed:
            raise ValueError("candidate watch persistence requires confirmed data retention permission")
        if not self.executor.settings.external_ai_data_permission_confirmed:
            raise ValueError("India shortlist requires confirmed external AI data permission")
        with self._research_lock:
            now = self.executor.clock().astimezone(timezone.utc)
            if self._research_interval:
                bucket = int(now.timestamp()) // self._research_interval * self._research_interval
                previous = self.research.get_run_by_idempotency_key(f"india-watch-{bucket}")
                run = previous or self.research.run(
                    "IN_NIFTY50", idempotency_key=f"india-watch-{bucket}",
                    session_shortlist=True, validated_selection=False, as_of=now)
            else:
                run = self.research.session_run("IN_NIFTY50", "IN", validated_selection=False)
            shortlist = run["payload"].get("shortlist") or {}
            if shortlist.get("status") != "RESEARCH_COMPLETE":
                return {**run, "watch_results": []}
            selected = {row["instrument_id"] for row in run.get("candidates", ())
                        if row.get("stage") == "STRATEGY_SELECTED"}
            outcomes = []
            for candidate in shortlist.get("candidates", ()):
                instrument = candidate["instrument_id"]
                if instrument not in selected:
                    outcomes.append({"instrument_id": instrument, "status": "NO_TRADE",
                                     "reason": "NO_DETERMINISTIC_STRATEGY_SELECTED"})
                    continue
                try:
                    row = self.register_strategy_watch(run["run_id"], instrument)
                    outcomes.append({"instrument_id": instrument, "status": row["status"],
                                     "trigger_price": row["trigger_price"]})
                except (ValueError, IndiaLiveExecutionBlocked) as exc:
                    outcomes.append({"instrument_id": instrument, "status": "NO_TRADE",
                                     "reason": str(exc)})
            selected_for_watch = {item["instrument_id"] for item in outcomes if item["status"] == "WATCHING"}
            for row in self.rows():
                if row["session"] == shortlist.get("session") and row["status"] == "WATCHING" \
                        and row["run_id"] != run["run_id"] and row["instrument_id"] not in selected_for_watch:
                    self._reject_waiting(row, "SUPERSEDED_BY_SHORTLIST")
            return {**run, "watch_results": outcomes}

    def register_strategy_watch(self, run_id: str, instrument_id: str,
                                *, expected_trigger: float | None = None) -> dict:
        if not self.executor.settings.data_retention_permission_confirmed:
            raise ValueError("candidate watch persistence requires confirmed data retention permission")
        now = self.executor.clock().astimezone(timezone.utc)
        day = now.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
        rows = self.db.query("""SELECT * FROM india_candidate_watch
            WHERE session = ? AND instrument_id = ?""", (day, instrument_id))
        if rows and rows[0]["run_id"] == run_id:
            if expected_trigger is not None and expected_trigger != rows[0]["trigger_price"]:
                raise ValueError("operator trigger does not match deterministic strategy")
            return rows[0]
        if rows and rows[0]["status"] != "WATCHING":
            return rows[0]
        preview = self.signals.generate(run_id, instrument_id, evaluation_as_of=now, research_only=True)
        if preview.get("status") != "SIGNAL_GENERATED" or preview.get("signal_type") != "BUY":
            if rows:
                self._reject_waiting(rows[0], "STRATEGY_PREVIEW_NO_LONGER_ELIGIBLE")
            raise ValueError(str(preview.get("reason") or "STRATEGY_PREVIEW_NO_TRADE")[:200])
        inputs = preview.get("provenance", {}).get("strategy_inputs", {})
        trigger = inputs.get("entry_price")
        if not isinstance(trigger, (int, float)) or isinstance(trigger, bool) or not isfinite(trigger) or trigger <= 0:
            raise ValueError("deterministic strategy did not supply a valid buy trigger")
        if expected_trigger is not None and expected_trigger != trigger:
            raise ValueError("operator trigger does not match deterministic strategy")
        return self.register(run_id, instrument_id, float(trigger), replace_waiting=True)

    def register(self, run_id: str, instrument_id: str, trigger_price: float,
                 *, replace_waiting: bool = False) -> dict:
        if not self.executor.settings.data_retention_permission_confirmed:
            raise ValueError("candidate watch persistence requires confirmed data retention permission")
        if not isfinite(trigger_price) or trigger_price <= 0:
            raise ValueError("candidate trigger must be positive and finite")
        run = self.research.get_run(run_id)
        if not run:
            raise KeyError(run_id)
        now = self.executor.clock().astimezone(timezone.utc)
        day = now.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
        payload = run["payload"]
        shortlist = payload.get("shortlist") or {}
        ranked = shortlist.get("candidates") or ()
        candidates = run.get("candidates") or ()
        if (payload.get("request", {}).get("universe_id") != "IN_NIFTY50"
                or shortlist.get("status") != "RESEARCH_COMPLETE"
                or shortlist.get("market") != "IN" or shortlist.get("session") != day
                or not 1 <= len(ranked) <= 25 or not instrument_id.startswith("XNSE:")
                or not any(item["instrument_id"] == instrument_id for item in ranked)
                or not any(item["instrument_id"] == instrument_id
                           and item.get("stage") == "STRATEGY_SELECTED" for item in candidates)):
            raise ValueError("candidate needs a current ranked Nifty 50 strategy shortlist")
        broker = self.executor.broker
        close = broker.continuous_close_at(instrument_id, now)
        if close is None or self.executor.settings.eod_exit_minutes <= 0:
            raise ValueError("reviewed candidate cutoff and flattening policy are required")
        expiry = close.astimezone(timezone.utc) - timedelta(
            minutes=self.executor.settings.eod_exit_minutes + 5)
        if now >= expiry:
            raise ValueError("candidate entry window has expired")
        with self.executor.ledger.entry_admission():
            self.db.execute("""INSERT INTO india_candidate_watch
                VALUES (?, ?, ?, ?, ?, 'WATCHING', NULL, NULL)
                ON CONFLICT(session, instrument_id) DO NOTHING""",
                (run_id, instrument_id, day, trigger_price, expiry.isoformat()))
            row = self.db.query(
                "SELECT * FROM india_candidate_watch WHERE session = ? AND instrument_id = ?",
                (day, instrument_id))[0]
            if replace_waiting and row["status"] == "WATCHING" and row["run_id"] != run_id:
                self.db.execute("""UPDATE india_candidate_watch
                    SET run_id = ?, trigger_price = ?, expires_at = ?, evaluation_at = NULL, detail = NULL
                    WHERE session = ? AND instrument_id = ? AND status = 'WATCHING'""",
                    (run_id, trigger_price, expiry.isoformat(), day, instrument_id))
                return self.db.query(
                    "SELECT * FROM india_candidate_watch WHERE session = ? AND instrument_id = ?",
                    (day, instrument_id))[0]
            if row["run_id"] != run_id or float(row["trigger_price"]) != trigger_price:
                raise ValueError("a different watch already exists for this instrument and session")
            return row

    def rows(self) -> list[dict]:
        return self.db.query("SELECT * FROM india_candidate_watch ORDER BY session DESC, instrument_id LIMIT 250")

    def reject(self, run_id: str, instrument_id: str, actor: str, note: str) -> dict:
        with self.executor.ledger.entry_admission():
            rows = self.db.query("""SELECT * FROM india_candidate_watch
                WHERE run_id = ? AND instrument_id = ?""", (run_id, instrument_id))
            if not rows:
                raise KeyError(instrument_id)
            if rows[0]["status"] != "WATCHING":
                raise ValueError("only a watch awaiting its trigger can be rejected")
            self._finish(rows[0], "REJECTED", f"{actor}: {note}"[:200])
            return self.db.query("""SELECT * FROM india_candidate_watch
                WHERE run_id = ? AND instrument_id = ?""", (run_id, instrument_id))[0]

    def _reject_waiting(self, row, reason):
        self.db.execute("""UPDATE india_candidate_watch SET status = 'REJECTED', detail = ?
            WHERE run_id = ? AND instrument_id = ? AND status = 'WATCHING'""",
            (reason, row["run_id"], row["instrument_id"]))

    def _finish(self, row, status, detail):
        self.db.execute("""UPDATE india_candidate_watch SET status = ?, detail = ?
            WHERE run_id = ? AND instrument_id = ? AND status IN ('WATCHING','EVALUATING')""",
            (status, detail, row["run_id"], row["instrument_id"]))

    def run_once(self) -> None:
        now = self.executor.clock().astimezone(timezone.utc)
        eligible = (self.executor.settings.live_trading_enabled
                    and not self.executor.settings.live_auto_enabled
                    and not self.executor.ledger.control()["entries_paused"]
                    and self.executor.check_monitor_readiness() is None
                    and self.executor.check_reconciliation_readiness() is None)
        rows = self.db.query("""SELECT * FROM india_candidate_watch
            WHERE status IN ('WATCHING','EVALUATING') ORDER BY expires_at, instrument_id LIMIT 50""")
        for row in rows:
            if now >= datetime.fromisoformat(row["expires_at"]):
                self._finish(row, "EXPIRED", "ENTRY_WINDOW_EXPIRED")
                continue
            if not eligible:
                continue
            instrument = row["instrument_id"]
            quote = self.executor.broker.stream_quote(instrument)
            if quote is None or quote.last_price < row["trigger_price"]:
                continue
            run_id = row["run_id"]
            try:
                self.executor._require_entry_capacity()
                candidate_key = f"{run_id}:{instrument}"
                existing = next((item for item in self.executor.ledger.approvals(limit=500)
                                 if item["candidate_id"] == candidate_key), None)
                if existing is not None:
                    self._finish(row, "APPROVAL_CREATED", existing["approval_id"])
                    continue
                with self.executor.ledger.entry_admission():
                    current_rows = self.db.query("""SELECT status, evaluation_at FROM india_candidate_watch
                        WHERE run_id = ? AND instrument_id = ?""", (run_id, instrument))
                    if not current_rows or current_rows[0]["status"] not in {"WATCHING", "EVALUATING"}:
                        continue
                    evaluation_at = (current_rows[0]["evaluation_at"] or
                                     min(quote.timestamp.astimezone(timezone.utc), now).isoformat())
                    self.db.execute("""UPDATE india_candidate_watch SET status = 'EVALUATING', evaluation_at = ?
                        WHERE run_id = ? AND instrument_id = ? AND status = 'WATCHING'""",
                        (evaluation_at, run_id, instrument))
                as_of = datetime.fromisoformat(evaluation_at)
                signal = self.signals.generate(run_id, instrument, evaluation_as_of=as_of)
                if signal.get("status") != "SIGNAL_GENERATED" or signal.get("signal_type") == "NO_SIGNAL":
                    self._finish(row, "NO_TRADE", str(signal.get("reason") or signal.get("status"))[:200])
                    return
                result = self.proposals.evaluate(run_id, instrument, evaluation_as_of=now)
                if result.get("status") != "RISK_APPROVED" or not result.get("trade_proposal"):
                    self._finish(row, "REJECTED", str(result.get("status"))[:200])
                    return
                approval = self.executor.queue_approved_strategy_proposal(
                    run_id=run_id, candidate_id=instrument, proposal=result["trade_proposal"])
                self._finish(row, "APPROVAL_CREATED", approval["approval_id"])
            except IndiaLiveExecutionBlocked as exc:
                # Capacity or a stale protection snapshot cannot cause an order.
                if str(exc) != "KITE_NONESSENTIAL_ENTRY_BUDGET_EXHAUSTED":
                    self._finish(row, "REJECTED", str(exc)[:200])
            except Exception as exc:
                self._finish(row, "REJECTED", type(exc).__name__)
            # Limit provider work independently of the protective worker.
            break

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="india-candidate-watch", daemon=True)
        self._thread.start()
        if self._research_interval:
            self._research_thread = threading.Thread(
                target=self._run_research, name="india-shortlist-research", daemon=True)
            self._research_thread.start()

    def _run_research(self) -> None:
        last_bucket = None
        while not self._stop.is_set():
            try:
                now = self.executor.clock()
                bucket = int(now.timestamp()) // self._research_interval
                if (bucket != last_bucket and self.executor.settings.data_retention_permission_confirmed
                        and self.executor.settings.external_ai_data_permission_confirmed
                        and self.executor.broker.market_status("IN").is_open
                        and self._scheduled_research_before_cutoff(now)):
                    last_bucket = bucket
                    self.refresh_shortlist()
            except Exception:
                _log.error("India scheduled shortlist failed")
            self._stop.wait(5)

    def _scheduled_research_before_cutoff(self, now: datetime) -> bool:
        minutes = self.executor.settings.eod_exit_minutes
        if not self._scheduled_instruments or minutes <= 0:
            return True
        lead = timedelta(minutes=minutes + 5)
        cutoff = self.executor.broker.continuous_close_at
        return all((close := cutoff(identity, now)) is not None and close - now > lead
                   for identity in self._scheduled_instruments)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                _log.error("India candidate watch cycle failed")
            self._stop.wait(5)

    def stop(self) -> bool:
        self._stop.set()
        threads = [thread for thread in (self._thread, self._research_thread) if thread is not None]
        for thread in threads:
            thread.join(30)
        return not any(thread.is_alive() for thread in threads)
