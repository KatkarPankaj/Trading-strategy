from __future__ import annotations

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import math
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from types import SimpleNamespace

from stockmarket.api.app import ApiContext, create_app
from stockmarket.core.executors import TradingMode
from stockmarket.core.india_live import IndiaExecutionMode, IndiaExecutionSettings
from stockmarket.core.india_live_ledger import IndiaLiveLedger, IndiaLiveLedgerError
from stockmarket.core.persistence.database import SQLiteDatabase
from stockmarket.core.security import Secret


NOW = datetime(2026, 11, 26, 8, 0, tzinfo=timezone.utc)


def make_ledger(tmp_path, *, retain=True, clock=lambda: NOW):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = SQLiteDatabase(str(tmp_path / "live-india.db"))
    return IndiaLiveLedger(db, clock=clock, data_retention_permitted=retain)


def create(ledger, **overrides):
    values = {
        "candidate_id": "research-candidate-1", "proposal_id": "proposal-1",
        "instrument_id": "XNSE:RELIANCE", "symbol": "RELIANCE",
        "quantity": 2, "order_type": "LIMIT", "limit_price": 1000.0,
        "stop_price": None, "strategy_version": "orb-v3",
        "risk_snapshot": {"status": "APPROVED", "risk_id": "risk-1"},
        "expires_at": NOW + timedelta(minutes=10),
    }
    values.update(overrides)
    return ledger.create_approval(**values)


def test_control_defaults_fail_safe_and_actions_are_audited(tmp_path):
    ledger = make_ledger(tmp_path)
    initial = ledger.control()
    assert initial["entries_paused"] is True
    assert initial["automated_enabled"] is False
    assert ledger.pause_entries(actor="operator", note="pause new entries")["entries_paused"]
    assert not ledger.disable_automation(actor="operator", note="disable auto")["automated_enabled"]
    events = ledger.db.query("SELECT action FROM india_live_events ORDER BY created_at")
    assert {row["action"] for row in events} == {"PAUSE_ENTRIES", "DISABLE_AUTOMATION"}


def test_approval_queue_is_durable_idempotent_and_rejects_conflicting_reuse(tmp_path):
    ledger = make_ledger(tmp_path)
    approval = create(ledger)
    assert approval["status"] == "PENDING"
    restarted = IndiaLiveLedger(
        SQLiteDatabase(str(tmp_path / "live-india.db")),
        clock=lambda: NOW, data_retention_permitted=True)
    assert restarted.get_approval(approval["approval_id"])["status"] == "PENDING"
    assert create(restarted)["approval_id"] == approval["approval_id"]
    with pytest.raises(IndiaLiveLedgerError, match="IDEMPOTENCY_CONFLICT"):
        create(restarted, quantity=1)


def test_concurrent_approval_reservations_cannot_overcommit_exposure(tmp_path):
    ledger = make_ledger(tmp_path)
    barrier = Barrier(4)

    def reserve(index):
        barrier.wait()
        try:
            create(ledger, candidate_id=f"candidate-{index}", proposal_id=f"proposal-{index}",
                   quantity=5, limit_price=1_000,
                   max_position_value_inr=5_000,
                   max_simultaneous_exposure_inr=15_000,
                   max_concurrent_positions=5)
            return "reserved"
        except IndiaLiveLedgerError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(reserve, range(4)))

    assert results.count("reserved") == 3
    assert results.count("PILOT_MAX_SIMULTANEOUS_EXPOSURE") == 1


def test_approval_requires_retention_permission_and_risk_approval(tmp_path):
    without_permission = make_ledger(tmp_path, retain=False)
    with pytest.raises(IndiaLiveLedgerError, match="RETENTION_PERMISSION"):
        create(without_permission)
    permitted = make_ledger(tmp_path / "other")
    with pytest.raises(IndiaLiveLedgerError, match="LIVE_RISK_APPROVAL_REQUIRED"):
        create(permitted, risk_snapshot={"status": "REJECTED"})


