from __future__ import annotations

from datetime import datetime, timedelta, timezone
from dataclasses import replace
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from types import SimpleNamespace

from stockmarket.api.app import ApiContext, create_app
from stockmarket.core.brokers import (
    BrokerAccount, BrokerOrderStatus, BrokerPosition, MarketStatus,
)
from stockmarket.core.data.kite_broker import KiteAmbiguousSubmission
from stockmarket.core.india_live import IndiaExecutionMode, IndiaExecutionSettings
from stockmarket.core.india_live_execution import (
    IndiaLiveExecutionBlocked, IndiaLiveExecutionService,
)
from stockmarket.core.india_live_ledger import IndiaLiveLedger, IndiaLiveLedgerError
from stockmarket.core.models import OrderStatus, PositionSide
from stockmarket.core.markets import default_markets
from stockmarket.core.persistence.database import SQLiteDatabase
from stockmarket.core.security import Secret
from stockmarket.core.executors import TradingMode


NOW = datetime(2026, 11, 26, 8, 0, tzinfo=timezone.utc)


class MockIndiaBroker:
    is_connected = True
    execution_environment = "MOCK"

    def __init__(self):
        self.submissions = []
        self.cash = 10_000
        self.quote_value = {"last_price": 999.0, "timestamp": NOW.isoformat()}
        self.status = BrokerOrderStatus("B-1", "client-1", OrderStatus.FILLED,
                                        2, 2, 999.0)
        self.fill_rows = [{"trade_id": "T-1", "order_id": "B-1", "quantity": 2,
                           "price": 999.0, "exchange_timestamp": NOW.isoformat()}]
        self.exit_status = BrokerOrderStatus("B-2", "stop-client", OrderStatus.CANCELLED,
                                             2, 0, None)
        self.ambiguous = False
        self.recovery_orders = ()
        self.position_quantity = 0
        self.pending_entry_orders = ()
        self.extra_holdings = ()
        self.target_status = BrokerOrderStatus("B-3", "target-client", OrderStatus.CANCELLED,
                                               2, 0, None)
        self.additional_statuses = {}
        self.next_broker_number = 1

    def market_status(self, market):
        return MarketStatus(market, True, NOW, "REGULAR")

    def quote(self, instrument_id):
        assert instrument_id == "XNSE:SYNTH"
        return self.quote_value

    def tick_size(self, instrument_id):
        assert instrument_id == "XNSE:SYNTH"
        return 0.05

    def account(self):
        return BrokerAccount("SYNTHETIC", "INR", self.cash,
                             {"INR": self.cash}, self.cash)

    def positions(self):
        if not self.position_quantity:
            return ()
        return (BrokerPosition("XNSE:SYNTH", "SYNTH", PositionSide.LONG,
                               self.position_quantity, 999.0, "INR"),)

    def holdings(self):
        return self.extra_holdings

    def open_orders(self):
        states = [*self.pending_entry_orders, self.exit_status, self.target_status,
                  *self.additional_statuses.values()]
        return tuple(state for state in states
                     if state.status in {OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED})

    def submit_order(self, order):
        self.submissions.append(order)
        if self.ambiguous:
            raise KiteAmbiguousSubmission("synthetic uncertain outcome")
        broker_id = f"B-{self.next_broker_number}"
        self.next_broker_number += 1
        if order.trade_intent.value == "BUY":
            self.position_quantity = order.quantity
            return broker_id
        if order.strategy == "india-live-protective-stop":
            state = BrokerOrderStatus(broker_id, order.client_order_id, OrderStatus.ACCEPTED,
                                      order.quantity, 0, None)
            if broker_id == "B-2":
                self.exit_status = state
            else:
                self.additional_statuses[broker_id] = state
            return broker_id
        state = BrokerOrderStatus(broker_id, order.client_order_id, OrderStatus.ACCEPTED,
                                  order.quantity, 0, None)
        if broker_id == "B-3":
            self.target_status = state
        else:
            self.additional_statuses[broker_id] = state
        return broker_id

    def managed_sellable_quantity(self, instrument_id, expected_quantity):
        assert instrument_id == "XNSE:SYNTH"
        return self.position_quantity

    def cancel_order(self, broker_order_id):
        if broker_order_id in self.additional_statuses:
            current = self.additional_statuses[broker_order_id]
            self.additional_statuses[broker_order_id] = BrokerOrderStatus(
                current.broker_order_id, current.client_order_id, OrderStatus.CANCELLED,
                current.quantity, current.filled_quantity, current.average_fill_price)
            return
        if broker_order_id == "B-2":
            self.exit_status = BrokerOrderStatus("B-2", "stop-client", OrderStatus.CANCELLED,
                                                 2, 0, None)
        elif broker_order_id == "B-3":
            self.target_status = BrokerOrderStatus("B-3", "target-client", OrderStatus.CANCELLED,
                                                   2, 0, None)

    def order_status(self, broker_order_id):
        if broker_order_id in self.additional_statuses:
            return self.additional_statuses[broker_order_id]
        if broker_order_id == "B-2":
            return self.exit_status
        if broker_order_id == "B-3":
            return self.target_status
        assert broker_order_id == "B-1"
        return self.status

    def trades(self):
        return self.fill_rows

    def all_orders(self):
        return self.recovery_orders


