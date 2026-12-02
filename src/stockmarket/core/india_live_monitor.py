"""Single-owner, independent India position/protective-order monitor."""

from __future__ import annotations

import json
import math
import threading
from sqlite3 import OperationalError
from datetime import datetime, timezone
from typing import Any, Callable

from .india_live_execution import IndiaLiveExecutionService
from .paper_worker import PaperWorkerLease
from .persistence.database import DatabaseError


class IndiaLiveMonitor:
    """Polls the injected execution service independently from research scheduling.

    A cycle makes one bounded pass; retries are interval-based with capped backoff.
    Kite's own request budget gate remains authoritative for every provider call.
    """

    def __init__(self, executor: IndiaLiveExecutionService, *, interval_seconds: float = 5,
                 entry_interval_seconds: float = 10,
                 reconciliation_interval_seconds: float = 60,
                 active_position_retry_seconds: float = 5,
                 max_backoff_seconds: float = 900,
                 machine_wide_lease: bool = False,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        for name, value, maximum in (("interval_seconds", interval_seconds, 60),
                                     ("entry_interval_seconds", entry_interval_seconds, 3600),
                                     ("reconciliation_interval_seconds",
                                      reconciliation_interval_seconds, 3600),
                                     ("active_position_retry_seconds",
                                      active_position_retry_seconds, 10),
                                     ("max_backoff_seconds", max_backoff_seconds, 86400)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value) or not 5 <= value <= maximum:
                raise ValueError(f"{name} must be finite and in [5, {maximum}]")
        self.executor = executor
        self.interval_seconds = float(interval_seconds)
        self.entry_interval_seconds = float(entry_interval_seconds)
        self.reconciliation_interval_seconds = float(reconciliation_interval_seconds)
        self.active_position_retry_seconds = float(active_position_retry_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self.clock = clock
        self.machine_wide_lease = machine_wide_lease
        self._stop = threading.Event()
        self._flight = threading.Lock()
        self._thread: threading.Thread | None = None
        self._lease: PaperWorkerLease | None = None
        self._failures = 0
        self._last_result: dict[str, Any] | None = None
        self._last_entry_run: datetime | None = None
        self._last_reconciliation: datetime | None = None
        self._last_stream_state: tuple[bool, int] | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        path = getattr(self.executor.ledger.db, "path", None)
        if not isinstance(path, str) or path == ":memory:":
            raise RuntimeError("INDIA_MONITOR_REQUIRES_DEDICATED_FILE_DATABASE")
        self._lease = PaperWorkerLease(path, machine_wide=self.machine_wide_lease)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="india-live-position-monitor",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 30.0) -> bool:
        self._stop.set()
        if updates := getattr(self.executor.broker, "order_updates", None):
            updates.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.1, min(float(timeout), 30.0)))
            if thread.is_alive():
                return False
        self._thread = None
        if self._lease is not None:
            self._lease.close()
            self._lease = None
        try:
            self.executor.ledger.record_monitor_health(
                status="STOPPED", detail="monitor stopped by application shutdown",
                consecutive_failures=self._failures)
        except Exception:
            pass
        return True

    def run_once(self) -> dict[str, Any]:
        if not self._flight.acquire(blocking=False):
            return {"status": "BUSY"}
        io_unavailable = getattr(self.executor, "_monitor_io_unavailable", None)
        try:
            if io_unavailable is not None and io_unavailable.is_set():
                self.executor.ledger.pause_entries(actor="india-protective-monitor",
                    note="entries paused after an interrupted storage write; reconciliation required")
                self._last_reconciliation = None
            exposed = False
            budget_reader = None
            try:
                now = self._now()
                entries_due = self._due(now, self._last_entry_run,
                                        self.entry_interval_seconds)
                updates = getattr(self.executor.broker, "order_updates", None)
                if updates is not None and updates.is_set():
                    updates.clear()
                    entries_due = True
                reconciliation_due = self._due(now, self._last_reconciliation,
                                               self.reconciliation_interval_seconds)
                stream_reader = getattr(self.executor.broker, "stream_health", None)
                if callable(stream_reader):
                    stream_state = stream_reader()
                    if stream_state.get("required"):
                        observed = (bool(stream_state.get("healthy")),
                                    int(stream_state.get("reconnect_count", 0)))
                        if self._last_stream_state is not None and observed != self._last_stream_state:
                            reconciliation_due = True
                        self._last_stream_state = observed
                if reconciliation_due:
                    # Record the attempt before I/O so a persistent outage cannot turn
                    # a failed reconciliation into an unbounded REST retry loop.
                    self._last_reconciliation = now
                deferred: list[str] = []
                full_reconciliation = reconciliation_due
                refresh_entries = entries_due
                protection_only = False
                remaining = None
                budget_reader = getattr(self.executor.broker, "request_budget_status", None)
                if callable(budget_reader):
                    budget = budget_reader()
                    remaining = budget.get("remaining_nonessential_budget")
                    active_exits = [row for row in self.executor.ledger.exit_orders()
                                    if row["status"] not in {"CLOSED", "CANCELLED", "REJECTED", "FAILED"}]
                    managed_entries = [row for row in self.executor.ledger.orders(limit=1000)
                                       if row["status"] in {"ACCEPTED", "PARTIALLY_FILLED",
                                                            "CANCEL_PENDING", "SUBMITTING", "OUTCOME_UNKNOWN"}]
                    exposed = bool(active_exits or managed_entries
                                   or self.executor.ledger.episodes(status="OPEN"))
                    if exposed and budget.get("remaining_application_budget") == 0:
                        raise RuntimeError("KITE_PROTECTION_TOTAL_CAPACITY_EXHAUSTED")
                    if full_reconciliation and isinstance(remaining, int) and remaining < 6:
                        full_reconciliation = False
                        deferred.append("full_account_reconciliation")
                        protection_only = exposed
                    if remaining == 0:
                        controls = self.executor.ledger.control()
                        if not controls["entries_paused"]:
                            self.executor.ledger.pause_entries(actor="india-protective-monitor",
                                note="KITE_NONESSENTIAL_ENTRY_BUDGET_EXHAUSTED")
                        protection_only = exposed
                options = {"refresh_entries": refresh_entries, "full_reconciliation": full_reconciliation}
                if protection_only:
                    options.update(protection_only=True, protection_rest=reconciliation_due)
                result = self.executor.monitor_once(**options)
                if remaining == 0:
                    raise RuntimeError("KITE_NONESSENTIAL_ENTRY_BUDGET_EXHAUSTED")
                stream_reader = getattr(self.executor.broker, "stream_health", None)
                stream = stream_reader() if callable(stream_reader) else None
                if isinstance(stream, dict) and stream.get("required") \
                        and not stream.get("healthy"):
                    # The execution service has already attempted the REST fallback and
                    # checked broker protection. Keep monitoring on REST, but fail health
                    # so entry approval/submission remains blocked until streaming returns.
                    raise RuntimeError("KITE_STREAM_UNHEALTHY_AFTER_REST_FALLBACK")
                if refresh_entries:
                    self._last_entry_run = now
                result = {**result, "cadence": self.cadence_status(),
                          "budget_deferred": deferred}
            except Exception as exc:
                self._failures += 1
                detail = f"{type(exc).__name__}: {str(exc)[:300]}"
                controls = self.executor.ledger.control()
                if str(exc) == "EXIT_COORDINATION_ESCALATED" and any(
                    row["state"] == "ESCALATED"
                    and row["detail"].endswith("; EOD_PRE_SUBMISSION_REVALIDATION_ALLOWED")
                    and not self.executor.ledger.has_monitor_event(action="EOD_REVALIDATION_ATTEMPTED",
                                                                      episode_id=row["episode_id"])
                    for row in self.executor.ledger.exit_coordinations(limit=1000)
                ):
                    self._last_reconciliation = None
                if not controls["entries_paused"]:
                    self.executor.ledger.pause_entries(actor="india-protective-monitor",
                        note=f"entries paused after monitor failure: {detail[:400]}")
                if exposed and callable(budget_reader):
                    try:
                        exhausted = budget_reader().get("remaining_application_budget") == 0
                    except Exception:
                        exhausted = False
                    if exhausted and "KITE_PROTECTION_TOTAL_CAPACITY_EXHAUSTED" not in detail:
                        detail = f"KITE_PROTECTION_TOTAL_CAPACITY_EXHAUSTED: {detail}"
                action = ("PROTECTION_CAPACITY_EMERGENCY" if
                          "KITE_PROTECTION_TOTAL_CAPACITY_EXHAUSTED" in detail else "PROTECTION_MONITOR_FAILED")
                for episode in self.executor.ledger.episodes(status="OPEN"):
                    if not self.executor.ledger.has_monitor_event(
                            action=action,
                            episode_id=episode["episode_id"]):
                        self.executor.ledger.record_monitor_event(
                            action=action,
                            episode_id=episode["episode_id"],
                            details={"detail": detail, "broker_protection_left_unchanged": True})
                health = self.executor.ledger.record_monitor_health(
                    status="FAILED", detail=detail,
                    consecutive_failures=self._failures)
                return {"status": "FAILED", "health": health, "error": detail}
            self._failures = 0
            self._last_result = result
            health = self.executor.ledger.record_monitor_health(
                status="HEALTHY", detail=json.dumps(result, sort_keys=True),
                consecutive_failures=0)
            if io_unavailable is not None:
                io_unavailable.clear()
            return {"status": "HEALTHY", "health": health, "result": result}
        except (DatabaseError, OperationalError) as exc:
            if io_unavailable is not None:
                io_unavailable.set()
            self._last_reconciliation = None
            return {"status": "FAILED", "error": f"MONITOR_STORAGE_UNAVAILABLE: {type(exc).__name__}: {exc}"}
        finally:
            self._flight.release()

    def status(self) -> dict[str, Any]:
        health = self.executor.ledger.monitor_health()
        return {"enabled": self._thread is not None and self._thread.is_alive(),
                **self.cadence_status(),
                "active_position_retry_seconds": self.active_position_retry_seconds,
                "max_backoff_seconds": self.max_backoff_seconds,
                "consecutive_failures": self._failures,
                "last_result": self._last_result, "persisted_health": health}

    def cadence_status(self) -> dict[str, float]:
        return {"protective_order_interval_seconds": self.interval_seconds,
                "open_position_interval_seconds": self.interval_seconds,
                "entry_monitor_interval_seconds": self.entry_interval_seconds,
                "full_reconciliation_interval_seconds": self.reconciliation_interval_seconds}

    @staticmethod
    def _due(now: datetime, previous: datetime | None, interval: float) -> bool:
        if previous is None:
            return True
        return (now - previous).total_seconds() >= interval

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("India monitor clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _run(self) -> None:
        while not self._stop.is_set():
            outcome = self.run_once()
            if outcome.get("status") == "FAILED":
                try:
                    has_open_positions = bool(self.executor.ledger.episodes(status="OPEN"))
                except (DatabaseError, OperationalError):
                    has_open_positions = True
                if has_open_positions:
                    # Keep checking for a permitted recovery opportunity; never wait for
                    # a long backoff while managed exposure is open. Budget checks are local.
                    delay = self.active_position_retry_seconds
                else:
                    multiplier = 2 ** min(max(0, self._failures - 1), 8)
                    delay = min(self.interval_seconds * multiplier, self.max_backoff_seconds)
            else:
                delay = self.interval_seconds
            updates = getattr(self.executor.broker, "order_updates", None)
            (updates if updates is not None else self._stop).wait(delay)

