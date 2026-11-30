from __future__ import annotations

from datetime import datetime, timedelta, timezone

from stockmarket.core.india_live_monitor import IndiaLiveMonitor


class _Ledger:
    def __init__(self):
        self.paused = False
        self.health = None
        self.events = []

    def control(self):
        return {"entries_paused": self.paused}

    def pause_entries(self, *, actor, note):
        self.paused = True
        return {"entries_paused": True}

    def episodes(self, *, status=None):
        return []

    def orders(self, *, limit=1000):
        return []

    def exit_orders(self):
        return []

    def has_monitor_event(self, *, action, episode_id):
        return any(row["action"] == action and row["episode_id"] == episode_id
                   for row in self.events)

    def record_monitor_health(self, *, status, detail, consecutive_failures=0):
        self.health = {"status": status, "detail": detail,
                       "consecutive_failures": consecutive_failures}
        return self.health

    def monitor_health(self):
        return self.health

    def record_monitor_event(self, *, action, episode_id, details):
        self.events.append({"action": action, "episode_id": episode_id,
                            "details": details})


class _Broker:
    def __init__(self, remaining=None):
        self.remaining = remaining

    def request_budget_status(self):
        return {"remaining_nonessential_budget": self.remaining}


class _Executor:
    def __init__(self, *, remaining=None, failure=None):
        self.ledger = _Ledger()
        self.broker = _Broker(remaining)
        self.failure = failure
        self.calls = []

    def monitor_once(self, *, refresh_entries=True, full_reconciliation=True):
        self.calls.append((refresh_entries, full_reconciliation))
        if self.failure:
            raise self.failure
        return {"status": "HEALTHY"}


def test_monitor_schedules_entry_and_full_reconciliation_independently():
    now = [datetime(2026, 11, 27, 4, 0, tzinfo=timezone.utc)]
    executor = _Executor(remaining=None)
    monitor = IndiaLiveMonitor(executor, clock=lambda: now[0])

    assert monitor.run_once()["status"] == "HEALTHY"
    now[0] += timedelta(seconds=5)
    assert monitor.run_once()["status"] == "HEALTHY"

    assert executor.calls == [(True, True), (False, False)]
    assert monitor.cadence_status() == {
        "protective_order_interval_seconds": 5.0,
        "open_position_interval_seconds": 5.0,
        "entry_monitor_interval_seconds": 10.0,
        "full_reconciliation_interval_seconds": 60.0,
    }


def test_monitor_defers_optional_reconciliation_when_local_budget_is_low():
    executor = _Executor(remaining=1)
    monitor = IndiaLiveMonitor(executor, clock=lambda: datetime(
        2026, 11, 27, 4, 0, tzinfo=timezone.utc))

    result = monitor.run_once()

    assert result["status"] == "HEALTHY"
    assert result["result"]["budget_deferred"] == ["full_account_reconciliation"]
    assert executor.calls == [(True, False)]


def test_monitor_failure_latches_entries_paused_without_retrying_orders():
    executor = _Executor(failure=RuntimeError("synthetic broker outage"))
    monitor = IndiaLiveMonitor(executor, clock=lambda: datetime(
        2026, 11, 27, 4, 0, tzinfo=timezone.utc))

    result = monitor.run_once()

    assert result["status"] == "FAILED"
    assert executor.ledger.paused is True
    assert executor.ledger.health["status"] == "FAILED"
    assert executor.calls == [(True, True)]
