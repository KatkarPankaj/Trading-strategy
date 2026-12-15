"""Restart recovery: restore persisted state, reconcile with the broker, and halt new entries on any doubt."""

from __future__ import annotations

import json
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import isclose
from typing import Any, Callable, Iterable, Mapping

from .brokers import BrokerAdapter, BrokerError
from .models import Instrument, OrderSide, OrderStatus, OrderType
from .order_management import ManagedOrder, OrderEvent, OrderManager
from .portfolio import PortfolioManager
from .resilience import RetryPolicy, call_with_retry
from .trading_gate import TradingGate

GATE_CODE = "RECONCILIATION_FAILED"


class RecoveryError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Discrepancy:
    id: str  # stable, so an operator can acknowledge a specific finding
    kind: str
    subject: str
    local: str
    broker: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    checked_at: datetime
    discrepancies: tuple[Discrepancy, ...] = ()
    orders_restored: int = 0
    actions: tuple[str, ...] = field(default=())

    @property
    def clean(self) -> bool:
        return not self.discrepancies


# ---- loading persisted state ----
def order_from_row(row: Mapping[str, Any]) -> ManagedOrder:
    return ManagedOrder(
        client_order_id=row["client_order_id"], broker_order_id=row["broker_order_id"],
        instrument_id=row["instrument_id"], symbol=row["symbol"], side=OrderSide(
            row["side"]),
        quantity=row["quantity"], order_type=OrderType(row["order_type"]),
        limit_price=row["limit_price"], stop_price=row["stop_price"],
        timestamp=datetime.fromisoformat(row["timestamp"]), strategy=row["strategy"],
        signal_id=_uuid(row["signal_id"]), risk_decision_id=_uuid(row["risk_decision_id"]),
        status=OrderStatus(row["status"]), filled_quantity=row["filled_quantity"],
        average_fill_price=row["average_fill_price"], error=row["error"],
        trade_intent=row.get("trade_intent"))


def _uuid(value: str | None) -> Any:
    from uuid import UUID
    return UUID(value) if value else None


def event_from_row(row: Mapping[str, Any]) -> OrderEvent:
    return OrderEvent(datetime.fromisoformat(row["timestamp"]),
                      OrderStatus(row["from_status"]
                                  ) if row["from_status"] else None,
                      OrderStatus(row["to_status"]), row["detail"],
                      row.get("fill_quantity"), row.get("fill_price"))


def rebuild_portfolio(
    store: Any,
    instruments: Mapping[str, Instrument],
    base_currency: str,
    starting_cash: float,
    fx_rates: Mapping[str, float] | None = None,
    *,
    timezone: str = "UTC",
) -> PortfolioManager:
    """Replay persisted fills in time order onto a fresh portfolio; deterministic for a given history."""
    portfolio = PortfolioManager(base_currency, starting_cash, timezone=timezone)
    for ccy, rate in (fx_rates or {}).items():
        portfolio.set_fx_rate(ccy, rate)
    for row in store.fills.iter_all():
        instrument = instruments.get(row["instrument_id"])
        if instrument is None:
            raise RecoveryError(
                f"fill references unknown instrument {row['instrument_id']}")
        portfolio.apply_fill(instrument, OrderSide(row["side"]), row["quantity"], row["price"],
                             datetime.fromisoformat(row["timestamp"]), fee=row["fee"],
                             slippage=row["slippage"],
                             client_order_id=row.get("client_order_id"),
                             fill_sequence=row.get("fill_sequence"))
    return portfolio


# ---- reconciliation ----
def reconcile_positions(portfolio: PortfolioManager, broker: BrokerAdapter) -> list[Discrepancy]:
    local = {p.instrument_id: p for p in portfolio.positions().values()}
    remote = {p.instrument_id: p for p in broker.positions()}
    out = []
    for iid in sorted(set(local) | set(remote)):
        a, b = local.get(iid), remote.get(iid)
        if a is None:
            out.append(Discrepancy(f"POSITION:{iid}:UNEXPECTED_AT_BROKER", "UNEXPECTED_POSITION", iid,
                                   "none", f"{b.side.value} {b.quantity}"))
        elif b is None:
            out.append(Discrepancy(f"POSITION:{iid}:MISSING_AT_BROKER", "MISSING_POSITION", iid,
                                   f"{a.side.value} {a.quantity}", "none"))
        elif (a.side, a.quantity) != (b.side, b.quantity):
            out.append(Discrepancy(f"POSITION:{iid}:QUANTITY_MISMATCH", "POSITION_MISMATCH", iid,
                                   f"{a.side.value} {a.quantity}", f"{b.side.value} {b.quantity}"))
    return out


