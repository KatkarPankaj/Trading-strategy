"""Persistent, manually admitted India candidate watches driven by cached Kite quotes."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from .india_live_execution import IndiaLiveExecutionBlocked

_log = logging.getLogger(__name__)


class IndiaCandidateWatch:
    def __init__(self, executor, research, signals, proposals):
        self.executor = executor
        self.research = research
        self.signals = signals
        self.proposals = proposals
        self.db = executor.ledger.db
        self._stop = threading.Event()
        self._thread = None
        self.db.execute("""CREATE TABLE IF NOT EXISTS india_candidate_watch (
            run_id TEXT NOT NULL, instrument_id TEXT NOT NULL, session TEXT NOT NULL,
            trigger_price DOUBLE PRECISION NOT NULL, expires_at TEXT NOT NULL,
            status TEXT NOT NULL, evaluation_at TEXT, detail TEXT,
            PRIMARY KEY (run_id, instrument_id), UNIQUE (session, instrument_id))""")

    def register(self, run_id: str, instrument_id: str, trigger_price: float) -> dict:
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
                    current = self.db.query("""SELECT status, evaluation_at FROM india_candidate_watch
                        WHERE run_id = ? AND instrument_id = ?""", (run_id, instrument))[0]
                    if current["status"] not in {"WATCHING", "EVALUATING"}:
                        continue
                    evaluation_at = (current["evaluation_at"] or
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

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                _log.error("India candidate watch cycle failed")
            self._stop.wait(5)

    def stop(self) -> bool:
        self._stop.set()
        if self._thread is None:
            return True
        self._thread.join(30)
        return not self._thread.is_alive()