def setup(tmp_path, *, enabled=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    ledger = IndiaLiveLedger(SQLiteDatabase(str(tmp_path / "india-live.db")),
                             clock=lambda: NOW, data_retention_permitted=True)
    ledger.db.execute("UPDATE india_live_control SET entries_paused = 0 WHERE singleton = 1")
    approval = ledger.create_approval(
        candidate_id="candidate-1", proposal_id="proposal-1",
        instrument_id="XNSE:SYNTH", symbol="SYNTH", quantity=2,
        order_type="LIMIT", limit_price=1000, stop_price=None,
        strategy_version="strategy-v1",
        risk_snapshot={"status": "APPROVED", "entry_price": 1000,
                       "quote_timestamp": NOW.isoformat(),
                       "stop_loss": 975.0, "target": 1050.0,
                       "estimated_charges": 5.0},
        expires_at=NOW + timedelta(minutes=5))
    ledger.decide_approval(approval["approval_id"], approve=True,
                           actor="human", note="synthetic test approval")
    ledger.record_reconciliation(status="MATCHED", app_state_hash="app-hash",
                                 broker_state_hash="broker-hash", detail="synthetic match")
    ledger.record_monitor_health(status="HEALTHY", detail="synthetic monitor check")
    settings = IndiaExecutionSettings(
        mode=IndiaExecutionMode.LIVE_MANUAL, live_trading_enabled=enabled,
        live_auto_enabled=False, entries_paused=False, static_ip_verified=True,
        data_retention_permission_confirmed=True)
    broker = MockIndiaBroker()
    service = IndiaLiveExecutionService(settings, ledger, broker, clock=lambda: NOW,
                                        charge_resolver=lambda trade: 2.5,
                                        entry_charge_estimator=lambda qty, price: 4.2)
    return ledger, broker, service, approval


def test_manual_approval_reaches_injected_mock_once_and_persists_order(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    result = service.submit_approved_entry(approval["approval_id"])
    assert result["submitted"] is True
    assert result["order"]["status"] == "ACCEPTED"
    assert result["order"]["broker_order_id"] == "B-1"
    assert len(broker.submissions) == 1
    duplicate = service.submit_approved_entry(approval["approval_id"])
    assert duplicate["submitted"] is False
    assert len(broker.submissions) == 1
    assert ledger.orders()[0]["client_order_id"] == result["order"]["client_order_id"]


def test_approval_broker_wait_does_not_hold_monitor_write_lock(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    ledger, broker, service, approval = setup(tmp_path)
    reading = Event()
    release = Event()
    current_positions = broker.positions

    def blocked_positions():
        reading.set()
        assert release.wait(4)
        return current_positions()

    broker.positions = blocked_positions
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(service.submit_approved_entry, approval["approval_id"])
        try:
            assert reading.wait(4)
            ledger.record_monitor_health(status="HEALTHY", detail="protective worker completed during broker read")
        finally:
            release.set()
        assert pending.result(timeout=5)["submitted"]
    assert len(broker.submissions) == 1

def test_history_snapshot_does_not_take_protection_writer_lock(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    ledger, _, _, _ = setup(tmp_path)
    writing, release = Event(), Event()

    def hold_uncommitted_write():
        with ledger.db.transaction():
            ledger.pause_entries(actor="monitor", note="test write in progress")
            writing.set()
            assert release.wait(4)

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(hold_uncommitted_write)
        try:
            assert writing.wait(4)
            with ledger.db.read_snapshot():
                assert ledger.control()["entries_paused"] is False
        finally:
            release.set()
        pending.result(timeout=5)
    assert ledger.control()["entries_paused"] is True


def test_monitor_latches_storage_failure_and_reconciles_after_writer_releases(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from stockmarket.core.india_live_monitor import IndiaLiveMonitor

    ledger, _, service, _ = setup(tmp_path)
    monitor = IndiaLiveMonitor(service, clock=lambda: NOW)
    writing, release = Event(), Event()

    def hold_writer():
        with ledger.db.transaction():
            writing.set()
            assert release.wait(8)

    with ThreadPoolExecutor(max_workers=1) as executor:
        writer = executor.submit(hold_writer)
        try:
            assert writing.wait(4)
            outcome = monitor.run_once()
            assert outcome["status"] == "FAILED" and "DATABASE_LOCK_TIMEOUT" in outcome["error"]
            assert service.check_monitor_readiness() == "INDIA_PROTECTIVE_MONITOR_STORAGE_UNAVAILABLE"
        finally:
            release.set()
        writer.result(timeout=5)
    assert monitor.run_once()["status"] == "HEALTHY"
    assert ledger.reconciliation()["status"] == "MATCHED"
    assert ledger.control()["entries_paused"]


def test_strategy_proposal_becomes_parameter_bound_pending_approval(tmp_path):
    ledger, broker, service, _ = setup(tmp_path)
    proposal = {
        "proposal_id": "strategy-proposal-2", "intent": "BUY", "side": "BUY",
        "order_type": "STOP", "instrument_id": "XNSE:SYNTH", "symbol": "SYNTH",
        "quantity": 2, "entry_price": 1000, "stop_price": 975,
        "target_price": 1050, "strategy_version": "orb-v4",
        "risk_decision_id": "risk-2",
    }
    approval = service.queue_approved_strategy_proposal(
        run_id="research-run-1", candidate_id="candidate-2", proposal=proposal)
    assert approval["status"] == "PENDING"
    assert approval["order_type"] == "STOP_LIMIT"
    assert approval["stop_price"] == 1000
    assert approval["risk_snapshot"]["stop_loss"] == 975
    assert approval["risk_snapshot"]["target"] == 1050
    assert approval["risk_snapshot"]["estimated_charges"] == 8.4
    assert not broker.submissions


def test_candidate_quantity_is_sized_to_cash_reserve_and_round_trip_charges(tmp_path):
    ledger, broker, service, _ = setup(tmp_path)
    proposal = {
        "proposal_id": "sized-proposal", "intent": "BUY", "side": "BUY",
        "order_type": "LIMIT", "instrument_id": "XNSE:SYNTH", "symbol": "SYNTH",
        "quantity": 10, "entry_price": 1000, "stop_price": 975,
        "target_price": 1050, "strategy_version": "orb-sized",
        "risk_decision_id": "risk-sized",
    }

    approval = service.queue_approved_strategy_proposal(
        run_id="research-run", candidate_id="candidate-sized", proposal=proposal)

    assert approval["quantity"] == 4
    assert approval["risk_snapshot"]["strategy_requested_quantity"] == 10
    assert approval["risk_snapshot"]["quantity_sized_to_budget"] == 4
    assert approval["quantity"] * approval["limit_price"] <= 5_000
    assert approval["risk_snapshot"]["estimated_charges"] == 8.4
    assert approval["risk_snapshot"]["expected_net_profit_inr"] == 191.6


def test_pending_partial_entry_counts_exposure_but_not_a_second_position_slot(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    order, _ = ledger.begin_order_submission(approval["approval_id"])
    ledger.update_live_order(order["client_order_id"], status="PARTIALLY_FILLED",
        broker_order_id="B-PENDING", filled_quantity=1)
    broker.position_quantity = 1
    broker.pending_entry_orders = (BrokerOrderStatus("B-PENDING", "client-pending",
        OrderStatus.PARTIALLY_FILLED, 2, 1, 999.0),)
    ledger.record_entry_episode_fill(approval_id=approval["approval_id"], trade_id="T-PARTIAL",
        quantity=1, price=999.0, charges=2.5, charges_status="ESTIMATED", filled_at=NOW)

    snapshot = service._account_risk_state(broker.account())

    assert snapshot["open_positions"] == 1
    assert snapshot["pending_positions"] == 0
    assert snapshot["total_position_slots"] == 1
    assert snapshot["position_exposure_inr"] == 999.0
    assert snapshot["pending_entry_exposure_inr"] == 1_000.0
    assert snapshot["committed_exposure_inr"] == 1_999.0


def test_dashboard_manual_approval_submits_through_injected_mock(tmp_path):
    ledger, broker, service, _ = setup(tmp_path)
    proposal = {
        "proposal_id": "dashboard-proposal", "intent": "BUY", "side": "BUY",
        "order_type": "LIMIT", "instrument_id": "XNSE:SYNTH", "symbol": "SYNTH",
        "quantity": 2, "entry_price": 1000, "stop_price": 975,
        "target_price": 1050, "strategy_version": "orb-v5",
        "risk_decision_id": "risk-dashboard",
    }
    pending = service.queue_approved_strategy_proposal(
        run_id="research-run", candidate_id="candidate-dashboard", proposal=proposal)
    context = ApiContext(
        settings=SimpleNamespace(), paper=SimpleNamespace(mode=TradingMode.PAPER),
        live=None, store=SimpleNamespace(), health=None, api_token=Secret("synthetic-token"),
        india_execution_settings=service.settings, india_live_ledger=ledger,
        india_live_executor=service)
    with TestClient(create_app(context)) as client:
        response = client.post(
            f"/india/live/approvals/{pending['approval_id']}/approve",
            headers={"Authorization": "Bearer synthetic-token"},
            json={"operator": "tester", "note": "synthetic approval"})
        assert response.status_code == 200, response.text
        assert response.json()["order_submission"]["submitted"] is True
        assert len(broker.submissions) == 1
        assert ledger.orders()[0]["broker_order_id"] == "B-1"


def test_deterministic_manual_acceptance_to_dashboard_confirmed_net_pnl(tmp_path):
    """Synthetic ranked candidate -> risk proposal -> human approval -> broker -> dashboard."""
    ledger, broker, service, _ = setup(tmp_path)

    class RankedCandidateStrategy:
        def evaluate(self, run_id, candidate_id, *, evaluation_as_of=None):
            assert run_id == "synthetic-top25-run"
            assert candidate_id == "ranked-nse-candidate"
            return {"status": "RISK_APPROVED", "trade_proposal": {
                "proposal_id": "acceptance-proposal", "intent": "BUY", "side": "BUY",
                "order_type": "LIMIT", "instrument_id": "XNSE:SYNTH", "symbol": "SYNTH",
                "quantity": 2, "entry_price": 1000, "stop_price": 975,
                "target_price": 1050, "strategy_version": "orb-acceptance-v1",
                "risk_decision_id": "acceptance-risk-1"}}

    context = ApiContext(
        settings=SimpleNamespace(), paper=SimpleNamespace(mode=TradingMode.PAPER),
        live=None, store=SimpleNamespace(), health=None, api_token=Secret("synthetic-token"),
        india_execution_settings=service.settings, india_live_ledger=ledger,
        india_live_executor=service, trade_proposals=RankedCandidateStrategy())
    headers = {"Authorization": "Bearer synthetic-token"}
    with TestClient(create_app(context)) as client:
        queued = client.post(
            "/india/live/approvals/from-research/synthetic-top25-run/ranked-nse-candidate",
            headers=headers, json={})
        assert queued.status_code == 200, queued.text
        assert queued.json()["status"] == "PENDING_MANUAL_APPROVAL"
        assert queued.json()["order_submission"] == "NOT_SUBMITTED"
        approval_id = queued.json()["approval"]["approval_id"]

        approved = client.post(
            f"/india/live/approvals/{approval_id}/approve", headers=headers,
            json={"operator": "synthetic-reviewer", "note": "offline acceptance"})
        assert approved.status_code == 200, approved.text
        assert approved.json()["order_submission"]["submitted"] is True
        client_order_id = approved.json()["order_submission"]["order"]["client_order_id"]

        assert service.refresh_order(client_order_id)["status"] == "FILLED"
        stop = ledger.exit_orders(episode_id=approval_id)[0]
        broker.exit_status = BrokerOrderStatus(
            stop["broker_order_id"], stop["client_order_id"], OrderStatus.FILLED,
            2, 2, 1020.0)
        broker.position_quantity = 0
        broker.fill_rows.append({"trade_id": "T-ACCEPTANCE-EXIT",
            "order_id": stop["broker_order_id"], "quantity": 2, "price": 1020.0,
            "fill_timestamp": "2026-11-26 13:30:01"})
        service.refresh_protective_exits()

        assert ledger.episode(approval_id)["realized_net_pnl"] is None
        for trade_id, broker_id, charges in (
            ("T-1", "B-1", 4.2),
            ("T-ACCEPTANCE-EXIT", stop["broker_order_id"], 3.0),
        ):
            body = {"trade_id": trade_id, "broker_order_id": broker_id, "charges": charges,
                    "operator": "synthetic-reviewer", "source_reference": "synthetic-statement"}
            confirmed = client.post("/india/live/charges/confirm", headers=headers, json=body)
            assert confirmed.status_code == 200, confirmed.text
            repeated = client.post("/india/live/charges/confirm", headers=headers, json=body)
            assert repeated.status_code == 200, repeated.text
            body["charges"] += 1
            conflict = client.post("/india/live/charges/confirm", headers=headers, json=body)
            assert conflict.status_code == 409, conflict.text

        history = client.get("/india/live/execution-history", headers=headers)
        assert history.status_code == 200
        report = history.json()
        episode = next(row for row in report["episodes"] if row["episode_id"] == approval_id)
        assert episode["status"] == "CLOSED"
        assert episode["realized_net_pnl"] == 34.8
        assert report["summary"]["actual_charges"] == 7.2
        assert report["summary"]["estimated_charges"] == 0


def test_rejected_research_candidate_is_a_no_trade_without_order_records(tmp_path):
    ledger, broker, service, _ = setup(tmp_path)

    class NoTradeStrategy:
        def evaluate(self, run_id, candidate_id, *, evaluation_as_of=None):
            return {"status": "REJECTED", "rejection_reason": "strategy edge below threshold"}

    context = ApiContext(
        settings=SimpleNamespace(), paper=SimpleNamespace(mode=TradingMode.PAPER),
        live=None, store=SimpleNamespace(), health=None, api_token=Secret("synthetic-token"),
        india_execution_settings=service.settings, india_live_ledger=ledger,
        india_live_executor=service, trade_proposals=NoTradeStrategy())
    with TestClient(create_app(context)) as client:
        response = client.post(
            "/india/live/approvals/from-research/run-no-edge/candidate-no-edge",
            headers={"Authorization": "Bearer synthetic-token"}, json={})
        assert response.status_code == 200
        assert response.json()["status"] == "REJECTED"
        assert response.json()["approval"] is None
        assert ledger.orders() == []
        assert broker.submissions == []


def test_execution_stays_disabled_and_stale_quote_blocks_before_submit(tmp_path):
    _, broker, disabled, approval = setup(tmp_path, enabled=False)
    with pytest.raises(IndiaLiveExecutionBlocked, match="LIVE_TRADING_ENABLED_IS_FALSE"):
        disabled.submit_approved_entry(approval["approval_id"])
    assert not broker.submissions

    _, stale_broker, service, stale_approval = setup(tmp_path / "stale")
    stale_broker.quote_value["timestamp"] = (NOW - timedelta(minutes=1)).isoformat()
    with pytest.raises(IndiaLiveExecutionBlocked, match="LIVE_QUOTE_STALE"):
        service.submit_approved_entry(stale_approval["approval_id"])
    assert not stale_broker.submissions


def test_live_pilot_funds_and_short_research_are_enforced(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    broker.cash = 100
    with pytest.raises(IndiaLiveExecutionBlocked, match="insufficient available funds"):
        service.submit_approved_entry(approval["approval_id"])
    assert not broker.submissions
    proposal = {"intent": "SHORT_SELL", "side": "SELL"}
    with pytest.raises(IndiaLiveExecutionBlocked, match="SHORT_RESEARCH_ONLY"):
        service.queue_approved_strategy_proposal(
            run_id="run", candidate_id="short-candidate", proposal=proposal)


def test_fill_sync_is_durable_and_idempotent(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    client_order_id = sent["order"]["client_order_id"]
    first = service.refresh_order(client_order_id)
    second = service.refresh_order(client_order_id)
    assert first["status"] == "FILLED"
    assert second["filled_quantity"] == 2
    assert len(ledger.fills()) == 1
    assert ledger.fills()[0]["charges"] == 2.5
    assert ledger.fills()[0]["charges_status"] == "ESTIMATED"
    assert ledger.execution_summary()["estimated_charges"] == 2.5
    episode = ledger.episode(approval["approval_id"])
    assert episode["remaining_quantity"] == 2
    stops = ledger.exit_orders(episode_id=approval["approval_id"])
    assert len(stops) == 1
    assert stops[0]["role"] == "PROTECTIVE_STOP"
    assert stops[0]["quantity"] == 2
    assert stops[0]["status"] == "ACCEPTED"
    assert stops[0]["stop_price"] == 975
    assert stops[0]["limit_price"] == 974.95
    assert len(broker.submissions) == 2
    service.refresh_order(client_order_id)
    assert len(broker.submissions) == 2


def test_fill_uses_conservative_charge_estimate_without_broker_charge_resolver(tmp_path):
    from dataclasses import replace
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service = replace(service, charge_resolver=None)
    service.refresh_order(sent["order"]["client_order_id"])
    fill = ledger.fills()[0]
    assert fill["charges"] == 4.2
    assert fill["charges_status"] == "ESTIMATED"
    assert ledger.execution_summary()["estimated_charges"] == 4.2


def test_protective_stop_fill_closes_episode_and_records_actual_net_pnl(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    broker.fill_rows[0]["charges"] = 4.2
    broker.fill_rows[0]["fill_timestamp"] = "2026-11-26 13:30:01"
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    stop = ledger.exit_orders(episode_id=approval["approval_id"])[0]
    broker.exit_status = BrokerOrderStatus("B-2", stop["client_order_id"],
        OrderStatus.FILLED, 2, 2, 970.0)
    broker.fill_rows.append({"trade_id": "T-EXIT", "order_id": "B-2", "quantity": 2,
        "price": 970.0, "charges": 3.0, "exchange_timestamp": NOW.isoformat()})

    result = service.refresh_protective_exits()
    episode = ledger.episode(approval["approval_id"])
    assert result == {"orders_refreshed": 1, "fills_recorded": 1,
                      "unresolved_submissions": 0}
    assert episode["status"] == "CLOSED"
    assert episode["remaining_quantity"] == 0
    assert episode["opened_at"] == "2026-11-26T08:00:01+00:00"
    assert episode["realized_gross_pnl"] == -58.0
    assert episode["realized_net_pnl"] == -65.2
    assert ledger.execution_summary()["realized_net_pnl"] == -65.2
    assert ledger.pilot_usage()["daily_realized_loss_inr"] == 58.0
    assert ledger.pilot_usage()["daily_charges_inr"] == 7.2
    assert ledger.pilot_usage()["cumulative_pilot_loss_inr"] == 65.2
    assert service.refresh_protective_exits()["fills_recorded"] == 0
    before = ledger.exit_orders(episode_id=approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    assert ledger.exit_orders(episode_id=approval["approval_id"]) == before


def test_target_exit_owns_episode_cancels_stop_and_submits_one_limit(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    broker.quote_value["last_price"] = 1051

    result = service.coordinate_target_exit(approval["approval_id"])

    assert result["status"] == "ESCALATED"
    assert result["quantity"] == 2
    assert any(row["role"] == "PROTECTIVE_STOP" and row["status"] == "ACCEPTED"
               for row in ledger.exit_orders(episode_id=approval["approval_id"]))
    assert broker.target_status.status is OrderStatus.CANCELLED
    assert broker.submissions[-1].trade_intent.value == "SELL_TO_CLOSE"
    state = ledger.exit_coordination(approval["approval_id"])
    assert state["state"] == "ESCALATED"
    assert state["reason"] == "TARGET"
    assert any(row["role"] == "PROTECTIVE_STOP" and row["status"] == "ACCEPTED"
               for row in ledger.exit_orders(episode_id=approval["approval_id"]))


def test_second_exit_reason_cannot_acquire_active_position_coordination(tmp_path):
    ledger, _, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    claim, acquired = ledger.acquire_exit_coordination(
        episode_id=approval["approval_id"], owner_token="first", reason="TARGET", quantity=1)
    assert acquired
    second, acquired = ledger.acquire_exit_coordination(
        episode_id=approval["approval_id"], owner_token="second", reason="EMERGENCY", quantity=1)
    assert not acquired
    assert second["owner_token"] == claim["owner_token"]


def test_exit_order_creation_requires_single_coordinator_owner(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])

    with pytest.raises(IndiaLiveLedgerError, match="EXIT_COORDINATION_OWNERSHIP_REQUIRED"):
        ledger.begin_exit_order(client_order_id="unowned-target",
            episode_id=approval["approval_id"], role="TARGET", quantity=2,
            stop_price=None, limit_price=1050)

    claim, acquired = ledger.acquire_exit_coordination(
        episode_id=approval["approval_id"], owner_token="owner-one",
        reason="TARGET", quantity=2)
    assert acquired and claim["state"] == "PREPARING"
    ledger.update_exit_coordination(approval["approval_id"], owner_token="owner-one",
        state="SUBMITTING", detail="synthetic target intent persisted")
    stop = next(row for row in ledger.exit_orders(episode_id=approval["approval_id"])
                if row["role"] == "PROTECTIVE_STOP")
    ledger.update_exit_order(stop["client_order_id"], status="CANCELLED")
    _, created = ledger.begin_exit_order(client_order_id="target-one",
        episode_id=approval["approval_id"], role="TARGET", quantity=2,
        stop_price=None, limit_price=1050)
    assert created
    with pytest.raises(IndiaLiveLedgerError, match="COMPETING_EXIT_ORDER_ALREADY_COMMITTED"):
        ledger.begin_exit_order(client_order_id="target-two",
            episode_id=approval["approval_id"], role="EMERGENCY_EXIT", quantity=2,
            stop_price=None, limit_price=999)


def test_emergency_position_exit_uses_shared_coordinator(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])

    result = service.coordinate_target_exit(approval["approval_id"], reason="EMERGENCY")

    assert result["status"] == "ESCALATED"
    assert result["quantity"] == 2
    assert ledger.exit_coordination(approval["approval_id"])["reason"] == "EMERGENCY"
    assert any(row["role"] == "EMERGENCY" for row in
               ledger.exit_orders(episode_id=approval["approval_id"]))


def test_account_reconciliation_detects_unmanaged_holdings(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    broker.extra_holdings = (BrokerPosition("XNSE:OTHER", "OTHER", PositionSide.LONG,
        10, 100, "INR"),)

    result = service.reconcile_account_state()

    assert result["status"] == "FAILED"
    assert "BROKER_MANAGED_POSITION_QUANTITY_MISMATCH" in result["detail"]


def test_account_reconciliation_accounts_for_verified_off_universe_holdings(tmp_path):
    _, broker, service, _ = setup(tmp_path)
    broker.extra_holdings = (
        BrokerPosition("UNMANAGED:NSE:OTHER", "OTHER", PositionSide.LONG, 10, 100, "INR"),
    )

    result = service.reconcile_account_state()

    assert result["status"] == "MATCHED"
    assert "verified_unmanaged_holdings=1" in result["detail"]
    assert not broker.submissions


def test_target_exit_refuses_unconfirmed_stop_cancellation(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    broker.quote_value["last_price"] = 1060
    broker.cancel_order = lambda broker_order_id: setattr(
        broker, "exit_status", BrokerOrderStatus("B-2", "stop-client",
            OrderStatus.CANCEL_PENDING, 2, 0, None))

    with pytest.raises(IndiaLiveExecutionBlocked, match="STOP_CANCEL_NOT_CONFIRMED"):
        service.coordinate_target_exit(approval["approval_id"])

    assert len(broker.submissions) == 2  # entry plus stop; no competing target order
    assert ledger.exit_coordination(approval["approval_id"])["state"] == "ESCALATED"


def test_stale_target_quote_keeps_sell_order_unsubmitted(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    broker.quote_value.update(last_price=1060,
        timestamp=(NOW - timedelta(minutes=5)).isoformat())

    with pytest.raises(IndiaLiveExecutionBlocked, match="TARGET_EXIT_QUOTE_STALE"):
        service.coordinate_target_exit(approval["approval_id"])

    assert len(broker.submissions) == 2  # entry plus protective stop only
    assert ledger.exit_orders(episode_id=approval["approval_id"])[0]["status"] == "ACCEPTED"


def test_target_stop_fill_race_reconciles_stop_and_never_submits_target(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    broker.quote_value["last_price"] = 1060
    broker.cancel_order = lambda broker_order_id: (
        setattr(broker, "position_quantity", 0),
        setattr(broker, "exit_status", BrokerOrderStatus("B-2", "stop-client",
            OrderStatus.FILLED, 2, 2, 970.0)),
        broker.fill_rows.append({"trade_id": "T-STOP-RACE", "order_id": "B-2",
            "quantity": 2, "price": 970.0, "charges": 3.0,
            "exchange_timestamp": NOW.isoformat()}))

    with pytest.raises(IndiaLiveExecutionBlocked, match="STOP_FILL_RACE_REQUIRES_POSITION_RECHECK"):
        service.coordinate_target_exit(approval["approval_id"])

    assert ledger.episode(approval["approval_id"])["status"] == "CLOSED"
    assert len(broker.submissions) == 2  # entry and stop only


def test_escalated_exit_retry_requires_reconciliation_and_restored_protection(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    broker.quote_value["last_price"] = 1060
    first = service.coordinate_target_exit(approval["approval_id"])
    old_owner = ledger.exit_coordination(approval["approval_id"])["owner_token"]
    assert first["status"] == "ESCALATED"

    second = service.coordinate_target_exit(approval["approval_id"])

    assert second["status"] == "ESCALATED"
    assert ledger.exit_coordination(approval["approval_id"])["owner_token"] != old_owner
    assert len([order for order in broker.submissions
                if order.strategy.startswith("india-coordinated-")]) == 2


def test_restart_during_protection_cancellation_restores_stop_without_resubmitting_exit(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    claim, acquired = ledger.acquire_exit_coordination(
        episode_id=approval["approval_id"], owner_token="crashed-worker",
        reason="TARGET", quantity=2)
    assert acquired
    ledger.update_exit_coordination(approval["approval_id"], owner_token="crashed-worker",
        state="VERIFYING_POSITION", detail="synthetic crash after stop cancellation")
    stop = ledger.exit_orders(episode_id=approval["approval_id"])[0]
    ledger.update_exit_order(stop["client_order_id"], status="CANCELLED")
    broker.exit_status = BrokerOrderStatus("B-2", "stop-client", OrderStatus.CANCELLED,
                                           2, 0, None)

    restarted_ledger = IndiaLiveLedger(
        SQLiteDatabase(str(tmp_path / "india-live.db")), clock=lambda: NOW,
        data_retention_permitted=True)
    restarted = IndiaLiveExecutionService(service.settings, restarted_ledger, broker,
        clock=lambda: NOW, charge_resolver=lambda trade: 2.5,
        entry_charge_estimator=lambda qty, price: 4.2)
    with pytest.raises(IndiaLiveExecutionBlocked, match="EXIT_COORDINATION_ESCALATED"):
        restarted.monitor_once()

    assert ledger.exit_coordination(approval["approval_id"])["state"] == "ESCALATED"
    assert any(row["role"] == "PROTECTIVE_STOP" and row["status"] == "ACCEPTED"
               for row in ledger.exit_orders(episode_id=approval["approval_id"]))
    assert not any(order.strategy.startswith("india-coordinated-")
                   for order in broker.submissions)


def test_max_holding_policy_uses_coordinator_and_records_reason(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    service = replace(service, settings=replace(service.settings, max_holding_minutes=30))
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    ledger.db.execute("UPDATE india_live_episodes SET opened_at = ? WHERE episode_id = ?",
                      ((NOW - timedelta(hours=1)).isoformat(), approval["approval_id"]))

    with pytest.raises(IndiaLiveExecutionBlocked, match="EXIT_COORDINATION_ESCALATED"):
        service.monitor_once()
    assert ledger.exit_coordination(approval["approval_id"])["reason"] == "MAX_HOLD"
    assert any(row["role"] == "MAX_HOLD" for row in
               ledger.exit_orders(episode_id=approval["approval_id"]))


def test_end_of_day_policy_uses_reviewed_xnse_close_and_coordinator(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    service = replace(service, settings=replace(service.settings, eod_exit_minutes=120),
                      markets=default_markets())
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])

    with pytest.raises(IndiaLiveExecutionBlocked, match="EXIT_COORDINATION_ESCALATED"):
        service.monitor_once()

    state = ledger.exit_coordination(approval["approval_id"])
    assert state and state["reason"] == "END_OF_DAY"
    assert any(row["role"] == "END_OF_DAY" for row in
               ledger.exit_orders(episode_id=approval["approval_id"]))


def test_ambiguous_submit_restart_recovers_order_without_retry(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    broker.ambiguous = True
    outcome = service.submit_approved_entry(approval["approval_id"])
    assert outcome["reason"] == "RECONCILIATION_REQUIRED"
    assert outcome["order"]["status"] == "OUTCOME_UNKNOWN"
    client_id = outcome["order"]["client_order_id"]
    tag = "c" + sha256(client_id.encode("utf-8")).hexdigest()[:19]
    broker.recovery_orders = (BrokerOrderStatus(
        "B-1", tag, OrderStatus.ACCEPTED, 2, 0, None),)

    # A second service instance models a process restart using the same live ledger.
    restarted_ledger = IndiaLiveLedger(
        SQLiteDatabase(str(tmp_path / "india-live.db")), clock=lambda: NOW,
        data_retention_permitted=True)
    restarted = IndiaLiveExecutionService(service.settings, restarted_ledger, broker,
        clock=lambda: NOW, charge_resolver=lambda trade: 2.5)
    report = restarted.reconcile_unknown_submissions()
    assert report == {"recovered": 1, "unresolved": 0, "conflicts": 0}
    assert restarted_ledger.orders()[0]["broker_order_id"] == "B-1"
    assert len(broker.submissions) == 1


def test_resume_route_requires_auth_and_keeps_ledger_paused_when_readiness_fails(tmp_path):
    ledger = IndiaLiveLedger(SQLiteDatabase(str(tmp_path / "paused-live.db")),
                             data_retention_permitted=True)
    context = ApiContext(
        settings=SimpleNamespace(), paper=SimpleNamespace(mode=TradingMode.PAPER),
        live=None, store=SimpleNamespace(), health=None, api_token=Secret("synthetic-token"),
        india_live_ledger=ledger)
    try:
        with TestClient(create_app(context)) as client:
            body = {"operator": "reviewer", "note": "offline readiness check"}
            path = "/india/live/control/resume"
            unauthorized = client.post(path, json=body)
            assert unauthorized.status_code in {401, 403}
            response = client.post(path, json=body,
                                   headers={"Authorization": "Bearer synthetic-token"})
            assert response.status_code == 409
            assert "India live-manual mode is disabled" in response.json()["detail"]
            assert ledger.control()["entries_paused"] is True
    finally:
        ledger.db.close()


def test_ranked_candidate_watch_is_durable_and_expires_without_evaluating_while_paused(tmp_path):
    from stockmarket.core.india_candidate_watch import IndiaCandidateWatch

    now = [NOW]
    path = str(tmp_path / "watch.db")
    settings = SimpleNamespace(data_retention_permission_confirmed=True, eod_exit_minutes=10,
                               live_trading_enabled=False, live_auto_enabled=False)
    instrument = "XNSE:SYNTH"
    run = {"payload": {"request": {"universe_id": "IN_NIFTY50"},
            "shortlist": {"market": "IN", "session": "2026-11-26",
                          "status": "RESEARCH_COMPLETE", "candidates": [{"instrument_id": instrument}]}},
           "candidates": [{"instrument_id": instrument, "stage": "STRATEGY_SELECTED"}]}
    research = SimpleNamespace(get_run=lambda run_id: run if run_id == "ranked" else None)
    broker = SimpleNamespace(continuous_close_at=lambda instrument_id, at: NOW + timedelta(hours=1))

    def candidate_worker(db):
        ledger = IndiaLiveLedger(db, clock=lambda: now[0], data_retention_permitted=True)
        executor = SimpleNamespace(ledger=ledger, clock=lambda: now[0], broker=broker, settings=settings)
        return IndiaCandidateWatch(executor, research, None, None)

    db = SQLiteDatabase(path)
    try:
        watch = candidate_worker(db)
        first = watch.register("ranked", instrument, 100)
        assert watch.register("ranked", instrument, 100) == first
        with pytest.raises(ValueError, match="different watch"):
            watch.register("ranked", instrument, 101)
        watch.run_once()
        assert watch.rows()[0]["status"] == "WATCHING"
    finally:
        db.close()
    db = SQLiteDatabase(path)
    try:
        restarted = candidate_worker(db)
        assert restarted.rows()[0]["status"] == "WATCHING"
        now[0] += timedelta(hours=1)
        restarted.run_once()
        assert restarted.rows()[0]["status"] == "EXPIRED"
        assert not restarted.executor.ledger.approvals()
    finally:
        db.close()


def test_triggered_stop_reprice_is_bounded_and_only_attempted_once(tmp_path):
    from dataclasses import replace

    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    episode = ledger.episode(approval["approval_id"])
    order = ledger.exit_orders(episode_id=episode["episode_id"])[0]
    broker.instrument_market_status = lambda instrument: broker.market_status("IN")
    broker.authoritative_order_status = lambda broker_id: BrokerOrderStatus(
        broker_id, order["client_order_id"], OrderStatus.ACCEPTED, 2, 0, None, broker_state="OPEN")
    attempts = []
    broker.modify_order = lambda order_id, **changes: attempts.append((order_id, changes))
    service = replace(service, settings=replace(service.settings, stop_reprice_max_bps=100))
    broker.quote_value["last_price"] = 900
    assert not service._try_stop_reprice(episode, order)
    assert not attempts
    broker.quote_value["last_price"] = float(order["stop_price"]) - 1
    assert service._try_stop_reprice(episode, order)
    assert not service._try_stop_reprice(episode, order)
    assert attempts == [(order["broker_order_id"], {"limit_price": broker.quote_value["last_price"]})]


def test_india_protective_fill_is_booked_when_nonessential_budget_is_exhausted(tmp_path):
    from stockmarket.core.india_live_monitor import IndiaLiveMonitor

    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    stop = ledger.exit_orders(episode_id=approval["approval_id"])[0]
    broker.position_quantity = 0
    broker.exit_status = BrokerOrderStatus(
        stop["broker_order_id"], stop["client_order_id"], OrderStatus.FILLED, 2, 2, 970.0)
    broker.fill_rows.append({"trade_id": "T-BUDGET-STOP", "order_id": stop["broker_order_id"],
        "quantity": 2, "price": 970.0, "fill_timestamp": "2026-11-26 13:30:02"})
    broker.request_budget_status = lambda: {
        "remaining_nonessential_budget": 0, "remaining_application_budget": 10}

    report = IndiaLiveMonitor(service, clock=lambda: NOW).run_once()
    assert "KITE_NONESSENTIAL_ENTRY_BUDGET_EXHAUSTED" in report["error"]
    assert ledger.control()["entries_paused"]
    assert ledger.episode(approval["approval_id"])["status"] == "CLOSED"
    assert any(row["trade_id"] == "T-BUDGET-STOP" for row in ledger.fills())
    with pytest.raises(IndiaLiveExecutionBlocked, match="KITE_NONESSENTIAL_ENTRY_BUDGET_EXHAUSTED"):
        service.submit_approved_entry(approval["approval_id"])


def test_unconfirmed_target_cancel_stays_pending_when_open_update_repeats(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    broker.quote_value["last_price"] = 1060
    original_cancel = broker.cancel_order
    broker.cancel_order = lambda broker_id: None if broker_id == "B-3" else original_cancel(broker_id)

    outcome = service.coordinate_target_exit(approval["approval_id"])
    assert outcome["reason"] == "TARGET_CANCEL_NOT_CONFIRMED"
    before = len(broker.submissions)
    service.refresh_protective_exits()
    target = next(row for row in ledger.exit_orders() if row["role"] == "TARGET")
    assert target["status"] == "CANCEL_PENDING"
    assert ledger.exit_coordination(approval["approval_id"])["state"] == "ESCALATED"
    assert len(broker.submissions) == before


def test_target_timeout_restores_only_remaining_quantity_after_partial_fill(tmp_path):
    ledger, broker, service, approval = setup(tmp_path)
    now = [NOW]
    service = replace(service, clock=lambda: now[0],
                      settings=replace(service.settings, target_timeout_seconds=10))
    sent = service.submit_approved_entry(approval["approval_id"])
    service.refresh_order(sent["order"]["client_order_id"])
    broker.quote_value["last_price"] = 1060
    target = service.coordinate_target_exit(approval["approval_id"])
    assert target["status"] == "ACTIVE"
    target_id = target["broker_order_id"]
    broker.target_status = BrokerOrderStatus(
        target_id, target["client_order_id"], OrderStatus.PARTIALLY_FILLED, 2, 1, 1050.0)
    broker.position_quantity = 1
    broker.fill_rows.append({"trade_id": "T-PARTIAL-TARGET", "order_id": target_id, "quantity": 1,
                            "price": 1050.0, "fill_timestamp": NOW.isoformat()})
    original_cancel = broker.cancel_order
    cancellations = []

    def cancel(order_id):
        if order_id == target_id:
            cancellations.append(order_id)
            broker.target_status = BrokerOrderStatus(
                target_id, target["client_order_id"], OrderStatus.CANCELLED, 2, 1, 1050.0)
        else:
            original_cancel(order_id)

    broker.cancel_order = cancel
    now[0] += timedelta(seconds=11)
    service.refresh_protective_exits()
    service.refresh_protective_exits()
    service.refresh_protective_exits()
    assert cancellations == [target_id]
    assert ledger.episode(approval["approval_id"])["remaining_quantity"] == 1
    restored = [row for row in ledger.exit_orders(episode_id=approval["approval_id"])
                if row["role"] == "PROTECTIVE_STOP" and row["status"] in {"ACCEPTED", "ACTIVE"}]
    assert len(restored) == 1 and restored[0]["quantity"] == 1