def reconcile_orders(
    manager: OrderManager,
    broker: BrokerAdapter,
    *,
    store: Any = None,
) -> tuple[list[Discrepancy], list[str]]:
    discrepancies: list[Discrepancy] = []
    actions: list[str] = []
    try:
        broker_open = {o.client_order_id: o for o in broker.open_orders()}
    except BrokerError as exc:
        return [Discrepancy("ORDERS:BROKER_QUERY_FAILED", "BROKER_ERROR", "open_orders", "", "", str(exc))], actions
    lookup = getattr(broker, "order_status_by_client_id", None)
    orders = (
        manager.orders()
        if callable(lookup) and getattr(broker, "durable_execution", False)
        else manager.open_orders()
    )
    for order in orders:
        cid = order.client_order_id
        if callable(lookup) and getattr(broker, "durable_execution", False):
            try:
                durable = lookup(cid)
            except BrokerError as exc:
                discrepancies.append(Discrepancy(
                    f"ORDER:{cid}:EXECUTOR_QUERY_FAILED",
                    "BROKER_ERROR", cid, order.status.value, "", str(exc)))
                continue
            if durable is None:
                if order.status in {
                    OrderStatus.NEW, OrderStatus.VALIDATED, OrderStatus.SUBMITTED,
                    OrderStatus.FAILED,
                } and order.broker_order_id is None:
                    try:
                        manager.authorize_safe_retry(cid)
                    except Exception as exc:
                        discrepancies.append(Discrepancy(
                            f"ORDER:{cid}:SAFE_RETRY_FAILED",
                            "ORDER_STATE_UNKNOWN", cid, order.status.value,
                            "no durable paper execution", str(exc)))
                        continue
                    submission = store.proposal_submissions.for_order(cid) if store else None
                    if submission is not None:
                        store.proposal_submissions.set_state(
                            submission["proposal_id"], state="RETRYABLE",
                            error="durable paper executor confirms order was not accepted")
                    actions.append(f"{cid}: durable executor confirms safe retry")
                    continue
                if order.is_terminal:
                    continue
                discrepancies.append(Discrepancy(
                    f"ORDER:{cid}:MISSING_FROM_EXECUTOR",
                    "ORDER_MISSING", cid, order.status.value,
                    "not found in durable paper execution state"))
                continue

            fill_rows = store.fills.for_order(cid) if store is not None else []
            fill_quantity = sum(int(row["quantity"]) for row in fill_rows)
            weighted_price = sum(
                float(row["price"]) * int(row["quantity"]) for row in fill_rows)
            if fill_quantity != durable.filled_quantity or (
                fill_quantity > 0
                and (
                    durable.average_fill_price is None
                    or not isclose(
                        weighted_price / fill_quantity,
                        durable.average_fill_price,
                        rel_tol=1e-9,
                        abs_tol=1e-9,
                    )
                )
            ):
                discrepancies.append(Discrepancy(
                    f"ORDER:{cid}:FILL_LEDGER_MISMATCH",
                    "FILL_MISMATCH", cid, str(fill_quantity),
                    str(durable.filled_quantity),
                    "paper executor and durable fill ledger disagree"))
                continue
            try:
                manager.reconcile_execution(
                    cid,
                    broker_order_id=durable.broker_order_id,
                    status=durable.status,
                    filled_quantity=durable.filled_quantity,
                    average_fill_price=durable.average_fill_price,
                    error=durable.error,
                )
            except Exception as exc:
                discrepancies.append(Discrepancy(
                    f"ORDER:{cid}:RECONCILIATION_FAILED",
                    "ORDER_STATE_UNKNOWN", cid, order.status.value,
                    durable.status.value, str(exc)))
                continue
            submission = store.proposal_submissions.for_order(cid) if store else None
            if submission is not None and submission["state"] == "SUBMITTING":
                store.proposal_submissions.set_state(
                    submission["proposal_id"],
                    state=f"ORDER_{durable.status.value}",
                    error=durable.error)
            actions.append(
                f"{cid}: adopted durable paper state {durable.status.value}")
            continue
        if order.is_terminal:
            continue
        if order.status in (OrderStatus.NEW, OrderStatus.VALIDATED):
            manager.mark_failed(
                cid, "interrupted before submission by restart")
            actions.append(f"{cid}: never sent, marked FAILED")
        elif order.broker_order_id is None:
            found = broker_open.get(cid)
            if found is None:
                discrepancies.append(Discrepancy(
                    f"ORDER:{cid}:STATE_UNKNOWN", "ORDER_STATE_UNKNOWN", cid, order.status.value,
                    "not found among broker open orders",
                    "may or may not have reached the broker; do not resend until verified"))
            else:
                manager.attach_broker_order(cid, found.broker_order_id)
                manager.sync(cid)
                actions.append(
                    f"{cid}: adopted broker id {found.broker_order_id}")
        else:
            try:
                manager.sync(cid)
            except BrokerError as exc:
                discrepancies.append(Discrepancy(
                    f"ORDER:{cid}:MISSING_AT_BROKER", "ORDER_MISSING", cid, order.status.value,
                    "unknown to broker", str(exc)))
    return discrepancies, actions


