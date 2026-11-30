"""Opt-in, in-process loop that repeats bounded PAPER research-to-order cycles.

The loop only schedules existing services: every entry still passes the deterministic
strategy, RiskEngine and OrderManager boundaries inside ``AutonomousPaperTradingService``.
It never runs in LIVE mode, never trades outside the market's regular session, stops
opening positions while the trading gate is halted (exits remain possible) and flattens
open positions shortly before the regular close.
"""

from __future__ import annotations

import logging
import threading
import time
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .executors import TradingMode

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PaperLoopSettings:
    universe_id: str
    market: str
    interval_minutes: int = 15
    top_n: int | None = None
    eod_flatten_minutes: int = 10
    max_consecutive_failures: int = 3
    operator: str = "paper-loop"
    monitor_interval_seconds: int = 30

    def __post_init__(self) -> None:
        if not self.universe_id.strip() or not self.market.strip():
            raise ValueError("paper loop needs a universe_id and a market")
        for name, low, high in (("interval_minutes", 1, 240),
                                ("eod_flatten_minutes", 1, 120),
                                ("max_consecutive_failures", 1, 100),
                                ("monitor_interval_seconds", 1, 300)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{name} must be an integer between {low} and {high}")
        if self.top_n is not None and (
                isinstance(self.top_n, bool) or not isinstance(self.top_n, int)
                or self.top_n < 1):
            raise ValueError("top_n must be a positive integer or null")
        if not self.operator.strip():
            raise ValueError("operator must be non-empty")


class PaperTradingLoop:
    def __init__(
        self,
        *,
        cycles: Any,
        positions: Any,
        gate: Any,
        markets: Any,
        settings: PaperLoopSettings,
        clock: Callable[[], datetime] | None = None,
        reconcile_evidence: Callable[[], Any] | None = None,
        entries_enabled: bool = True,
        record_control: Callable[[bool, str, str], None] | None = None,
        record_failure: Callable[[dict[str, Any]], None] | None = None,
        protective_monitor: Any = None,
    ) -> None:
        if positions.trading.mode is not TradingMode.PAPER:
            raise ValueError("the paper loop requires PAPER execution")
        markets.get(settings.market)  # unknown markets fail at construction
        self.cycles = cycles
        self.positions = positions
        self.gate = gate
        self.markets = markets
        self.settings = settings
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.reconcile_evidence = reconcile_evidence
        self.record_control = record_control
        self.record_failure = record_failure
        self.protective_monitor = protective_monitor
        self.monitoring_capacity: Any = None
        self.entry_readiness_check: Callable[[], str | None] | None = None
        self._entries_enabled = entries_enabled
        self._last_scan_key: str | None = None
        self._last_scan_run: str | None = None
        self._last_research_key: str | None = None
        self._last_research: dict[str, Any] | None = None
        self._last_evidence: Any = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._failures = 0
        self._state = "IDLE"
        self._last: dict[str, Any] | None = None
        self._ticks = 0
        self._recovered: list[str] = []
        self._recovery_failures: list[dict[str, str]] = []
        self._last_failure: dict[str, Any] | None = None
        self._failure_history: list[dict[str, Any]] = []
        self.wait_poll_seconds = 30.0

    # --- deterministic scheduling primitives -------------------------------------------
    def bucket(self, at: datetime) -> datetime:
        self._aware(at)
        market = self.markets.get(self.settings.market)
        zone = ZoneInfo(market.timezone)
        local = at.astimezone(zone)
        calendar = market.calendar
        # Anchor scan slots to this exchange's local session open. UTC-aligned
        # slots shift against the session when a market's UTC offset changes
        # (US daylight saving) or its open is not on a UTC interval boundary
        # (India opens at :15). Special sessions may use a different opening.
        sessions = calendar.special_sessions.get(local.date())
        session_open = sessions[0][0] if sessions else calendar.open_time
        opened = datetime.combine(local.date(), session_open, tzinfo=zone)
        elapsed_minutes = math.floor((local - opened).total_seconds() / 60)
        floored = elapsed_minutes - elapsed_minutes % self.settings.interval_minutes
        return opened + timedelta(minutes=floored)

    def idempotency_key(self, bucket: datetime) -> str:
        utc_bucket = bucket.astimezone(timezone.utc)
        return f"loop-{self.settings.universe_id}-{utc_bucket.strftime('%Y%m%dT%H%M')}"

    def _close_at(self, now: datetime) -> datetime:
        market = self.markets.get(self.settings.market)
        zone = ZoneInfo(market.timezone)
        day = now.astimezone(zone).date()
        return datetime.combine(day, market.close_time_on(day), tzinfo=zone)

    def recover_unfinished(self) -> list[str]:
        """Resume runs interrupted by a restart; a failing recovery is reported, not hidden."""
        with self._lock:
            return self._recover_unfinished()

    def _recover_unfinished(self) -> list[str]:
        recovered: list[str] = []
        if not self._entries_enabled or self._capacity_blocker() or self._entry_readiness_blocker():
            if self.reconcile_evidence is not None:
                self._last_evidence = self.reconcile_evidence()
            return recovered
        for run in self.cycles.repository.unfinished():
            try:
                result = self.cycles.recover(run["run_id"])
                if result is not None and result.get("status") != "COMPLETE" \
                        and result.get("stage") != "RECOVERY_OBSOLETE":
                    raise RuntimeError(f"recovery ended with {result.get('status')}")
                recovered.append(run["run_id"])
            except Exception as exc:  # noqa: BLE001 - reported and counted, the loop keeps its fail-closed limits
                _log.exception("paper loop could not recover cycle %s", run["run_id"])
                self._record_failure(exc, phase="RECOVERY", at=self.clock(), run_id=run["run_id"])
                self._recovery_failures.append({
                    "run_id": run["run_id"], "error": f"{type(exc).__name__}: {exc}"})
                self._failures += 1
                if self._failures >= self.settings.max_consecutive_failures:
                    self._state = "STOPPED_AFTER_FAILURES"
                    break
        self._recovered = recovered
        if self.reconcile_evidence is not None:
            self._last_evidence = self.reconcile_evidence()
        return recovered

    def tick(self) -> dict[str, Any]:
        """Run at most one cycle or one exit pass for the current time."""
        with self._lock:
            if self._stop.is_set():
                return {"action": "STOPPED", "consecutive_failures": self._failures}
            now = self.clock()
            self._ticks += 1
            market = self.settings.market
            try:
                self._aware(now)
                if not self.markets.is_regular_session(market, now):
                    result = {"action": "MARKET_CLOSED"}
                elif getattr(self.cycles, "session_shortlists", False) is True:
                    result = self._session_tick(now)
                elif self.protective_monitor is not None and self.protective_monitor.enabled:
                    monitor = self.protective_monitor
                    key = self.idempotency_key(self.bucket(now))
                    if now >= self._close_at(now) - timedelta(minutes=self.settings.eod_flatten_minutes):
                        result = {"action": "END_OF_DAY_FLATTEN", "supervisor": monitor.status()}
                    elif monitor.entry_blocker() or self._capacity_blocker() \
                            or self._entry_readiness_blocker() \
                            or self.gate.halted or not self._entries_enabled \
                            or self._state == "STOPPED_AFTER_FAILURES":
                        result = {"action": "EXITS_ONLY", "supervisor": monitor.status(),
                                  "reason": self._entry_pause_reason()}
                    elif key == self._last_scan_key:
                        result = {"action": "MONITOR", "run_id": self._last_scan_run,
                                  "supervisor": monitor.status()}
                    else:
                        if self.reconcile_evidence is not None:
                            self._last_evidence = self.reconcile_evidence()
                        if monitor.entry_blocker() or self._capacity_blocker() \
                                or self._entry_readiness_blocker():
                            raise RuntimeError(self._entry_pause_reason())
                        self._last_scan_key = key
                        run = self.cycles.run(
                            self.settings.universe_id, idempotency_key=key,
                            operator=self.settings.operator, top_n=self.settings.top_n)
                        self._last_scan_run = run.get("run_id")
                        result = {"action": "CYCLE", "run_id": run.get("run_id"),
                                  "idempotency_key": key, "status": run.get("status")}
                        if run.get("status") != "COMPLETE":
                            raise RuntimeError(f"paper cycle ended with {run.get('status')}")
                elif now >= self._close_at(now) - timedelta(minutes=self.settings.eod_flatten_minutes):
                    result = {"action": "END_OF_DAY_FLATTEN",
                              "result": self.positions.flatten(market=market)}
                    self._check_positions(result["result"])
                elif self.gate.halted or not self._entries_enabled or self._capacity_blocker() \
                        or self._entry_readiness_blocker() \
                        or self._state == "STOPPED_AFTER_FAILURES":
                    # entries are blocked; keep stop/target exits running
                    result = {"action": "EXITS_ONLY",
                              "reason": self._entry_pause_reason(),
                              "result": self.positions.manage()}
                    self._check_positions(result["result"])
                else:
                    bucket = self.bucket(now)
                    key = self.idempotency_key(bucket)
                    if key == self._last_scan_key:
                        result = {"action": "MONITOR", "run_id": self._last_scan_run,
                                  "result": self.positions.manage()}
                        self._check_positions(result["result"])
                    else:
                        self._check_positions(self.positions.manage())
                        # Collection integrity is checked before admitting another automatic scan.
                        if self.reconcile_evidence is not None:
                            self._last_evidence = self.reconcile_evidence()
                        self._last_scan_key = key
                        run = self.cycles.run(
                            self.settings.universe_id, idempotency_key=key,
                            operator=self.settings.operator,
                            top_n=self.settings.top_n)
                        self._last_scan_run = run.get("run_id")
                        result = {"action": "CYCLE", "idempotency_key": key,
                                  "run_id": run.get("run_id"), "status": run.get("status")}
                        if run.get("status") != "COMPLETE":
                            raise RuntimeError(
                                f"paper cycle {run.get('run_id')} ended with {run.get('status')}")
                # A closed-session tick is an intentional idle state. Evidence
                # reconciliation can touch provider-backed data and its failures
                # must not accumulate into a paper-loop failure halt overnight.
                if result["action"] != "MARKET_CLOSED" and self.reconcile_evidence is not None:
                    self._last_evidence = self.reconcile_evidence()
                if result["action"] == "CYCLE" and self._state != "STOPPED_AFTER_FAILURES":
                    self._failures = 0
            except Exception as exc:  # noqa: BLE001 - counted; repeated failures stop the loop
                self._failures += 1
                _log.exception("paper loop tick failed")
                self._record_failure(exc, phase="TICK", at=now, run_id=self._last_scan_run)
                result = {"action": "FAILED", "error": f"{type(exc).__name__}: {exc}"}
                if self._failures >= self.settings.max_consecutive_failures:
                    self._state = "STOPPED_AFTER_FAILURES"
            result["at"] = now.isoformat()
            result["consecutive_failures"] = self._failures
            self._last = result
            return result

    def _session_tick(self, now: datetime) -> dict[str, Any]:
        monitor = self.protective_monitor
        if now >= self._close_at(now) - timedelta(minutes=self.settings.eod_flatten_minutes):
            if monitor is not None and monitor.enabled:
                return {"action": "END_OF_DAY_FLATTEN", "supervisor": monitor.status()}
            flattened = self.positions.flatten(market=self.settings.market)
            self._check_positions(flattened)
            return {"action": "END_OF_DAY_FLATTEN", "result": flattened}
        if monitor is None or not monitor.enabled:
            protection = self.positions.manage()
            self._check_positions(protection)
            if protection.get("positions") or protection.get("orders"):
                return {"action": "EXITS_ONLY", "result": protection,
                        "reason": "INDEPENDENT_MONITOR_REQUIRED_FOR_SESSION_RESEARCH"}
        else:
            protection = monitor.status()
        key = self.idempotency_key(self.bucket(now))
        capacity_blocker = self._capacity_blocker()
        if capacity_blocker:
            deferred = {
                "status": "RESEARCH_DEFERRED_CAPACITY",
                "failure": capacity_blocker,
                "research_only": True,
                "at": now.isoformat(),
            }
            return {"action": "RESEARCH_ONLY", "research": deferred,
                    "reason": capacity_blocker, "supervisor": protection}
        blocked = self.entry_blocker()
        # An in-flight shortlist is asynchronous and may take longer than one
        # polling bucket. Re-read its persisted status on each tick until done;
        # otherwise SCANNING could be left unobserved for the rest of the day.
        if key != self._last_research_key or (
                self._last_research is not None
                and self._last_research.get("status") not in {"RESEARCH_COMPLETE"}):
            self._last_research_key = key
            try:
                research = self.cycles.research_session(
                    self.settings.universe_id, self.settings.market,
                    evaluation_key=key, evaluate_strategies=False)
                shortlist = research["payload"].get("shortlist") or {}
                self._last_research = {
                    "run_id": research["run_id"],
                    "status": (shortlist.get("status", "RESEARCH_FAILED")
                        if research["status"] in {"COMPLETE", "PARTIAL"}
                        else "RESEARCH_FAILED"),
                    "candidate_count": len(shortlist.get("candidates") or []),
                    "failure": research["payload"].get("failure"),
                    "research_only": False,
                    "at": self.clock().isoformat(),
                }
            except Exception as exc:
                _log.exception("scheduled read-only session research failed")
                self._last_research = {
                    "status": "RESEARCH_FAILED", "error": f"{type(exc).__name__}: {exc}",
                    "at": self.clock().isoformat()}
        if blocked or self._last_research is None \
                or self._last_research.get("status") != "RESEARCH_COMPLETE":
            return {"action": "RESEARCH_ONLY", "research": self._last_research,
                    "reason": blocked or "SESSION_RESEARCH_NOT_READY", "supervisor": protection}
        # Re-read controls after research; elapsed time and concurrent feed state can change admission.
        blocked = self.entry_blocker()
        if blocked:
            return {"action": "RESEARCH_ONLY", "research": self._last_research,
                    "reason": blocked, "supervisor": protection}
        if key == self._last_scan_key:
            return {"action": "MONITOR", "run_id": self._last_scan_run, "supervisor": protection}
        if self.reconcile_evidence is not None:
            self._last_evidence = self.reconcile_evidence()
        current = self.clock()
        blocked = self.entry_blocker()
        if blocked or not self.markets.is_regular_session(self.settings.market, current) \
                or current >= self._close_at(current) - timedelta(minutes=self.settings.eod_flatten_minutes):
            return {"action": "RESEARCH_ONLY", "research": self._last_research,
                    "reason": blocked or "ENTRY_CUTOFF_REACHED", "supervisor": protection}
        self._last_scan_key = key
        run = self.cycles.run(
            self.settings.universe_id, idempotency_key=key,
            operator=self.settings.operator, top_n=self.settings.top_n)
        self._last_scan_run = run.get("run_id")
        if run.get("status") != "COMPLETE":
            raise RuntimeError(f"paper cycle ended with {run.get('status')}")
        return {"action": "CYCLE", "run_id": run.get("run_id"),
                "status": run.get("status"), "research": self._last_research}

    def entry_blocker(self) -> str | None:
        if self._stop.is_set():
            return "PAPER_LOOP_STOPPED"
        return self._entry_pause_reason()

    @staticmethod
    def _check_positions(result: dict[str, Any]) -> None:
        failed = [row for row in (*result.get("orders", []), *result.get("positions", []))
                  if row.get("status") in {"MONITOR_FAILED", "RECONCILE_FAILED",
                                          "FLATTEN_FAILED", "REJECTED", "FAILED"}]
        if failed:
            raise RuntimeError(f"paper position monitoring failed: {failed}")

    def _record_failure(
        self, error: Exception, *, phase: str, at: datetime, run_id: str | None = None,
    ) -> None:
        """Retain and persist a redacted, stable failure summary; never persist exception text."""
        code = getattr(error, "code", None)
        if not isinstance(code, str) or not code or len(code) > 80 \
                or not all(char.isascii() and (char.isupper() or char.isdigit() or char == "_")
                           for char in code):
            code = type(error).__name__.upper()
        event = {
            "at": at.isoformat(), "phase": phase, "reason_code": code,
            "exception_type": type(error).__name__, "run_id": run_id,
        }
        self._last_failure = event
        self._failure_history.append(event)
        self._failure_history = self._failure_history[-20:]
        if self.record_failure is not None:
            try:
                self.record_failure(dict(event))
            except Exception:  # persistence failure must not mask the original safety halt
                _log.exception("paper loop failure event could not be persisted")

    def set_entries_enabled(self, enabled: bool, *, operator: str, reason: str) -> dict[str, Any]:
        if not isinstance(enabled, bool) or not operator.strip() or not reason.strip():
            raise ValueError("entry control requires a boolean, operator and reason")
        with self._lock:
            if enabled and self._state == "STOPPED_AFTER_FAILURES":
                raise ValueError("resolve failures and restart the API before resuming automatic entries")
            if enabled != self._entries_enabled:
                if self.record_control is not None:
                    self.record_control(enabled, operator, reason)
                self._entries_enabled = enabled
            return self.status()

    def _capacity_blocker(self) -> str | None:
        return (self.monitoring_capacity.entry_blocker()
                if self.monitoring_capacity is not None else None)

    def _entry_readiness_blocker(self) -> str | None:
        if self.entry_readiness_check is None:
            return None
        try:
            return self.entry_readiness_check()
        except Exception as exc:  # fail closed if a readiness provider is broken
            return f"ENTRY_READINESS_UNAVAILABLE: {type(exc).__name__}"

    def _entry_pause_reason(self, capacity: dict[str, Any] | None = None) -> str | None:
        blockers: list[str] = []
        if not self._entries_enabled:
            blockers.append("OPERATOR_PAUSED_ENTRIES")
        if self._state == "STOPPED_AFTER_FAILURES":
            blockers.append("STOPPED_AFTER_FAILURES")
        blocked_reason = getattr(self.gate, "blocked_reason", None)
        gate_reason = (blocked_reason() if callable(blocked_reason) else
                       "RISK_GATE_HALTED" if getattr(self.gate, "halted", True) else None)
        if gate_reason:
            blockers.append(gate_reason)
        capacity_reason = ("US_MONITORING_CAPACITY: " + "; ".join(capacity["blockers"])
                           if capacity is not None and capacity["blockers"] else None)
        if capacity is None:
            reason = self._capacity_blocker()
            if reason:
                capacity_reason = (reason if reason.startswith("US_MONITORING_CAPACITY:")
                                   else "US_MONITORING_CAPACITY: " + reason)
        if capacity_reason:
            blockers.append(capacity_reason)
        readiness_reason = self._entry_readiness_blocker()
        if readiness_reason:
            blockers.append(readiness_reason)
        monitor_reason = (self.protective_monitor.entry_blocker()
                          if self.protective_monitor is not None else None)
        if monitor_reason:
            blockers.append(monitor_reason)
        return "; ".join(blockers) or None

    # --- background thread ------------------------------------------------------------
    def seconds_until_next(self, now: datetime) -> float:
        nxt = self.bucket(now) + timedelta(minutes=self.settings.interval_minutes)
        return max(1.0, (nxt - now).total_seconds())

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        if self._state == "STOPPED_AFTER_FAILURES":
            raise RuntimeError("restart the API after resolving paper-loop failures")
        self._stop.clear()
        self._state = "RUNNING"
        if self.protective_monitor is not None:
            self.protective_monitor.start()
        self._thread = threading.Thread(target=self._run, name="paper-loop", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("shutdown timeout must be finite and nonnegative")
        deadline = time.monotonic() + timeout
        self._stop.set()
        if self.protective_monitor is not None:
            self.protective_monitor.request_stop()
        if self._thread is not None:
            self._thread.join(max(0., deadline - time.monotonic()))
            if self._thread.is_alive():
                self._state = "STOPPING"
                raise RuntimeError("paper loop is still processing; providers must remain open")
        if self.protective_monitor is not None:
            self.protective_monitor.stop(max(0., deadline - time.monotonic()))
        if self._state == "RUNNING":
            self._state = "STOPPED"

    def _run(self) -> None:
        try:
            self.recover_unfinished()
        except Exception as exc:
            _log.exception("paper loop startup evidence reconciliation failed")
            self._record_failure(exc, phase="STARTUP_RECOVERY", at=self.clock())
            self._state = "STOPPED_AFTER_FAILURES"
            self._failures += 1
        if self.protective_monitor is not None:
            self.protective_monitor.recovery_complete = (
                not self._recovery_failures and self._state != "STOPPED_AFTER_FAILURES")
        while not self._stop.is_set():
            self.tick()
            if self._stop.is_set():
                break
            self._stop.wait(min(self.wait_poll_seconds,
                                self.settings.monitor_interval_seconds,
                                self.seconds_until_next(self.clock())))

    def status(self) -> dict[str, Any]:
        capacity = self.monitoring_capacity.status() if self.monitoring_capacity is not None else None
        return {
            "state": self._state,
            "trading_mode": TradingMode.PAPER.value,
            "universe_id": self.settings.universe_id,
            "market": self.settings.market,
            "scheduling_scope": "SINGLE_MARKET",
            "interval_minutes": self.settings.interval_minutes,
            "top_n": self.settings.top_n,
            "eod_flatten_minutes": self.settings.eod_flatten_minutes,
            "monitor_interval_seconds": self.settings.monitor_interval_seconds,
            "entries_enabled": self._entries_enabled and not self._stop.is_set()
                               and self._state != "STOPPED_AFTER_FAILURES"
                               and not self.gate.halted
                               and (capacity is None or capacity["monitoring_capacity_verified"])
                               and self._capacity_blocker() is None
                               and self._entry_readiness_blocker() is None
                               and (self.protective_monitor is None
                                    or self.protective_monitor.entry_blocker() is None),
            "operator_entries_enabled": self._entries_enabled,
            "entry_pause_reason": self._entry_pause_reason(capacity),
            "monitoring_capacity": capacity,
            "evidence_collection": self._last_evidence,
            "protective_monitor": (
                self.protective_monitor.status() if self.protective_monitor is not None else None),
            "consecutive_failures": self._failures,
            "ticks": self._ticks,
            "recovered_runs": list(self._recovered),
            "last": self._last,
            "research": self._last_research,
            "research_schedule": "ONCE_PER_MARKET_SESSION" if getattr(
                self.cycles, "session_shortlists", False) else "PER_ENTRY_CYCLE",
            "recovery_failures": list(self._recovery_failures),
            "last_failure": dict(self._last_failure) if self._last_failure else None,
            "recent_failures": list(self._failure_history),
        }

    @staticmethod
    def _aware(at: datetime) -> None:
        if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("paper-loop clock must be timezone-aware")