def test_approve_and_reject_are_explicit_audited_and_idempotent(tmp_path):
    ledger = make_ledger(tmp_path)
    pending = create(ledger)
    approved = ledger.decide_approval(pending["approval_id"], approve=True,
                                      actor="human", note="reviewed candidate")
    assert approved["status"] == "APPROVED"
    assert approved["decided_by"] == "human"
    assert ledger.decide_approval(pending["approval_id"], approve=True,
                                  actor="human", note="same decision")["status"] == "APPROVED"
    with pytest.raises(IndiaLiveLedgerError, match="ALREADY_DECIDED"):
        ledger.decide_approval(pending["approval_id"], approve=False,
                               actor="human", note="contradictory")
    other = create(ledger, proposal_id="proposal-2")
    rejected = ledger.decide_approval(other["approval_id"], approve=False,
                                      actor="human", note="strategy did not fit")
    assert rejected["status"] == "REJECTED"


def test_expired_approval_is_persistently_marked_expired(tmp_path):
    clock_state = {"now": NOW}
    ledger = make_ledger(tmp_path, clock=lambda: clock_state["now"])
    item = create(ledger, expires_at=NOW + timedelta(seconds=1))
    clock_state["now"] = NOW + timedelta(seconds=2)
    with pytest.raises(IndiaLiveLedgerError, match="APPROVAL_EXPIRED"):
        ledger.decide_approval(item["approval_id"], approve=True,
                               actor="human", note="too late")
    assert ledger.get_approval(item["approval_id"])["status"] == "EXPIRED"


def test_unapproved_and_oversized_orders_cannot_enter_queue(tmp_path):
    ledger = make_ledger(tmp_path)
    with pytest.raises(ValueError, match="configured pilot cap"):
        create(ledger, quantity=6, limit_price=1000.0)
    with pytest.raises(ValueError, match="LIMIT or STOP_LIMIT"):
        create(ledger, order_type="MARKET")


@pytest.mark.parametrize("price", [math.nan, math.inf, -math.inf])
def test_non_finite_prices_cannot_enter_queue(tmp_path, price):
    ledger = make_ledger(tmp_path)
    with pytest.raises(ValueError):
        create(ledger, limit_price=price)
    with pytest.raises(ValueError):
        create(ledger, order_type="STOP_LIMIT", stop_price=price)


def test_dashboard_approval_route_records_human_decision_without_order_submission(tmp_path):
    ledger = make_ledger(tmp_path)
    pending = create(ledger)
    context = ApiContext(
        settings=SimpleNamespace(), paper=SimpleNamespace(mode=TradingMode.PAPER),
        live=None, store=SimpleNamespace(), health=None, api_token=Secret("test-token"),
        india_execution_settings=IndiaExecutionSettings(
            mode=IndiaExecutionMode.LIVE_MANUAL, live_trading_enabled=False,
            entries_paused=True),
        india_live_ledger=ledger,
    )
    with TestClient(create_app(context)) as client:
        headers = {"Authorization": "Bearer test-token"}
        approvals = client.get("/india/live/approvals", headers=headers)
        assert approvals.status_code == 200
        assert approvals.json()["approvals"][0]["status"] == "PENDING"
        response = client.post(
            f"/india/live/approvals/{pending['approval_id']}/approve",
            headers=headers, json={"operator": "human", "note": "reviewed"})
        assert response.status_code == 200, response.text
        assert response.json()["order_submission"] == "NOT_SUBMITTED"
        assert ledger.get_approval(pending["approval_id"])["status"] == "APPROVED"
        assert ledger.db.query("SELECT client_order_id FROM india_live_orders") == []
        history = client.get("/india/live/execution-history", headers=headers)
        assert history.status_code == 200
        assert history.json()["summary"]["orders"] == 0
        assert history.json()["orders"] == []
        assert history.json()["fills"] == []


def test_execution_history_returns_normalized_fields_and_hides_provider_payload(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.db.execute(
        "INSERT INTO india_live_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("client-1", "approval-1", "broker-1", "XNSE:RELIANCE", "COMPLETE",
         1, 1, 1000.0, NOW.isoformat(), NOW.isoformat(), None))
    ledger.db.execute(
        "INSERT INTO india_live_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("trade-1", "broker-1", "XNSE:RELIANCE", 1, 1000.0, 2.5, 0.0,
         NOW.isoformat(), '{"charges_status":"ACTUAL","secret":"not for dashboard"}'))
    assert ledger.orders()[0]["broker_order_id"] == "broker-1"
    fill = ledger.fills()[0]
    assert fill["charges"] == 2.5
    assert "payload" not in fill
    assert ledger.execution_summary()["charges"] == 2.5