class RecoveryManager:
    def __init__(
        self,
        *,
        store: Any,
        order_manager: OrderManager,
        portfolio: PortfolioManager,
        broker: BrokerAdapter,
        gate: TradingGate,
        logger: Any = None,
        alerts: Any = None,
        retry: RetryPolicy = RetryPolicy(),
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] | None = None,
        execution_boundary: Callable[[], Any] = nullcontext,
    ) -> None:
        self._store, self._orders, self._portfolio = store, order_manager, portfolio
        self._broker, self._gate, self._log, self._alerts = broker, gate, logger, alerts
        self._retry, self._sleep = retry, sleep
        self._clock = clock or _now
        self._execution_boundary = execution_boundary
        self._replay_complete = False
        self._clean_reconciliation = False

    @property
    def execution_ready(self) -> bool:
        return self._replay_complete and self._clean_reconciliation

    def recover(self) -> ReconciliationReport:
        """Startup sequence: load state, connect, reconcile, and halt new entries unless clean."""
        self._gate.halt(GATE_CODE, "recovery in progress; no new entries until reconciliation completes")
        self._replay_complete = False
        self._clean_reconciliation = False
        blocked = self._active_execution_report(0)
        if blocked is not None:
            self._conclude(blocked, "STARTUP_RECONCILIATION")
            return blocked
        try:
            restored = self._restore_orders()
            self._replay_complete = True
        except Exception as exc:
            self._gate.halt(GATE_CODE, f"order replay incomplete: {type(exc).__name__}")
            raise RecoveryError("order replay incomplete; entries remain halted") from exc
        try:
            call_with_retry(self._broker.connect, self._retry,
                            retry_on=(ConnectionError, TimeoutError, BrokerError), sleep=self._sleep)
        except Exception as exc:
            report = ReconciliationReport(
                self._clock(), (Discrepancy("BROKER:UNREACHABLE",
                                     "BROKER_UNREACHABLE", "broker", "", "", str(exc)),),
                restored)
            self._conclude(report, "STARTUP_RECONCILIATION")
            return report
        report = self._reconcile(restored)
        self._conclude(report, "STARTUP_RECONCILIATION")
        return report

    def reconcile(self) -> ReconciliationReport:
        with self._execution_boundary():
            self._clean_reconciliation = False
            report = self._reconcile(0)
            self._clean_reconciliation = report.clean
            return report

    def reconcile_interrupted_paper_execution(self) -> ReconciliationReport:
        """Recover under the paper execution lock, including a deferred startup replay."""
        with self._execution_boundary():
            if not self._replay_complete:
                return self._active_execution_report(0) or self.recover()
            return self.reconcile()

    def resume(self, operator: str, note: str, acknowledged: Iterable[str] = ()) -> ReconciliationReport:
        """Explicit recovery: re-check, and clear the halt only if every remaining discrepancy is acknowledged."""
        if not operator.strip() or not note.strip():
            raise RecoveryError(
                "operator and note are required to resume trading")
        if not self._replay_complete:
            raise RecoveryError("history replay incomplete; complete recovery before resuming")
        report = self.reconcile()
        acknowledged = set(acknowledged)
        outstanding = [
            d.id for d in report.discrepancies if d.id not in acknowledged]
        if outstanding:
            raise RecoveryError(
                f"unacknowledged discrepancies: {', '.join(outstanding)}")
        self._gate.clear(GATE_CODE)
        self._store.audit.append(operator, "RECOVERY_RESUMED", "system", "recovery", {
            "note": note, "acknowledged": sorted(acknowledged),
            "remaining": [d.id for d in report.discrepancies]})
        if self._log:
            self._log.warning("trading resumed after recovery",
                              operator=operator, note=note)
        return report

    # ---- internals ----
    def _restore_orders(self) -> int:
        count = 0
        for row in self._store.orders.iter_all():
            order = order_from_row(row)
            events = tuple(event_from_row(e)
                           for e in self._store.orders.events(order.client_order_id))
            self._orders.restore(order, events)
            count += 1
        return count

    def _reconcile(self, restored: int) -> ReconciliationReport:
        if not self._replay_complete:
            return ReconciliationReport(self._clock(), (Discrepancy(
                "HISTORY:INCOMPLETE", "HISTORY_REPLAY_INCOMPLETE", "history",
                "incomplete", "", "complete validated replay before reconciliation"),), restored)
        blocked = self._active_execution_report(restored)
        if blocked is not None:
            return blocked
        durable_fills = {
            (row["client_order_id"], row["fill_sequence"], row["instrument_id"], row["side"],
             row["quantity"], row["price"], row["fee"], row["slippage"], row["currency"],
             row["realized_pnl"], datetime.fromisoformat(row["timestamp"]))
            for row in self._store.fills.execution_state()
        }
        local_fills = {
            (fill.client_order_id, fill.fill_sequence, fill.instrument_id, fill.side.value,
             fill.quantity, fill.price, fill.fee, fill.slippage, fill.currency,
             fill.realized_pnl, fill.timestamp)
            for fill in self._portfolio.fills
        }
        if durable_fills != local_fills:
            return ReconciliationReport(self._clock(), (Discrepancy(
                "HISTORY:FILL_MISMATCH", "FILL_MISMATCH", "history", "", "",
                "durable and in-memory fills differ; restart and replay before recovery"),), restored)
        try:
            order_issues, actions = reconcile_orders(
                self._orders, self._broker, store=self._store)
            actions.extend(self._reconcile_submission_claims())
            actions.extend(
                f"paper cycle {run['run_id']} is {run['status']} at "
                f"{run['stage']}; explicit recovery is available"
                for run in self._store.autonomous_paper_cycles.unfinished()
            )
            position_issues = reconcile_positions(
                self._portfolio, self._broker)
        except BrokerError as exc:
            return ReconciliationReport(self._clock(), (Discrepancy(
                "BROKER:QUERY_FAILED", "BROKER_ERROR", "broker", "", "", str(exc)),), restored)
        issues = order_issues + position_issues
        if not issues:
            actions.extend(self._reconcile_terminal_proposals())
            try:
                recovered = self._store.execution_reservations.recover(self._clock())
                actions.extend(f"reconciled execution reservation for {account}" for account in recovered)
                self._gate.clear("EXECUTION_RESERVATION")
            except ValueError as exc:
                issues.append(Discrepancy(
                    "EXECUTION:RESERVED", "EXECUTION_RESERVED", "account", "", "", str(exc)))
        return ReconciliationReport(self._clock(), tuple(issues), restored, tuple(actions))

    def _reconcile_terminal_proposals(self) -> list[str]:
        actions = []
        for match in self._store.proposal_submissions.terminal_order_matches():
            if (match["durable_fill_quantity"] != match["filled_quantity"]
                    or (match["status"] == "FILLED" and not match["filled_quantity"])):
                continue
            proposal_id = match["proposal_id"]
            state = f"ORDER_{match['status']}"
            with self._store.db.transaction():
                if match["state"] != state:
                    self._store.proposal_submissions.set_state(proposal_id, state=state, error=match["error"])
                logged = any(
                    row["action"] == "PAPER_PROPOSAL_TERMINAL_RECONCILED"
                    and json.loads(row["payload"])["state"] == state
                    for row in self._store.audit.entries(proposal_id))
                if not logged:
                    self._store.audit.append("recovery", "PAPER_PROPOSAL_TERMINAL_RECONCILED",
                                             "proposal", proposal_id, {
                                                 "state": state, "previous_state": match["state"],
                                                 "client_order_id": match["client_order_id"],
                                                 "durable_fill_quantity": match["durable_fill_quantity"],
                                             })
                    actions.append(f"{proposal_id}: verified terminal proposal as {state}")
        return actions

    def _active_execution_report(self, restored: int) -> ReconciliationReport | None:
        try:
            self._store.execution_reservations.assert_recovery_allowed(self._clock())
        except ValueError as exc:
            return ReconciliationReport(self._clock(), (Discrepancy(
                "EXECUTION:RESERVED", "EXECUTION_RESERVED", "account", "", "", str(exc)),), restored)
        return None

    def _reconcile_submission_claims(self) -> list[str]:
        actions: list[str] = []
        for claim in self._store.proposal_submissions.incomplete():
            client_order_id = claim["client_order_id"]
            execution = self._store.paper_execution.get_by_client_order_id(
                client_order_id)
            order_row = self._store.orders.get(client_order_id)
            if execution is not None:
                state = f"ORDER_{execution['status']}"
                error = execution.get("error")
            elif order_row is None:
                state = "RETRYABLE"
                error = "no order or paper execution was persisted"
            else:
                try:
                    order = self._orders.get(client_order_id)
                except Exception:
                    continue
                if order.status is OrderStatus.NEW:
                    state = "RETRYABLE"
                    error = "recovery proved no paper execution exists"
                elif order.is_terminal:
                    state = f"ORDER_{order.status.value}"
                    error = order.error
                else:
                    continue
            self._store.proposal_submissions.set_state(
                claim["proposal_id"], state=state, error=error)
            actions.append(
                f"{client_order_id}: reconciled proposal claim as {state}")
        return actions

    def _conclude(self, report: ReconciliationReport, action: str) -> None:
        self._clean_reconciliation = report.clean
        ids = [d.id for d in report.discrepancies]
        if report.clean:
            self._gate.clear(GATE_CODE)
        else:
            self._gate.halt(
                GATE_CODE, f"{len(ids)} discrepancy(ies): {', '.join(ids)[:300]}")
        self._store.audit.append("recovery", action, "system", "startup", {
            "clean": report.clean, "orders_restored": report.orders_restored,
            "discrepancies": [_asdict(d) for d in report.discrepancies],
            "actions": list(report.actions)})
        if self._log:
            (self._log.info if report.clean else self._log.error)(
                "startup reconciliation " +
                ("clean" if report.clean else "found discrepancies; new entries halted"),
                discrepancies=ids, actions=list(report.actions))
        if not report.clean and self._alerts is not None:
            from .observability import AlertType
            for d in report.discrepancies:
                kind = AlertType.UNEXPECTED_POSITION if d.kind.endswith("POSITION") or d.kind == "POSITION_MISMATCH" \
                    else AlertType.BROKER_DISCONNECTED if d.kind == "BROKER_UNREACHABLE" else AlertType.ORDER_REJECTED
                self._alerts.raise_alert(
                    kind, f"reconciliation: {d.kind} {d.subject}", key=d.id)


def _asdict(d: Discrepancy) -> dict[str, str]:
    return {"id": d.id, "kind": d.kind, "subject": d.subject, "local": d.local,
            "broker": d.broker, "detail": d.detail}


def _now() -> datetime:
    return datetime.now(timezone.utc)
