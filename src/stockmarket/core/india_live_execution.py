"""Gated India LIVE_MANUAL execution coordinator.

This service contains no broker credentials or network client construction. Callers must
inject a broker adapter. Production config remains disabled; tests inject synthetic mocks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import wraps
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
from threading import Event, Lock
from typing import Any, Callable, Mapping, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from .brokers import BrokerAdapter
from .data.kite_broker import KiteAmbiguousSubmission, KiteReconciliationError
from .data.kite_client import KiteConnectError, parse_kite_timestamp
from .data.kite_usage import KiteBudgetExceeded
from .execution import PaperAction, PaperExecutionPolicy, estimate_paper_charges
from .india_charges import stress_cnc_leg
from .india_live import IndiaExecutionMode, IndiaExecutionSettings, IndiaLiveBlocked
from .india_live_ledger import IndiaLiveLedger, IndiaLiveLedgerError
from .markets import MarketRegistry
from .models import OrderSide, OrderStatus, OrderType, TradeIntent
from .order_management import ManagedOrder
from .persistence.database import DatabaseError


class IndiaLiveExecutionBlocked(RuntimeError):
    pass


def _with_managed_protection(method):
    @wraps(method)
    def scoped(self, *args, **kwargs):
        scope = getattr(self.broker, "managed_protection", None)
        try:
            if callable(scope):
                with scope(self._managed_protection_ownership):
                    return method(self, *args, **kwargs)
            return method(self, *args, **kwargs)
        except KiteBudgetExceeded as exc:
            if "KITE_REQUEST_BUDGET_EXHAUSTED" in str(exc):
                raise IndiaLiveExecutionBlocked("KITE_PROTECTION_TOTAL_CAPACITY_EXHAUSTED") from exc
            raise
    return scoped


def _exclusive_exit_episode(method):
    @wraps(method)
    def coordinated(self, episode_id, *args, **kwargs):
        with self._exit_owner_lock:
            if episode_id in self._active_exit_episodes:
                raise IndiaLiveExecutionBlocked("EXIT_COORDINATION_ALREADY_OWNED")
            self._active_exit_episodes.add(episode_id)
        try:
            return method(self, episode_id, *args, **kwargs)
        finally:
            with self._exit_owner_lock:
                self._active_exit_episodes.remove(episode_id)
    return coordinated


class ChargeResolver(Protocol):
    def __call__(self, trade: Mapping[str, Any]) -> float: ...


class EntryChargeEstimator(Protocol):
    def __call__(self, quantity: int, price: float) -> float: ...


def estimate_india_pilot_leg(quantity: int, price: float) -> float:
    """Conservative cash-delivery risk estimate for either side, including a sale fee buffer."""
    turnover = quantity * price
    policy = PaperExecutionPolicy(stamp_rate=0.00015, stt_rate=0.001)
    base = estimate_paper_charges(PaperAction.SELL, turnover, policy)
    return math.ceil((base + turnover * policy.stamp_rate + 25.0) * 100) / 100


@dataclass(frozen=True, slots=True)
class IndiaLiveExecutionService:
    settings: IndiaExecutionSettings
    ledger: IndiaLiveLedger
    broker: BrokerAdapter
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    max_quote_age: timedelta = timedelta(seconds=30)
    max_reconciliation_age: timedelta = timedelta(seconds=30)
    max_monitor_age: timedelta = timedelta(hours=8)
    charge_resolver: ChargeResolver | None = None
    entry_charge_estimator: EntryChargeEstimator | None = None
    markets: MarketRegistry | None = None
    _exit_owner_lock: Any = field(default_factory=Lock, init=False, compare=False, repr=False)
    _active_exit_episodes: set[str] = field(default_factory=set, init=False, compare=False, repr=False)
    _monitor_io_unavailable: Any = field(default_factory=Event, init=False, compare=False, repr=False)
    use_settlement_charges: bool = False
    estimated_slippage_bps: float = 0.0
    settlement_tariff_confirmed: bool = False

    def _estimate_leg(self, quantity: int, price: float, *, sell: bool) -> float:
        if self.use_settlement_charges:
            return stress_cnc_leg(quantity, price, sell=sell)
        if self.entry_charge_estimator is None:
            raise IndiaLiveExecutionBlocked("ENTRY_CHARGE_ESTIMATOR_NOT_CONFIGURED")
        return self.entry_charge_estimator(quantity, price)

    def queue_approved_strategy_proposal(self, *, run_id: str, candidate_id: str,
                                        proposal: Mapping[str, Any]) -> dict[str, Any]:
        """Apply live pilot checks and turn a strategy/risk proposal into a bound approval."""
        self._require_entry_capacity()
        if self.use_settlement_charges and not self.settlement_tariff_confirmed:
            raise IndiaLiveExecutionBlocked("ZERODHA_RESIDENT_RETAIL_TARIFF_UNCONFIRMED")
        if self.settings.mode is not IndiaExecutionMode.LIVE_MANUAL:
            raise IndiaLiveExecutionBlocked("INDIA_EXECUTION_MODE_NOT_LIVE_MANUAL")
        if not self.settings.live_trading_enabled:
            raise IndiaLiveExecutionBlocked("LIVE_TRADING_ENABLED_IS_FALSE")
        if self.settings.live_auto_enabled:
            raise IndiaLiveExecutionBlocked("LIVE_AUTO_MUST_REMAIN_DISABLED")
        if not self.broker.is_connected:
            raise IndiaLiveExecutionBlocked("KITE_ADAPTER_DISCONNECTED")
        stream_check = getattr(self.broker, "require_stream_healthy", None)
        if callable(stream_check):
            try:
                stream_check(str(proposal["instrument_id"]))
            except Exception:
                raise IndiaLiveExecutionBlocked("KITE_STREAM_UNHEALTHY") from None
        intent = str(proposal.get("intent", ""))
        if intent in {"SHORT_SELL", "SELL"} or proposal.get("side") == "SELL":
            raise IndiaLiveExecutionBlocked("SHORT_RESEARCH_ONLY_NOT_EXECUTABLE_IN_PILOT")
        if intent != "BUY" or not str(proposal.get("instrument_id", "")).startswith("XNSE:"):
            raise IndiaLiveExecutionBlocked("PROPOSAL_NOT_NSE_LONG_EQUITY")
        if self.ledger.control()["entries_paused"]:
            raise IndiaLiveExecutionBlocked("INDIA_LIVE_ENTRIES_PAUSED")
        now = self._now()
        self._require_recent_reconciliation(now)
        session = self._entry_session(str(proposal["instrument_id"]))
        if not session.is_open:
            raise IndiaLiveExecutionBlocked("INDIA_EXCHANGE_SESSION_CLOSED")
        quote = self.broker.quote(str(proposal["instrument_id"]))
        current_price = self._finite_positive(quote.get("last_price"), "LIVE_QUOTE_INVALID")
        quote_time = self._quote_time(quote)
        age = now - quote_time.astimezone(timezone.utc)
        if age < timedelta(0) or age > self.max_quote_age:
            raise IndiaLiveExecutionBlocked("LIVE_QUOTE_STALE")
        quantity = proposal.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise IndiaLiveExecutionBlocked("PROPOSAL_QUANTITY_INVALID")
        entry = self._finite_positive(proposal.get("entry_price"), "PROPOSAL_ENTRY_INVALID")
        stop = self._finite_positive(proposal.get("stop_price"), "PROPOSAL_STOP_INVALID")
        target = self._finite_positive(proposal.get("target_price"), "PROPOSAL_TARGET_INVALID")
        if not stop < entry < target or current_price > entry:
            raise IndiaLiveExecutionBlocked("PROPOSAL_PRICE_OR_PROTECTION_INVALID")
        account = self.broker.account()
        if account.base_currency != "INR" or "INR" not in account.cash:
            raise IndiaLiveExecutionBlocked("LIVE_INR_CASH_UNAVAILABLE")
        usage = self.ledger.pilot_usage()
        if usage.get("charges_pending_fills", 0):
            raise IndiaLiveExecutionBlocked("CHARGES_UNCONFIRMED_OR_UNESTIMATED_RISK_BLOCK")
        risk_state = self._account_risk_state(account)
        if self.entry_charge_estimator is None:
            raise IndiaLiveExecutionBlocked("ENTRY_CHARGE_ESTIMATOR_NOT_CONFIGURED")
        requested_quantity = quantity
        max_budget = min(self.settings.pilot_limits.max_position_value_inr,
            self.settings.pilot_limits.max_simultaneous_exposure_inr
                - risk_state["committed_exposure_inr"],
            float(account.cash["INR"]) - self.settings.pilot_limits.minimum_capital_reserve_inr)
        quantity = min(quantity, int(max(0.0, max_budget) // entry))
        entry_charges = 0.0
        while quantity > 0:
            estimated = self._estimate_leg(quantity, entry, sell=False)
            if isinstance(estimated, bool) or not isinstance(estimated, (int, float)) \
                    or not math.isfinite(float(estimated)) or estimated < 0:
                raise IndiaLiveExecutionBlocked("ENTRY_CHARGE_ESTIMATE_INVALID")
            entry_charges = float(estimated)
            if quantity * entry + entry_charges + \
                    self.settings.pilot_limits.minimum_capital_reserve_inr <= float(account.cash["INR"]):
                break
            quantity -= 1
        if quantity < 1:
            raise IndiaLiveExecutionBlocked("NO_QUANTITY_WITHIN_AVAILABLE_RISK_BUDGET")
        value = quantity * entry
        exit_charges_value = self._estimate_leg(quantity, target, sell=True)
        if isinstance(exit_charges_value, bool) or not isinstance(exit_charges_value, (int, float)) \
                or not math.isfinite(float(exit_charges_value)) or exit_charges_value < 0:
            raise IndiaLiveExecutionBlocked("EXIT_CHARGE_ESTIMATE_INVALID")
        exit_charges = float(exit_charges_value)
        charges = entry_charges + exit_charges
        unrealized_loss, estimated_exit_charges = self._open_daily_risk_costs()
        try:
            self.settings.pilot_limits.validate_entry(
                value_inr=value, available_funds_inr=float(account.cash["INR"]),
                open_positions=risk_state["total_position_slots"], trades_today=int(usage["trades_today"]),
                daily_realized_loss_inr=float(usage["daily_realized_loss_inr"]),
                cumulative_pilot_loss_inr=float(usage["cumulative_pilot_loss_inr"]),
                currently_allocated_capital_inr=risk_state["position_exposure_inr"],
                pending_entry_exposure_inr=risk_state["pending_entry_exposure_inr"],
                daily_unrealized_loss_inr=unrealized_loss,
                daily_charges_inr=float(usage["daily_charges_inr"])
                    + estimated_exit_charges + charges,
                upfront_estimated_charges_inr=entry_charges)
        except IndiaLiveBlocked as exc:
            raise IndiaLiveExecutionBlocked(str(exc)) from None
        slippage = (entry + target) * quantity * self.estimated_slippage_bps / 10_000
        expected_net_profit = (target - entry) * quantity - float(charges) - slippage
        if expected_net_profit <= 0:
            raise IndiaLiveExecutionBlocked("EXPECTED_NET_PROFIT_AFTER_CHARGES_NOT_POSITIVE")
        expected_risk = (entry - stop) * quantity + float(charges) + slippage
        order_type = str(proposal.get("order_type", ""))
        trigger_price = None
        if order_type == "STOP":
            # Preserve the strategy trigger with a price-capped stop-limit. Equality means
            # a gap does not silently buy above the strategy's approved entry.
            order_type, trigger_price = "STOP_LIMIT", entry
        elif order_type != "LIMIT":
            raise IndiaLiveExecutionBlocked("PROPOSAL_ORDER_TYPE_UNSUPPORTED")
        expiry = now + timedelta(minutes=5)
        risk = {
            "status": "APPROVED", "source": "LIVE_INDIA_PILOT_LIMITS",
            "strategy_risk_decision_id": str(proposal.get("risk_decision_id", "")),
            "quote_timestamp": quote_time.isoformat(), "entry_price": entry,
            "stop_loss": stop, "target": target,
            "estimated_charges": float(charges), "entry_charges_estimate": float(entry_charges),
            "estimated_slippage_inr": slippage,
            "exit_charges_estimate": float(exit_charges), "charges_estimate": True,
            "strategy_requested_quantity": requested_quantity,
            "quantity_sized_to_budget": quantity,
            "expected_net_profit_inr": expected_net_profit,
            "estimated_risk_reward_after_charges": expected_net_profit / expected_risk,
            "account_currency": account.base_currency,
            "available_funds_inr": float(account.cash["INR"]),
        }
        return self.ledger.create_approval(
            candidate_id=f"{run_id}:{candidate_id}",
            proposal_id=str(proposal["proposal_id"]),
            instrument_id=str(proposal["instrument_id"]), symbol=str(proposal["symbol"]),
            quantity=quantity, order_type=order_type, limit_price=entry,
            stop_price=trigger_price, strategy_version=str(proposal["strategy_version"]),
            risk_snapshot=risk, expires_at=expiry,
            max_position_value_inr=self.settings.pilot_limits.max_position_value_inr,
            capital_allocation_inr=self.settings.pilot_limits.capital_allocation_inr,
            max_simultaneous_exposure_inr=self.settings.pilot_limits.max_simultaneous_exposure_inr,
            max_concurrent_positions=self.settings.pilot_limits.max_concurrent_positions,
            currently_allocated_capital_inr=risk_state["position_exposure_inr"],
            open_positions=risk_state["open_positions"])

    def _managed_protection_ownership(self) -> tuple[set[str], set[str], bool]:
        episodes = self.ledger.episodes(status="OPEN")
        episode_ids = {row["episode_id"] for row in episodes}
        approval_ids = {row["approval_id"] for row in episodes}
        symbols = {f"NSE:{row['symbol']}" for row in episodes}
        entry_rows = self.ledger.orders(limit=1000)
        exit_rows = self.ledger.exit_orders()
        orders = {str(row["broker_order_id"]) for row in entry_rows
                  if row["broker_order_id"] and (row["status"] in {
                      "SUBMITTING", "OUTCOME_UNKNOWN", "ACCEPTED", "PARTIALLY_FILLED", "CANCEL_PENDING"}
                      or row["status"] == "FILLED" and row["approval_id"] in approval_ids)}
        orders.update(str(row["broker_order_id"]) for row in exit_rows
                      if row["broker_order_id"] and row["episode_id"] in episode_ids)
        uncertain = any(row["status"] in {"SUBMITTING", "OUTCOME_UNKNOWN"}
                        for row in (*entry_rows, *exit_rows))
        return orders, symbols, uncertain

    def _require_entry_capacity(self) -> None:
        reader = getattr(self.broker, "request_budget_status", None)
        if callable(reader) and reader().get("remaining_nonessential_budget") == 0:
            raise IndiaLiveExecutionBlocked("KITE_NONESSENTIAL_ENTRY_BUDGET_EXHAUSTED")

    def _require_same_session_ownership(self, episode: Mapping[str, Any]) -> None:
        if self.execution_environment != "PRODUCTION":
            return
        exchange_zone = ZoneInfo("Asia/Kolkata")
        opened = self._quote_time({"timestamp": episode["opened_at"]})
        if opened.astimezone(exchange_zone).date() != self._now().astimezone(exchange_zone).date():
            raise IndiaLiveExecutionBlocked("PRIOR_SESSION_OWNERSHIP_REQUIRES_OPERATOR_RECONCILIATION")

    def _resolve_prior_day_entry(self, row: Mapping[str, Any]) -> None:
        """Resolve a DAY entry only with a terminal history record and known fills."""
        client_id = row["client_order_id"]
        event = "PRIOR_DAY_ENTRY_HISTORY_UNVERIFIED"
        if self.ledger.has_monitor_event(action=event, episode_id=client_id):
            return
        authoritative = getattr(self.broker, "authoritative_order_status", self.broker.order_status)
        try:
            status = authoritative(row["broker_order_id"])
            if status.status in {OrderStatus.CANCELLED, OrderStatus.REJECTED} \
                    and status.filled_quantity == row["filled_quantity"]:
                self.refresh_order(client_id, status=status)
                return
        except KiteBudgetExceeded:
            raise
        except Exception:
            pass
        self.ledger.pause_entries(actor="system:india-monitor", note=event)
        self.ledger.record_monitor_event(action=event, episode_id=client_id,
            details={"broker_order_id": row["broker_order_id"], "requires_operator_reconciliation": True})

    def _is_prior_day_entry(self, row: Mapping[str, Any]) -> bool:
        if self.execution_environment != "PRODUCTION":
            return False
        exchange_zone = ZoneInfo("Asia/Kolkata")
        submitted = self._quote_time({"timestamp": row["submitted_at"] or row["updated_at"]})
        return submitted.astimezone(exchange_zone).date() < self._now().astimezone(exchange_zone).date()

    def _entry_session(self, instrument_id: str):
        reader = getattr(self.broker, "instrument_market_status", None)
        session = reader(instrument_id) if callable(reader) else self.broker.market_status("IN")
        if self.execution_environment == "PRODUCTION" and session.is_open:
            close = self.broker.continuous_close_at(instrument_id, session.as_of)
            if not self.settings.eod_exit_minutes or close is None:
                raise IndiaLiveExecutionBlocked("SAME_DAY_FLATTEN_POLICY_UNVERIFIED")
            lead = timedelta(minutes=self.settings.eod_exit_minutes + 5)
            if close - session.as_of <= lead:
                raise IndiaLiveExecutionBlocked("ENTRY_CUTOFF_BEFORE_FLATTEN_WINDOW")
        return session

    def _account_risk_state(self, account: Any, *,
                            exclude_approval_id: str | None = None) -> dict[str, Any]:
        """Count managed positions plus broker-pending and approval-reserved entries."""
        if account.base_currency != "INR" or "INR" not in account.cash:
            raise IndiaLiveExecutionBlocked("LIVE_INR_CASH_UNAVAILABLE")
        position_values: dict[str, float] = {}
        for row in (*tuple(self.broker.positions()),
                    *tuple(getattr(self.broker, "holdings", lambda: ())())):
            if row.side.value != "LONG" or row.currency != "INR":
                raise IndiaLiveExecutionBlocked("LIVE_POSITION_STATE_UNSUPPORTED")
            position_values[row.instrument_id] = max(
                position_values.get(row.instrument_id, 0.0),
                int(row.quantity) * float(row.average_entry_price))
        position_exposure = sum(position_values.values())
        episodes = self.ledger.episodes(status="OPEN")
        open_episode_ids = {row["approval_id"] for row in episodes}
        local_orders = self.ledger.orders(limit=1000)
        by_broker_id = {str(row["broker_order_id"]): row for row in local_orders
                        if row["broker_order_id"]}
        broker_open = tuple(self.broker.open_orders())
        broker_open_ids = {str(row.broker_order_id) for row in broker_open}
        local_active = {str(row["broker_order_id"]) for row in local_orders
            if row["broker_order_id"] and row["status"] in {
                "ACCEPTED", "PARTIALLY_FILLED", "CANCEL_PENDING"}}
        local_exit_active = {str(row["broker_order_id"])
            for row in self.ledger.exit_orders() if row["broker_order_id"]
            and row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED",
                                   "TRIGGERED_UNFILLED", "CANCEL_PENDING"}}
        all_local_active = local_active | local_exit_active
        if broker_open_ids != all_local_active:
            raise IndiaLiveExecutionBlocked("LIVE_OPEN_ORDER_EXPOSURE_REQUIRES_RECONCILIATION")
        unresolved = [row for row in local_orders if row["status"] in {
            "SUBMITTING", "OUTCOME_UNKNOWN"}]
        if unresolved:
            raise IndiaLiveExecutionBlocked("PENDING_ENTRY_ORDER_OUTCOME_UNRESOLVED")
        pending_exposure = 0.0
        pending_slots: set[str] = set()
        for broker_order_id in broker_open_ids & local_active:
            order = by_broker_id[broker_order_id]
            remaining = max(0, int(order["requested_quantity"]) - int(order["filled_quantity"]))
            if not remaining:
                continue
            approval = self.ledger.get_approval(order["approval_id"])
            pending_exposure += remaining * float(approval["limit_price"])
            if order["approval_id"] not in open_episode_ids:
                pending_slots.add(order["approval_id"])
        reserved_approvals = [row for status in ("PENDING", "APPROVED")
            for row in self.ledger.approvals(status=status, limit=500)
            if row["approval_id"] != exclude_approval_id
            and datetime.fromisoformat(row["expires_at"]).astimezone(timezone.utc) > self._now()
            and not any(order["approval_id"] == row["approval_id"] for order in local_orders)]
        pending_exposure += sum(int(row["quantity"]) * float(row["limit_price"])
                                for row in reserved_approvals)
        pending_slots.update(row["approval_id"] for row in reserved_approvals)
        return {"position_exposure_inr": position_exposure,
                "pending_entry_exposure_inr": pending_exposure,
                "committed_exposure_inr": position_exposure + pending_exposure,
                "open_positions": len(episodes),
                "pending_positions": len(pending_slots),
                "total_position_slots": len(episodes) + len(pending_slots)}

    def _open_daily_risk_costs(self) -> tuple[float, float]:
        """Return conservative open-position losses and estimated exit charges."""
        unrealized_loss = estimated_exit_charges = 0.0
        for episode in self.ledger.episodes(status="OPEN"):
            quote = self.broker.quote(episode["instrument_id"])
            age = self._now() - self._quote_time(quote).astimezone(timezone.utc)
            if age < timedelta(0) or age > self.max_quote_age:
                raise IndiaLiveExecutionBlocked("RISK_MARK_TO_MARKET_QUOTE_STALE")
            price = self._finite_positive(quote.get("last_price"), "RISK_MARK_TO_MARKET_PRICE_INVALID")
            pnl = (price - float(episode["average_entry_price"])) \
                * int(episode["remaining_quantity"])
            unrealized_loss += max(0.0, -pnl)
            if self.entry_charge_estimator is None:
                raise IndiaLiveExecutionBlocked("OPEN_POSITION_EXIT_CHARGE_ESTIMATE_UNAVAILABLE")
            estimated_exit_charges += self._estimate_leg(int(episode["remaining_quantity"]), price, sell=True)
        return unrealized_loss, estimated_exit_charges

    def _entry_risk_snapshot(self) -> tuple:
        """Capture the durable inputs whose changes invalidate broker-side risk reads."""
        orders = self.ledger.orders(limit=1000)
        exits = self.ledger.exit_orders()
        def state(rows):
            return sorted((row["client_order_id"], row["status"], row["broker_order_id"] or "",
                           row["filled_quantity"]) for row in rows)
        approvals = sorted((row["approval_id"], row["status"]) for status in ("PENDING", "APPROVED")
                           for row in self.ledger.approvals(status=status, limit=500))
        episodes = sorted((row["episode_id"], row["remaining_quantity"], row["average_entry_price"])
                          for row in self.ledger.episodes(status="OPEN"))
        return state(orders), state(exits), approvals, episodes

    def submit_approved_entry(self, approval_id: str) -> dict[str, Any]:
        """Revalidate a human-approved long entry, persist intent, submit once."""
        self._require_entry_capacity()
        if self.use_settlement_charges and not self.settlement_tariff_confirmed:
            raise IndiaLiveExecutionBlocked("ZERODHA_RESIDENT_RETAIL_TARIFF_UNCONFIRMED")
        self._require_live_manual()
        control = self.ledger.control()
        if control["entries_paused"]:
            raise IndiaLiveExecutionBlocked("INDIA_LIVE_ENTRIES_PAUSED")
        self._require_monitor_healthy(self._now())
        approval = self.ledger.get_approval(approval_id)
        stream_check = getattr(self.broker, "require_stream_healthy", None)
        if callable(stream_check):
            try:
                stream_check(approval["instrument_id"])
            except Exception:
                raise IndiaLiveExecutionBlocked("KITE_STREAM_UNHEALTHY") from None
        if approval["status"] != "APPROVED":
            raise IndiaLiveExecutionBlocked("APPROVAL_NOT_APPROVED")
        existing_order = next((row for row in self.ledger.orders(limit=1000)
                               if row["approval_id"] == approval_id), None)
        if existing_order:
            return {"order": existing_order, "submitted": False,
                    "reason": "DUPLICATE_OR_RECOVERY_REQUIRED"}
        now = self._now()
        if datetime.fromisoformat(approval["expires_at"]).astimezone(timezone.utc) <= now:
            raise IndiaLiveExecutionBlocked("APPROVAL_EXPIRED")
        reconciliation = self.reconcile_account_state()
        if reconciliation["status"] != "MATCHED":
            raise IndiaLiveExecutionBlocked("LIVE_BROKER_LEDGER_RECONCILIATION_FAILED")
        self._require_recent_reconciliation(now)
        session = self._entry_session(approval["instrument_id"])
        try:
            self.settings.require_live_entry(user_approved=True, reconciliation_ok=True,
                market_open=session.is_open, instrument_verified=approval["instrument_id"].startswith("XNSE:"))
        except IndiaLiveBlocked as exc:
            raise IndiaLiveExecutionBlocked(str(exc)) from None

        # Quote access is live-only here. It is never routed to PAPER or an AI provider.
        quote = self.broker.quote(approval["instrument_id"])
        price = self._finite_positive(quote.get("last_price"), "LIVE_QUOTE_INVALID")
        quote_time = self._quote_time(quote)
        age = now - quote_time.astimezone(timezone.utc)
        if age < timedelta(0) or age > self.max_quote_age:
            raise IndiaLiveExecutionBlocked("LIVE_QUOTE_STALE")
        limit_price = self._finite_positive(approval["limit_price"], "APPROVAL_PRICE_INVALID")
        if price > limit_price:
            raise IndiaLiveExecutionBlocked("LIVE_PRICE_ABOVE_APPROVED_BUY_LIMIT")
        self._validate_bound_plan(approval, limit_price, now)

        expected_risk_state = self._entry_risk_snapshot()
        account = self.broker.account()
        if account.base_currency != "INR":
            raise IndiaLiveExecutionBlocked("LIVE_ACCOUNT_CURRENCY_NOT_INR")
        funds = account.cash.get("INR")
        if funds is None:
            raise IndiaLiveExecutionBlocked("LIVE_INR_CASH_UNAVAILABLE")
        risk_state = self._account_risk_state(account, exclude_approval_id=approval_id)
        unrealized_loss, estimated_exit_charges = self._open_daily_risk_costs()
        with self.ledger.entry_admission():
            if self.ledger.control()["entries_paused"]:
                raise IndiaLiveExecutionBlocked("INDIA_LIVE_ENTRIES_PAUSED")
            if self._entry_risk_snapshot() != expected_risk_state:
                raise IndiaLiveExecutionBlocked("LIVE_ENTRY_RISK_CHANGED_REAPPROVAL_REQUIRED")
            now = self._now()
            if not timedelta(0) <= now - quote_time.astimezone(timezone.utc) <= self.max_quote_age:
                raise IndiaLiveExecutionBlocked("LIVE_QUOTE_STALE")
            if now >= datetime.fromisoformat(approval["expires_at"]):
                raise IndiaLiveExecutionBlocked("LIVE_APPROVAL_EXPIRED")
            usage = self.ledger.pilot_usage()
            if usage.get("charges_pending_fills", 0):
                raise IndiaLiveExecutionBlocked("CHARGES_UNCONFIRMED_OR_UNESTIMATED_RISK_BLOCK")
            try:
                self.settings.pilot_limits.validate_entry(
                    value_inr=approval["quantity"] * limit_price,
                    available_funds_inr=float(funds),
                    open_positions=risk_state["total_position_slots"],
                    trades_today=int(usage["trades_today"]),
                    daily_realized_loss_inr=float(usage["daily_realized_loss_inr"]),
                    cumulative_pilot_loss_inr=float(usage["cumulative_pilot_loss_inr"]),
                    currently_allocated_capital_inr=risk_state["position_exposure_inr"],
                    pending_entry_exposure_inr=risk_state["pending_entry_exposure_inr"],
                    daily_unrealized_loss_inr=unrealized_loss,
                    daily_charges_inr=float(usage["daily_charges_inr"])
                        + estimated_exit_charges
                        + float(approval["risk_snapshot"].get("estimated_charges", 0.0)),
                    upfront_estimated_charges_inr=float(
                        approval["risk_snapshot"].get("entry_charges_estimate", 0.0)))
            except IndiaLiveBlocked as exc:
                raise IndiaLiveExecutionBlocked(str(exc)) from None

            order_row, created = self.ledger.begin_order_submission(approval_id)
        if not created:
            # SUBMITTING and OUTCOME_UNKNOWN are intentionally never retried. A separate
            # reconciliation action must discover the broker order first.
            return {"order": order_row, "submitted": False, "reason": "DUPLICATE_OR_RECOVERY_REQUIRED"}
        client_order_id = order_row["client_order_id"]
        order = ManagedOrder(
            client_order_id=client_order_id, broker_order_id=None,
            instrument_id=approval["instrument_id"], symbol=approval["symbol"],
            side=OrderSide.BUY, quantity=int(approval["quantity"]),
            order_type=OrderType[approval["order_type"]], limit_price=limit_price,
            stop_price=approval["stop_price"], timestamp=now, strategy="india-live-manual",
            signal_id=None, risk_decision_id=None, status=OrderStatus.VALIDATED,
            trade_intent=TradeIntent.BUY)
        try:
            broker_id = self.broker.submit_order(order)
        except KiteBudgetExceeded:
            raise
        except KiteAmbiguousSubmission:
            saved = self.ledger.update_live_order(client_order_id, status="OUTCOME_UNKNOWN",
                                                  error_code="SUBMISSION_OUTCOME_UNKNOWN")
            return {"order": saved, "submitted": False, "reason": "RECONCILIATION_REQUIRED"}
        except Exception as exc:
            code = "BROKER_REJECTED" if "reject" in type(exc).__name__.casefold() else "SUBMISSION_FAILED"
            saved = self.ledger.update_live_order(client_order_id,
                status="REJECTED" if code == "BROKER_REJECTED" else "OUTCOME_UNKNOWN",
                error_code=code)
            return {"order": saved, "submitted": False, "reason": code}
        saved = self.ledger.update_live_order(client_order_id, status="ACCEPTED",
                                               broker_order_id=str(broker_id))
        return {"order": saved, "submitted": True,
                "execution_environment": self.execution_environment,
                "quote_timestamp": quote_time.isoformat()}

    @_with_managed_protection
    def refresh_order(self, client_order_id: str, *, status=None) -> dict[str, Any]:
        """Poll broker state and persist normalized synthetic/actual fills idempotently."""
        rows = self.ledger.orders(limit=1000)
        row = next((item for item in rows if item["client_order_id"] == client_order_id), None)
        if row is None:
            raise KeyError(client_order_id)
        if not row["broker_order_id"]:
            raise IndiaLiveExecutionBlocked("BROKER_ORDER_ID_UNKNOWN_RECONCILIATION_REQUIRED")
        status = status or self.broker.order_status(row["broker_order_id"])
        trades_method = getattr(self.broker, "trades", None)
        trades = tuple(trades_method()) if callable(trades_method) and status.filled_quantity else ()
        booked_quantity = 0
        for trade in trades:
            if str(trade.get("order_id")) != str(row["broker_order_id"]):
                continue
            filled_at = self._quote_time({"timestamp": trade.get("fill_timestamp")
                                         or trade.get("exchange_timestamp")})
            if "charges" in trade:
                charges = float(trade["charges"])
                charges_status = "ACTUAL"
            elif self.charge_resolver is not None:
                charges = float(self.charge_resolver(trade))
                charges_status = "ESTIMATED"
            elif self.entry_charge_estimator is not None:
                charges = self._estimate_leg(
                    int(trade["quantity"]), float(trade.get("price", trade.get("average_price"))), sell=False)
                charges_status = "ESTIMATED"
            else:
                charges = 0.0
                charges_status = "PENDING"
            self.ledger.record_live_fill(
                trade_id=str(trade["trade_id"]), broker_order_id=str(row["broker_order_id"]),
                instrument_id=row["instrument_id"], quantity=int(trade["quantity"]),
                price=float(trade.get("price", trade.get("average_price"))),
                charges=charges, filled_at=filled_at, charges_status=charges_status)
            approval = self.ledger.get_approval(row["approval_id"])
            self.ledger.record_entry_episode_fill(
                approval_id=approval["approval_id"], trade_id=str(trade["trade_id"]),
                quantity=int(trade["quantity"]),
                price=float(trade.get("price", trade.get("average_price"))),
                charges=charges, charges_status=charges_status, filled_at=filled_at)
            booked_quantity += int(trade["quantity"])
            self._place_fill_protection(approval, str(trade["trade_id"]),
                                        int(trade["quantity"]))
        if booked_quantity < status.filled_quantity:
            raise IndiaLiveExecutionBlocked("ENTRY_FILL_DETAILS_NOT_YET_AVAILABLE")
        state = status.status.value
        mapped = ("CANCEL_PENDING" if row["status"] == "CANCEL_PENDING" and
                  status.status in {OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED} else state)
        return self.ledger.update_live_order(client_order_id, status=mapped,
            filled_quantity=status.filled_quantity,
            average_fill_price=status.average_fill_price,
            error_code="BROKER_REJECTED" if state == "REJECTED" else None)

    def _place_fill_protection(self, approval: Mapping[str, Any], trade_id: str,
                               quantity: int, *, settled_recovery: bool = False) -> dict[str, Any]:
        """Place a native sell stop-limit for each distinct entry fill, never overselling.

        Per-fill orders avoid cancel/resize races when an entry is partially filled. Any
        uncertain submission is persisted and must be reconciled; it is never retried.
        """
        self._require_live_manual()
        episode_id = str(approval["approval_id"])
        client_id = "in-stop-" + sha256(f"{episode_id}:{trade_id}".encode()).hexdigest()[:20]
        existing = next((row for row in self.ledger.exit_orders(episode_id=episode_id)
                         if row["client_order_id"] == client_id), None)
        if existing is not None:
            return existing
        episode = self.ledger.episode(episode_id)
        if not settled_recovery:
            self._require_same_session_ownership(episode)
        if episode["remaining_quantity"] < quantity:
            raise IndiaLiveExecutionBlocked("PROTECTIVE_QUANTITY_EXCEEDS_OPEN_POSITION")
        if not settled_recovery and callable(getattr(self.broker, "managed_protection", None)):
            self.broker.managed_sellable_quantity(approval["instrument_id"], int(episode["remaining_quantity"]))
        tick_reader = getattr(self.broker, "tick_size", None)
        if not callable(tick_reader):
            raise IndiaLiveExecutionBlocked("VERIFIED_INSTRUMENT_TICK_UNAVAILABLE")
        tick = self._finite_positive(tick_reader(approval["instrument_id"]),
                                     "VERIFIED_INSTRUMENT_TICK_INVALID")
        stop = self._finite_positive(episode["stop_loss"], "PROTECTIVE_STOP_INVALID")
        limit = round(stop - tick, 8)
        if limit <= 0:
            raise IndiaLiveExecutionBlocked("PROTECTIVE_STOP_LIMIT_INVALID")
        record, created = self.ledger.begin_exit_order(
            client_order_id=client_id, episode_id=episode_id,
            role="PROTECTIVE_STOP", quantity=quantity, stop_price=stop, limit_price=limit)
        if not created:
            return record
        order = ManagedOrder(
            client_order_id=client_id, broker_order_id=None,
            instrument_id=approval["instrument_id"], symbol=approval["symbol"],
            side=OrderSide.SELL, quantity=quantity, order_type=OrderType.STOP_LIMIT,
            limit_price=limit, stop_price=stop, timestamp=self._now(),
            strategy="india-live-protective-stop", signal_id=None, risk_decision_id=None,
            status=OrderStatus.VALIDATED, trade_intent=TradeIntent.SELL_TO_CLOSE)
        try:
            broker_id = self.broker.submit_order(order)
        except KiteBudgetExceeded:
            raise
        except KiteAmbiguousSubmission:
            return self.ledger.update_exit_order(
                client_id, status="OUTCOME_UNKNOWN", error_code="SUBMISSION_OUTCOME_UNKNOWN")
        except Exception:
            return self.ledger.update_exit_order(
                client_id, status="FAILED", error_code="PROTECTIVE_SUBMISSION_FAILED")
        return self.ledger.update_exit_order(client_id, status="ACCEPTED",
                                             broker_order_id=str(broker_id))

    @_with_managed_protection
    @_exclusive_exit_episode
    def restore_prior_session_protection(self, episode_id: str, *, actor: str, note: str) -> dict[str, Any]:
        self._require_live_manual()
        if self.execution_environment != "PRODUCTION" or not self.ledger.control()["entries_paused"]:
            raise IndiaLiveExecutionBlocked("PRIOR_SESSION_PROTECTION_REQUIRES_PAUSED_KITE_EXECUTION")
        review = self.ledger.prior_session_exposure_review(episode_id)
        episode = self.ledger.episode(episode_id)
        quantity = int(episode["remaining_quantity"])
        instrument = episode["instrument_id"]
        account = getattr(self.broker, "user_id", "")
        if (not review or not account or review.get("broker_account_sha256") != sha256(account.encode()).hexdigest()
                or quantity <= 0 or quantity != review["remaining_quantity"]):
            raise IndiaLiveExecutionBlocked("PRIOR_SESSION_OWNERSHIP_OR_ACCOUNT_EVIDENCE_UNVERIFIED")
        review_key = f"prior-session:{review['event_id']}"
        attempt = "in-stop-" + sha256(f"{episode_id}:{review_key}".encode()).hexdigest()[:20]
        exits = self.ledger.exit_orders(episode_id=episode_id)
        if any(row["client_order_id"] == attempt for row in exits):
            raise IndiaLiveExecutionBlocked("PRIOR_SESSION_PROTECTION_ATTEMPT_ALREADY_RECORDED")
        entry = next((row for row in self.ledger.orders(limit=1000)
                      if row["approval_id"] == episode["approval_id"]), None)
        if not entry or entry["broker_order_id"] != review["broker_order_id"] or entry["filled_quantity"] <= 0:
            raise IndiaLiveExecutionBlocked("PRIOR_SESSION_ENTRY_NOT_RECONCILED")
        if self.broker.open_orders():
            raise IndiaLiveExecutionBlocked("PRIOR_SESSION_COMPETING_BROKER_ORDERS_UNVERIFIED")
        venue = ZoneInfo("Asia/Kolkata")
        today = self._now().astimezone(venue).date()
        if any(self._quote_time({"timestamp": fill.get("fill_timestamp") or fill.get("exchange_timestamp")})
               .astimezone(venue).date() >= today for fill in self.broker.trades()):
            raise IndiaLiveExecutionBlocked("PRIOR_SESSION_CURRENT_TRADES_REQUIRE_MANUAL_REVIEW")
        awaiting_terminal = [row for row in (entry, *exits)
                            if row["status"] not in {"CLOSED", "FILLED", "CANCELLED", "REJECTED"}]
        terminal = []
        archived = {row["broker_order_id"]: row for row in review.get("archived_terminal_orders", ())}
        for row in awaiting_terminal:
            if not row["broker_order_id"]:
                raise IndiaLiveExecutionBlocked("PRIOR_SESSION_ORDER_OUTCOME_UNKNOWN")
            tag = "c" + sha256(row["client_order_id"].encode()).hexdigest()[:19]
            try:
                status = self.broker.authoritative_order_status(row["broker_order_id"])
                source = (status.broker_order_id, status.client_order_id, status.status.value, status.filled_quantity)
            except (KiteConnectError, KiteReconciliationError) as exc:
                archive = archived.get(row["broker_order_id"])
                if not archive or not (getattr(exc, "status_code", None) == 404 or str(exc) == "KITE_ORDER_HISTORY_INVALID"):
                    raise
                source = (archive["broker_order_id"], archive["broker_tag"], archive["status"], archive["filled_quantity"])
            if (source[0] != row["broker_order_id"] or source[1] != tag
                    or source[2] not in {"CANCELLED", "REJECTED"} or source[3] != row["filled_quantity"]):
                raise IndiaLiveExecutionBlocked("PRIOR_SESSION_TERMINAL_ORDER_EVIDENCE_UNVERIFIED")
            terminal.append((row, source[2]))
        self.broker.verify_settled_cnc_sellable(instrument, quantity)
        quote = self.broker.quote(instrument)
        age = self._now() - self._quote_time(quote).astimezone(timezone.utc)
        if (not timedelta(0) <= age <= self.max_quote_age
                or not self.broker.instrument_market_status(instrument).is_open
                or float(quote["last_price"]) <= float(episode["stop_loss"])):
            raise IndiaLiveExecutionBlocked("PRIOR_SESSION_PROTECTION_QUOTE_OR_SESSION_UNSAFE")
        with self.ledger.entry_admission():
            if not self.ledger.control()["entries_paused"] or self.ledger.episode(episode_id) != episode:
                raise IndiaLiveExecutionBlocked("PRIOR_SESSION_EXPOSURE_CHANGED_DURING_REVIEW")
            for row, status in terminal:
                update = self.ledger.update_live_order if row is entry else self.ledger.update_exit_order
                update(row["client_order_id"], status=status, filled_quantity=row["filled_quantity"])
            self.ledger.record_monitor_event(action="PRIOR_SESSION_PROTECTION_AUTHORIZED", episode_id=episode_id,
                details={"operator": actor, "note": note, "review_id": review["event_id"], "quantity": quantity})
        approval = self.ledger.get_approval(episode["approval_id"])
        order = self._place_fill_protection(approval, review_key, quantity,
                                            settled_recovery=True)
        return {"order": order, "entries_paused": True,
                "status": "PROTECTION_SUBMITTED" if order["status"] == "ACCEPTED" else "OPERATOR_RECOVERY_REQUIRED"}

    @_with_managed_protection
    def refresh_protective_exits(self, *, monitor_status=None) -> dict[str, int]:
        """Reconcile persisted stop/target/time/emergency exits and account fills."""
        trades_method = getattr(self.broker, "trades", None)
        if not callable(trades_method):
            raise IndiaLiveExecutionBlocked("BROKER_TRADE_HISTORY_UNAVAILABLE")
        refreshed = fills_recorded = unresolved = 0
        exit_rows = self.ledger.exit_orders()
        all_trades = None
        for row in exit_rows:
            if row["status"] in {"CLOSED", "CANCELLED", "REJECTED", "FAILED"}:
                continue
            if not row["broker_order_id"]:
                if row["status"] in {"SUBMITTING", "OUTCOME_UNKNOWN"}:
                    unresolved += 1
                continue
            broker_id = str(row["broker_order_id"])
            previously_booked = self.ledger.booked_exit_quantity(broker_id)
            if row["status"] == "FILLED" and previously_booked >= row["quantity"]:
                continue
            status = (monitor_status or self.broker.order_status)(broker_id)
            target_due = row["role"] == "TARGET" and self._target_timeout_due(row)
            cancellation_needs_history = (row["status"] == "CANCEL_PENDING"
                and self._now() - datetime.fromisoformat(row["updated_at"]) >= timedelta(seconds=15))
            if status is None and (target_due or cancellation_needs_history):
                status = getattr(self.broker, "authoritative_order_status",
                                 self.broker.order_status)(broker_id)
            if status is None:
                continue
            broker_state = (status.broker_state or "").upper()
            if status.status is OrderStatus.CANCEL_PENDING:
                mapped = "CANCEL_PENDING"
            elif status.status is OrderStatus.PARTIALLY_FILLED:
                mapped = "PARTIALLY_FILLED"
            elif status.status is OrderStatus.FILLED:
                mapped = "FILLED"
            elif broker_state == "TRIGGER PENDING" and row["role"] == "PROTECTIVE_STOP":
                mapped = "ACTIVE"
            elif broker_state == "OPEN" and status.filled_quantity == 0 \
                    and row["role"] == "PROTECTIVE_STOP":
                mapped = "TRIGGERED_UNFILLED"
            else:
                mapped = status.status.value
            if row["status"] == "CANCEL_PENDING" and mapped in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED"}:
                mapped = "CANCEL_PENDING"
            if status.filled_quantity > previously_booked and all_trades is None:
                all_trades = tuple(trades_method())
            episode = self.ledger.episode(row["episode_id"])
            booked_quantity = 0
            for trade in all_trades or ():
                if str(trade.get("order_id", "")) != str(row["broker_order_id"]):
                    continue
                filled_at = self._quote_time({"timestamp": trade.get("fill_timestamp")
                                             or trade.get("exchange_timestamp")})
                if "charges" in trade:
                    charges, charge_state = float(trade["charges"]), "ACTUAL"
                elif self.charge_resolver is not None:
                    charges, charge_state = float(self.charge_resolver(trade)), "ESTIMATED"
                elif self.entry_charge_estimator is not None:
                    charges, charge_state = self._estimate_leg(
                        int(trade["quantity"]),
                        float(trade.get("price", trade.get("average_price"))), sell=True), "ESTIMATED"
                else:
                    charges, charge_state = 0.0, "PENDING"
                booked_quantity += int(trade["quantity"])
                trade_id = str(trade["trade_id"])
                inserted = self.ledger.record_live_fill(
                    trade_id=trade_id, broker_order_id=str(row["broker_order_id"]),
                    instrument_id=episode["instrument_id"], quantity=int(trade["quantity"]),
                    price=float(trade.get("price", trade.get("average_price"))),
                    charges=charges, filled_at=filled_at, charges_status=charge_state)
                before = episode["remaining_quantity"]
                episode = self.ledger.record_exit_episode_fill(
                    episode_id=row["episode_id"], trade_id=trade_id,
                    quantity=int(trade["quantity"]),
                    price=float(trade.get("price", trade.get("average_price"))),
                    charges=charges, charges_status=charge_state,
                    exit_reason=row["role"], filled_at=filled_at)
                coordination = self.ledger.exit_coordination(row["episode_id"])
                if row["role"] == "PROTECTIVE_STOP":
                    if coordination is None or coordination["state"] in {
                            "COMPLETED", "CANCELLED", "CLOSED"}:
                        if episode["status"] == "OPEN":
                            owner = "stop:" + trade_id[:140]
                            _, _ = self.ledger.acquire_exit_coordination(
                                episode_id=row["episode_id"], owner_token=owner,
                                reason="STOP_LOSS", quantity=min(int(trade["quantity"]),
                                    int(episode["remaining_quantity"])))
                            coordination = self.ledger.exit_coordination(row["episode_id"])
                    if coordination:
                        next_state = "CLOSED" if episode["status"] == "CLOSED" else "ESCALATED"
                        self.ledger.update_exit_coordination(row["episode_id"],
                            owner_token=coordination["owner_token"], state=next_state,
                            detail="protective stop fill reconciled; remaining exposure requires monitoring")
                elif coordination and episode["status"] == "CLOSED":
                    self.ledger.update_exit_coordination(row["episode_id"],
                        owner_token=coordination["owner_token"], state="CLOSED",
                        detail=f"position closed via {row['role']}")
                if inserted and episode["remaining_quantity"] < before:
                    fills_recorded += 1
            if max(booked_quantity, previously_booked) < status.filled_quantity:
                raise IndiaLiveExecutionBlocked("EXIT_FILL_DETAILS_NOT_YET_AVAILABLE")
            persisted = self.ledger.update_exit_order(row["client_order_id"], status=mapped,
                filled_quantity=status.filled_quantity)
            if persisted["status"] != mapped:
                continue
            if episode["status"] == "CLOSED":
                self.ledger.update_exit_order(row["client_order_id"], status="CLOSED",
                    filled_quantity=status.filled_quantity)
                coordination = self.ledger.exit_coordination(row["episode_id"])
                if coordination and coordination["state"] not in {"CLOSED", "CANCELLED"}:
                    self.ledger.update_exit_coordination(row["episode_id"],
                        owner_token=coordination["owner_token"], state="CLOSED",
                        detail=f"position closed via {row['role']}")
            elif row["role"] != "PROTECTIVE_STOP":
                coordination = self.ledger.exit_coordination(row["episode_id"])
                if coordination:
                    if status.status in {OrderStatus.REJECTED, OrderStatus.CANCELLED}:
                        # The stop may already have been canceled for this exit. Restore
                        # protection for the remaining managed quantity before escalating.
                        if episode["status"] == "OPEN":
                            approval = self.ledger.get_approval(episode["approval_id"])
                            self._place_fill_protection(approval,
                                f"exit-recovery:{row['client_order_id']}:{episode['remaining_quantity']}",
                                int(episode["remaining_quantity"]))
                        self.ledger.update_exit_coordination(row["episode_id"],
                            owner_token=coordination["owner_token"], state="ESCALATED",
                            detail=f"coordinated {row['role']} order {status.status.value}; protective order restoration attempted; operator review required")
                        refreshed += 1
                        continue
                    if target_due and mapped in {"ACCEPTED", "PARTIALLY_FILLED"}:
                        self._cancel_timed_out_target(row, coordination, status.filled_quantity)
                        refreshed += 1
                        continue
                    if coordination["state"] == "CANCELING_EXIT" or mapped == "CANCEL_PENDING":
                        refreshed += 1
                        continue
                    self.ledger.update_exit_coordination(row["episode_id"],
                        owner_token=coordination["owner_token"],
                        state="PARTIAL" if status.status is OrderStatus.PARTIALLY_FILLED else "ACTIVE",
                        detail="coordinated exit remains open")
            if mapped in {"REJECTED", "CANCELLED"} and episode["status"] == "OPEN":
                coordination = self.ledger.exit_coordination(row["episode_id"])
                stop_intentionally_cancelled = row["role"] == "PROTECTIVE_STOP" \
                    and coordination and coordination["state"] in {
                        "CANCELING_PROTECTION", "VERIFYING_POSITION", "SUBMITTING", "ACTIVE", "PARTIAL"}
                if not stop_intentionally_cancelled:
                    approval = self.ledger.get_approval(episode["approval_id"])
                    self._place_fill_protection(approval,
                        f"recovery:{row['client_order_id']}:{episode['remaining_quantity']}",
                        int(episode["remaining_quantity"]))
                    if coordination:
                        self.ledger.update_exit_coordination(row["episode_id"],
                            owner_token=coordination["owner_token"], state="ESCALATED",
                            detail="exit order canceled/rejected; protective stop restored")
            refreshed += 1
        return {"orders_refreshed": refreshed, "fills_recorded": fills_recorded,
                "unresolved_submissions": unresolved}

    @_with_managed_protection
    @_exclusive_exit_episode
    def coordinate_exit(self, episode_id: str, *, reason: str = "TARGET") -> dict[str, Any]:
        """Own and submit one managed exit after confirming protection and sellable quantity.

        Broker adapters must explicitly prove the managed sellable quantity. Unsupported
        or ambiguous account states are escalated without sending a sell order.
        """
        if not self.broker.is_connected:
            raise IndiaLiveExecutionBlocked("KITE_ADAPTER_DISCONNECTED")
        if reason not in {"TARGET", "MAX_HOLD", "END_OF_DAY", "EMERGENCY", "OPERATOR"}:
            raise IndiaLiveExecutionBlocked("EXIT_REASON_UNSUPPORTED")
        if self.settings.mode is not IndiaExecutionMode.LIVE_MANUAL \
                or not self.settings.live_trading_enabled or self.settings.live_auto_enabled:
            raise IndiaLiveExecutionBlocked("INDIA_LIVE_MANUAL_EXIT_DISABLED")
        episode = self.ledger.episode(episode_id)
        if episode["status"] != "OPEN":
            raise IndiaLiveExecutionBlocked("EXIT_POSITION_NOT_OPEN")
        previous_coordination = self.ledger.exit_coordination(episode_id)
        replace_escalated = bool(previous_coordination
                                 and previous_coordination["state"] == "ESCALATED")
        if replace_escalated:
            if self.reconcile_account_state()["status"] != "MATCHED":
                raise IndiaLiveExecutionBlocked("ESCALATED_EXIT_RETRY_REQUIRES_MATCHED_RECONCILIATION")
            prior_exits = self.ledger.exit_orders(episode_id=episode_id)
            if any(row["role"] != "PROTECTIVE_STOP" and row["status"] not in
                   {"CLOSED", "CANCELLED", "REJECTED", "FAILED"} for row in prior_exits):
                raise IndiaLiveExecutionBlocked("ESCALATED_EXIT_RETRY_HAS_UNRESOLVED_BROKER_ORDER")
            covered = sum(max(0, int(row["quantity"]) - int(row["filled_quantity"]))
                          for row in prior_exits if row["role"] == "PROTECTIVE_STOP"
                          and row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED"})
            if covered < int(episode["remaining_quantity"]):
                raise IndiaLiveExecutionBlocked("ESCALATED_EXIT_RETRY_REQUIRES_PROTECTIVE_COVERAGE")
        owner = str(uuid4())
        claim, acquired = self.ledger.acquire_exit_coordination(
            episode_id=episode_id, owner_token=owner, reason=reason,
            quantity=int(episode["remaining_quantity"]),
            replace_escalated=replace_escalated)
        if not acquired:
            raise IndiaLiveExecutionBlocked("EXIT_COORDINATION_ALREADY_OWNED")
        cancelled_protection_quantity = 0
        submission_started = False
        try:
            self._require_same_session_ownership(episode)
            reader = getattr(self.broker, "instrument_market_status", None)
            session = reader(episode["instrument_id"]) if callable(reader) else self.broker.market_status("IN")
            if not session.is_open:
                raise IndiaLiveExecutionBlocked("TARGET_EXIT_SESSION_CLOSED")
            quote = self.broker.quote(episode["instrument_id"])
            quote_at = self._quote_time(quote).astimezone(timezone.utc)
            age = self._now() - quote_at
            if age < timedelta(0) or age > self.max_quote_age:
                raise IndiaLiveExecutionBlocked("TARGET_EXIT_QUOTE_STALE")
            price = self._finite_positive(quote.get("last_price"), "TARGET_EXIT_QUOTE_INVALID")
            if reason == "TARGET" and price < float(episode["target_price"]):
                raise IndiaLiveExecutionBlocked("TARGET_NOT_REACHED")
            if callable(getattr(self.broker, "managed_protection", None)):
                self.broker.managed_sellable_quantity(episode["instrument_id"], int(episode["remaining_quantity"]))
            self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                state="CANCELING_PROTECTION", detail="target reached; canceling protective stops")
            stops = [row for row in self.ledger.exit_orders(episode_id=episode_id)
                     if row["role"] == "PROTECTIVE_STOP"
                     and row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED",
                                            "TRIGGERED_UNFILLED"}]
            if not stops:
                raise IndiaLiveExecutionBlocked("PROTECTIVE_STOP_NOT_ACTIVE")
            for stop in stops:
                if not stop["broker_order_id"]:
                    raise IndiaLiveExecutionBlocked("PROTECTIVE_STOP_ID_UNKNOWN")
                self.ledger.update_exit_order(stop["client_order_id"],
                    status="CANCEL_PENDING", filled_quantity=stop["filled_quantity"])
                self.broker.cancel_order(stop["broker_order_id"])
                state = getattr(self.broker, "authoritative_order_status",
                                self.broker.order_status)(stop["broker_order_id"])
                if state.status is OrderStatus.FILLED or state.filled_quantity > stop["filled_quantity"]:
                    self.ledger.update_exit_order(stop["client_order_id"],
                        status="PARTIALLY_FILLED" if state.status is not OrderStatus.FILLED else "FILLED",
                        filled_quantity=state.filled_quantity)
                    self.refresh_protective_exits()
                    raise IndiaLiveExecutionBlocked("STOP_FILL_RACE_REQUIRES_POSITION_RECHECK")
                if state.status is not OrderStatus.CANCELLED:
                    self.ledger.update_exit_order(stop["client_order_id"],
                        status="CANCEL_PENDING", filled_quantity=state.filled_quantity,
                        error_code="STOP_CANCEL_NOT_CONFIRMED")
                    raise IndiaLiveExecutionBlocked("STOP_CANCEL_NOT_CONFIRMED")
                self.ledger.update_exit_order(stop["client_order_id"], status="CANCELLED",
                    filled_quantity=state.filled_quantity)
                cancelled_protection_quantity += max(
                    0, int(stop["quantity"]) - int(state.filled_quantity))

            self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                state="VERIFYING_POSITION", detail="protective stop cancellation confirmed")
            quantity_reader = getattr(self.broker, "managed_sellable_quantity", None)
            if not callable(quantity_reader):
                raise IndiaLiveExecutionBlocked("BROKER_MANAGED_SELLABLE_QUANTITY_UNAVAILABLE")
            episode = self.ledger.episode(episode_id)
            quantity = int(episode["remaining_quantity"])
            sellable = quantity_reader(episode["instrument_id"], quantity)
            if isinstance(sellable, bool) or not isinstance(sellable, int) or sellable != quantity:
                raise IndiaLiveExecutionBlocked("BROKER_POSITION_QUANTITY_MISMATCH")
            if any(order.instrument_id == episode["instrument_id"]
                   for order in self.broker.open_orders()):
                raise IndiaLiveExecutionBlocked("COMPETING_BROKER_ORDER_REMAINS")
            if self.reconcile_account_state()["status"] != "MATCHED":
                raise IndiaLiveExecutionBlocked("BROKER_STATE_CHANGED_DURING_EXIT_COORDINATION")

            tick_reader = getattr(self.broker, "tick_size", None)
            if not callable(tick_reader):
                raise IndiaLiveExecutionBlocked("VERIFIED_INSTRUMENT_TICK_UNAVAILABLE")
            tick = self._finite_positive(tick_reader(episode["instrument_id"]),
                                         "VERIFIED_INSTRUMENT_TICK_INVALID")
            if reason == "TARGET":
                target_limit = math.ceil(float(episode["target_price"]) / tick - 1e-9) * tick
            else:
                target_limit = math.floor(price / tick + 1e-9) * tick
            client_id = "in-exit-" + sha256(f"{episode_id}:{owner}".encode()).hexdigest()[:20]
            # The ledger only admits coordinated exits after the coordinator enters
            # SUBMITTING. Persist the transition before reserving the unique order intent.
            self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                state="SUBMITTING", detail=f"{reason} limit exit intent persisted")
            _, created = self.ledger.begin_exit_order(client_order_id=client_id,
                episode_id=episode_id, role=reason, quantity=quantity, stop_price=None,
                limit_price=target_limit)
            if not created:
                raise IndiaLiveExecutionBlocked("DUPLICATE_TARGET_EXIT_INTENT")
            self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                state="SUBMITTING", detail=f"{reason} limit exit intent persisted",
                client_order_id=client_id)
            order = ManagedOrder(client_order_id=client_id, broker_order_id=None,
                instrument_id=episode["instrument_id"], symbol=episode["symbol"],
                side=OrderSide.SELL, quantity=quantity, order_type=OrderType.LIMIT,
                limit_price=target_limit, stop_price=None, timestamp=self._now(),
                strategy=f"india-coordinated-{reason.casefold()}-exit", signal_id=None,
                risk_decision_id=None, status=OrderStatus.VALIDATED,
                trade_intent=TradeIntent.SELL_TO_CLOSE)
            submission_started = True
            try:
                broker_id = self.broker.submit_order(order)
            except KiteAmbiguousSubmission:
                self.ledger.update_exit_order(client_id, status="OUTCOME_UNKNOWN",
                                              error_code="SUBMISSION_OUTCOME_UNKNOWN")
                self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                    state="OUTCOME_UNKNOWN", detail="target submit outcome unknown; never retry")
                return {"status": "OUTCOME_UNKNOWN", "client_order_id": client_id}
            self.ledger.update_exit_order(client_id, status="ACCEPTED",
                                          broker_order_id=str(broker_id))
            self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                state="ACTIVE", detail=f"{reason} limit exit accepted",
                client_order_id=client_id)
            broker_state = self.broker.order_status(str(broker_id))
            if broker_state.status is OrderStatus.FILLED:
                self.refresh_protective_exits()
                current_episode = self.ledger.episode(episode_id)
                current_coordination = self.ledger.exit_coordination(episode_id)
                if current_episode["status"] == "CLOSED":
                    return {"status": "COMPLETED", "client_order_id": client_id,
                            "broker_order_id": str(broker_id), "quantity": quantity}
                self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                    state="ESCALATED", detail="broker reports filled but confirmed fill quantity is incomplete")
                return {"status": "ESCALATED", "client_order_id": client_id,
                        "broker_order_id": str(broker_id), "quantity": quantity,
                        "reason": "FILLED_QUANTITY_REQUIRES_RECONCILIATION"}
            if broker_state.status in {OrderStatus.CANCELLED, OrderStatus.REJECTED}:
                self.refresh_protective_exits()
                current_episode = self.ledger.episode(episode_id)
                if current_episode["status"] == "CLOSED":
                    return {"status": "COMPLETED", "client_order_id": client_id,
                            "broker_order_id": str(broker_id), "quantity": quantity}
                return {"status": "ESCALATED", "client_order_id": client_id,
                        "broker_order_id": str(broker_id), "quantity": quantity,
                        "reason": "EXIT_ORDER_NOT_ACCEPTED; protective restoration attempted"}
            if reason == "TARGET" and self.settings.target_timeout_seconds:
                return {"status": "ACTIVE", "client_order_id": client_id,
                        "broker_order_id": str(broker_id), "quantity": quantity,
                        "limit_price": target_limit}
            if broker_state.status is not OrderStatus.FILLED:
                self.ledger.update_exit_order(client_id, status="CANCEL_PENDING",
                    filled_quantity=broker_state.filled_quantity)
                self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                    state="CANCELING_EXIT", detail="limit exit did not immediately fill; cancel before restoring stop")
                self.broker.cancel_order(str(broker_id))
                after_cancel = getattr(self.broker, "authoritative_order_status",
                                       self.broker.order_status)(str(broker_id))
                if after_cancel.status in {OrderStatus.CANCELLED, OrderStatus.REJECTED,
                                            OrderStatus.FILLED}:
                    self.refresh_protective_exits()
                    current_episode = self.ledger.episode(episode_id)
                    current_coordination = self.ledger.exit_coordination(episode_id)
                    if current_episode["status"] == "CLOSED":
                        return {"status": "COMPLETED", "client_order_id": client_id,
                                "broker_order_id": str(broker_id), "quantity": quantity}
                    if current_coordination and current_coordination["state"] != "ESCALATED":
                        self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                            state="ESCALATED",
                            detail="exit cancellation/fill race did not confirm a closed managed episode")
                        current_coordination = self.ledger.exit_coordination(episode_id)
                    return {"status": "ESCALATED", "client_order_id": client_id,
                            "broker_order_id": str(broker_id), "quantity": quantity,
                            "reason": "LIMIT_EXIT_UNFILLED; protective stop restoration attempted",
                            "coordination_state": current_coordination["state"]}
                self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                    state="ESCALATED", detail="target cancellation not confirmed; no competing sell or replacement stop")
                return {"status": "ESCALATED", "client_order_id": client_id,
                        "broker_order_id": str(broker_id), "quantity": quantity,
                        "reason": "TARGET_CANCEL_NOT_CONFIRMED"}
            return {"status": "ACTIVE", "client_order_id": client_id,
                    "broker_order_id": str(broker_id), "quantity": quantity,
                    "limit_price": target_limit}
        except Exception as exc:
            current = self.ledger.exit_coordination(episode_id)
            restored = False
            if cancelled_protection_quantity and not submission_started and current and current["state"] not in {
                    "OUTCOME_UNKNOWN", "ACTIVE", "PARTIAL", "CLOSED"}:
                try:
                    approval = self.ledger.get_approval(episode["approval_id"])
                    current_episode = self.ledger.episode(episode_id)
                    restore_quantity = min(cancelled_protection_quantity,
                                           int(current_episode["remaining_quantity"]))
                    if current_episode["status"] == "OPEN" and restore_quantity:
                        restoration = self._place_fill_protection(
                            approval, f"restore:{owner}", restore_quantity)
                        restored = restoration["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED"}
                except Exception:
                    restored = False
            if current and current["owner_token"] == owner and current["state"] not in {
                    "OUTCOME_UNKNOWN", "CLOSED", "ACTIVE", "PARTIAL"}:
                retryable = (reason == "END_OF_DAY" and not submission_started and restored
                             and (str(exc) == "BROKER_STATE_CHANGED_DURING_EXIT_COORDINATION"
                                  or isinstance(exc, DatabaseError) and str(exc) == "DATABASE_LOCK_TIMEOUT"))
                self.ledger.update_exit_coordination(episode_id, owner_token=owner,
                    state="ESCALATED", detail=f"{type(exc).__name__}: {str(exc)[:350]}"
                    + ("; protective stop restored" if restored else
                       "; protective stop restoration not confirmed"
                       if cancelled_protection_quantity else "")
                    + ("; EOD_PRE_SUBMISSION_REVALIDATION_ALLOWED" if retryable else ""))
            if isinstance(exc, (IndiaLiveExecutionBlocked, KiteBudgetExceeded)):
                raise
            raise IndiaLiveExecutionBlocked("COORDINATED_EXIT_FAILED") from exc

    def coordinate_target_exit(self, episode_id: str, *, reason: str = "TARGET") -> dict[str, Any]:
        """Backward-compatible alias; all exit reasons use the single coordinator."""
        return self.coordinate_exit(episode_id, reason=reason)

    @_with_managed_protection
    def reconcile_unknown_submissions(self) -> dict[str, int]:
        """Recover broker IDs from idempotency tags without resubmitting any order."""
        local = self.ledger.orders(limit=1000)
        unresolved_rows = [row for row in local
                           if row["status"] in {"SUBMITTING", "OUTCOME_UNKNOWN"}]
        if not unresolved_rows:
            return {"recovered": 0, "unresolved": 0, "conflicts": 0}
        all_orders = getattr(self.broker, "all_orders", None)
        if not callable(all_orders):
            raise IndiaLiveExecutionBlocked("BROKER_ORDER_HISTORY_UNAVAILABLE")
        broker_orders = tuple(all_orders())
        recovered = unresolved = conflicts = 0
        for row in unresolved_rows:
            tag = "c" + sha256(row["client_order_id"].encode("utf-8")).hexdigest()[:19]
            matches = [item for item in broker_orders if item.client_order_id == tag]
            if len(matches) > 1:
                self.ledger.update_live_order(row["client_order_id"], status="FAILED",
                                              error_code="DUPLICATE_BROKER_CLIENT_TAG")
                conflicts += 1
            elif not matches:
                unresolved += 1
            else:
                match = matches[0]
                mapped = ("ACCEPTED" if match.filled_quantity or match.status is OrderStatus.CANCEL_PENDING
                          else match.status.value)
                self.ledger.update_live_order(row["client_order_id"],
                    status=mapped, broker_order_id=match.broker_order_id,
                    average_fill_price=match.average_fill_price)
                if match.filled_quantity:
                    self.refresh_order(row["client_order_id"], status=match)
                recovered += 1
        return {"recovered": recovered, "unresolved": unresolved, "conflicts": conflicts}

    @_with_managed_protection
    def cancel_pending_entry_orders(self, *, instruments: set[str] | None = None) -> dict[str, int]:
        """Cancel known pending entry orders as a risk-reducing emergency action."""
        if self.settings.mode is not IndiaExecutionMode.LIVE_MANUAL:
            raise IndiaLiveExecutionBlocked("INDIA_EXECUTION_MODE_NOT_LIVE_MANUAL")
        if not self.broker.is_connected:
            raise IndiaLiveExecutionBlocked("KITE_ADAPTER_DISCONNECTED")
        cancelled = already_done = unresolved = failed = 0
        for row in self.ledger.orders(limit=1000):
            if row["status"] not in {"ACCEPTED", "PARTIALLY_FILLED", "CANCEL_PENDING"}:
                continue
            if instruments is not None and row["instrument_id"] not in instruments:
                continue
            if self._is_prior_day_entry(row):
                unresolved += 1
                continue
            if row["status"] == "CANCEL_PENDING":
                already_done += 1
                continue
            if not row["broker_order_id"]:
                unresolved += 1
                continue
            try:
                state = self.broker.order_status(row["broker_order_id"])
                if state.status in {OrderStatus.FILLED, OrderStatus.CANCELLED,
                                    OrderStatus.REJECTED}:
                    self.refresh_order(row["client_order_id"])
                    already_done += 1
                    continue
                if state.status is OrderStatus.CANCEL_PENDING:
                    self.ledger.update_live_order(row["client_order_id"],
                        status="CANCEL_PENDING", filled_quantity=state.filled_quantity)
                    already_done += 1
                    continue
                self.ledger.update_live_order(row["client_order_id"],
                    status="CANCEL_PENDING", filled_quantity=state.filled_quantity)
                self.broker.cancel_order(row["broker_order_id"])
                cancelled += 1
            except Exception:
                failed += 1
                self.ledger.update_live_order(row["client_order_id"],
                    status="CANCEL_PENDING", error_code="CANCEL_OUTCOME_UNKNOWN")
        return {"cancel_requests": cancelled, "already_done": already_done,
                "unresolved": unresolved, "failed_or_unknown": failed}

    def _require_live_manual(self) -> None:
        if self.settings.mode is not IndiaExecutionMode.LIVE_MANUAL:
            raise IndiaLiveExecutionBlocked("INDIA_EXECUTION_MODE_NOT_LIVE_MANUAL")
        if not self.settings.live_trading_enabled:
            raise IndiaLiveExecutionBlocked("LIVE_TRADING_ENABLED_IS_FALSE")
        if self.settings.live_auto_enabled:
            raise IndiaLiveExecutionBlocked("LIVE_AUTO_MUST_REMAIN_DISABLED_FOR_MANUAL_EXECUTION")
        if self.execution_environment == "UNKNOWN_INJECTED_ADAPTER":
            raise IndiaLiveExecutionBlocked("BROKER_EXECUTION_ENVIRONMENT_UNDECLARED")
        if not self.broker.is_connected:
            raise IndiaLiveExecutionBlocked("KITE_ADAPTER_DISCONNECTED")

    @_with_managed_protection
    def monitor_once(self, *, refresh_entries: bool = True,
                     full_reconciliation: bool = True,
                     protection_only: bool = False, protection_rest: bool = False) -> dict[str, Any]:
        """Check positions and orders independently of AI/research cycle cadence."""
        if not self.broker.is_connected:
            raise IndiaLiveExecutionBlocked("KITE_ADAPTER_DISCONNECTED")
        monitored_status = getattr(self.broker, "monitor_order_status", None)
        def read_status(order_id):
            if callable(monitored_status):
                return monitored_status(order_id, allow_rest=full_reconciliation or protection_rest)
            return self.broker.order_status(order_id)

        refreshed_entries = unresolved_entries = 0
        entry_failure = None
        entry_recovery = {"recovered": 0, "unresolved": 0, "conflicts": 0}
        if refresh_entries:
            try:
                if full_reconciliation or protection_rest or not callable(monitored_status):
                    entry_recovery = self.reconcile_unknown_submissions()
                for row in self.ledger.orders(limit=1000):
                    if row["status"] in {"ACCEPTED", "PARTIALLY_FILLED", "CANCEL_PENDING"} \
                            and row["broker_order_id"]:
                        if self._is_prior_day_entry(row):
                            if full_reconciliation or protection_rest:
                                self._resolve_prior_day_entry(row)
                            continue
                        status = read_status(row["broker_order_id"])
                        if status is not None and (status.status.value != row["status"]
                                or status.filled_quantity != row["filled_quantity"]):
                            self.refresh_order(row["client_order_id"], status=status)
                            refreshed_entries += 1
                    elif row["status"] in {"SUBMITTING", "OUTCOME_UNKNOWN"}:
                        unresolved_entries += 1
            except KiteBudgetExceeded:
                raise
            except Exception as exc:
                entry_failure = exc
        exit_recovery = (self.reconcile_unknown_exit_submissions()
                         if full_reconciliation or protection_rest or not callable(monitored_status)
                         else {"recovered": 0, "unresolved": 0, "conflicts": 0})
        exit_report = self.refresh_protective_exits(monitor_status=read_status)
        if exit_report["unresolved_submissions"]:
            raise IndiaLiveExecutionBlocked("UNKNOWN_PROTECTIVE_SUBMISSION_REQUIRES_RECONCILIATION")
        market = self.broker.market_status("IN")
        if self.execution_environment == "PRODUCTION" and self.settings.eod_exit_minutes > 0:
            cutoff = getattr(self.broker, "continuous_close_at", None)
            now = self._now()
            lead = timedelta(minutes=self.settings.eod_exit_minutes + 5)
            due = set()
            if callable(cutoff):
                for row in self.ledger.orders(limit=1000):
                    if row["status"] in {"ACCEPTED", "PARTIALLY_FILLED"}:
                        close = cutoff(row["instrument_id"], now)
                        if close is None or close - now <= lead:
                            due.add(row["instrument_id"])
            if due:
                self.cancel_pending_entry_orders(instruments=due)
        if full_reconciliation:
            budget_scope = getattr(self.broker, "ordinary_request_budget", None)
            if callable(budget_scope):
                with budget_scope():
                    reconciliation = self.reconcile_account_state()
            else:
                reconciliation = self.reconcile_account_state()
        elif protection_only:
            reconciliation = {"status": "PROTECTION_ONLY"}
        else:
            reconciliation = self.ledger.reconciliation()
            if reconciliation is None:
                raise IndiaLiveExecutionBlocked("FULL_ACCOUNT_RECONCILIATION_NOT_YET_AVAILABLE")
            checked_at = datetime.fromisoformat(reconciliation["checked_at"])
            if checked_at.tzinfo is None or checked_at.utcoffset() is None \
                    or self._now() - checked_at.astimezone(timezone.utc) > self.max_reconciliation_age:
                raise IndiaLiveExecutionBlocked("FULL_ACCOUNT_RECONCILIATION_STALE")
        if reconciliation["status"] not in {"MATCHED", "PROTECTION_ONLY"}:
            raise IndiaLiveExecutionBlocked("LIVE_BROKER_LEDGER_RECONCILIATION_FAILED")
        open_positions = self.ledger.episodes(status="OPEN")
        target_alerts = []
        local_now = self._now().astimezone(ZoneInfo("Asia/Kolkata"))
        protection_failures = []
        for episode in open_positions:
            try:
                orders = self.ledger.exit_orders(episode_id=episode["episode_id"])
                coordination = self.ledger.exit_coordination(episode["episode_id"])
                if coordination and coordination["state"] in {
                        "PREPARING", "CANCELING_PROTECTION", "VERIFYING_POSITION"}:
                    with self._exit_owner_lock:
                        if episode["episode_id"] in self._active_exit_episodes:
                            continue
                    self._recover_interrupted_exit(episode["episode_id"], episode, orders, coordination)
                    coordination = self.ledger.exit_coordination(episode["episode_id"])
                    orders = self.ledger.exit_orders(episode_id=episode["episode_id"])
                triggered = [row for row in orders if row["status"] == "TRIGGERED_UNFILLED"]
                if triggered:
                    if len(triggered) == 1 and self._try_stop_reprice(episode, triggered[0]):
                        continue
                    raise IndiaLiveExecutionBlocked("PROTECTIVE_STOP_TRIGGERED_BUT_UNFILLED")
                active_stops = [row for row in orders if row["role"] == "PROTECTIVE_STOP"
                                and row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED"}]
                covered = sum(max(0, int(row["quantity"]) - int(row["filled_quantity"]))
                              for row in active_stops)
                coordination = self.ledger.exit_coordination(episode["episode_id"])
                active_coordinated_exit = 0
                if coordination and coordination["state"] in {"ACTIVE", "PARTIAL"}:
                    active_coordinated_exit = sum(
                        max(0, int(row["quantity"]) - int(row["filled_quantity"]))
                        for row in orders if row["role"] != "PROTECTIVE_STOP"
                        and row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED"})
                if covered + active_coordinated_exit < int(episode["remaining_quantity"]):
                    raise IndiaLiveExecutionBlocked("OPEN_POSITION_PROTECTION_MISSING")
                eod_revalidate = bool(coordination and coordination["state"] == "ESCALATED"
                    and coordination["detail"].endswith("; EOD_PRE_SUBMISSION_REVALIDATION_ALLOWED")
                    and not self.ledger.has_monitor_event(action="EOD_REVALIDATION_ATTEMPTED",
                                                          episode_id=episode["episode_id"]))
                if coordination and coordination["state"] == "ESCALATED" and not eod_revalidate:
                    raise IndiaLiveExecutionBlocked("EXIT_COORDINATION_ESCALATED")
                reader = getattr(self.broker, "instrument_market_status", None)
                instrument_market = reader(episode["instrument_id"]) if callable(reader) else market
                if self.execution_environment == "PRODUCTION" and (
                        self._quote_time({"timestamp": episode["opened_at"]}).astimezone(
                            ZoneInfo("Asia/Kolkata")).date() != local_now.date()
                        or instrument_market.session == "CONTINUOUS_TRADING_CLOSED"):
                    raise IndiaLiveExecutionBlocked("UNFLATTENED_POSITION_REQUIRES_OPERATOR_RECONCILIATION")
                if instrument_market.is_open:
                    quote = self.broker.quote(episode["instrument_id"])
                    age = self._now() - self._quote_time(quote).astimezone(timezone.utc)
                    if age < timedelta(0) or age > self.max_quote_age:
                        raise IndiaLiveExecutionBlocked("OPEN_POSITION_QUOTE_STALE")
                    current = self._finite_positive(quote.get("last_price"), "LIVE_QUOTE_INVALID")
                    exit_reason = "TARGET" if current >= float(episode["target_price"]) else None
                    if self.settings.max_holding_minutes:
                        opened_at = datetime.fromisoformat(episode["opened_at"])
                        if opened_at.tzinfo is None or opened_at.utcoffset() is None:
                            raise IndiaLiveExecutionBlocked("POSITION_OPEN_TIMESTAMP_INVALID")
                        if self._now() - opened_at.astimezone(timezone.utc) >= timedelta(
                                minutes=self.settings.max_holding_minutes):
                            exit_reason = "MAX_HOLD"
                    if self.settings.eod_exit_minutes:
                        if self.markets is None:
                            raise IndiaLiveExecutionBlocked("REVIEWED_XNSE_CALENDAR_UNAVAILABLE_FOR_EOD")
                        calendar = self.markets.get("IN").calendar_for("XNSE")
                        if not calendar.is_trading_day(local_now.date()):
                            raise IndiaLiveExecutionBlocked("REVIEWED_XNSE_CALENDAR_COVERAGE_REQUIRED")
                        close_at = datetime.combine(local_now.date(),
                            calendar.close_time_on(local_now.date()),
                            tzinfo=ZoneInfo("Asia/Kolkata"))
                        if self.execution_environment == "PRODUCTION":
                            instrument_close = self.broker.continuous_close_at(episode["instrument_id"], local_now)
                            if instrument_close is None:
                                raise IndiaLiveExecutionBlocked("SECURITY_CONTINUOUS_CUTOFF_UNVERIFIED")
                            close_at = min(close_at, instrument_close)
                        remaining = close_at - local_now
                        if timedelta(0) <= remaining <= timedelta(
                                minutes=self.settings.eod_exit_minutes):
                            exit_reason = "END_OF_DAY"
                    if eod_revalidate and exit_reason != "END_OF_DAY":
                        raise IndiaLiveExecutionBlocked("EXIT_COORDINATION_ESCALATED")
                    if exit_reason:
                        coordination = self.ledger.exit_coordination(episode["episode_id"])
                        if not coordination or coordination["state"] not in {"ACTIVE", "PARTIAL"}:
                            try:
                                if eod_revalidate:
                                    self.ledger.record_monitor_event(action="EOD_REVALIDATION_ATTEMPTED",
                                        episode_id=episode["episode_id"], details={"reason": "pre-submit failure"})
                                outcome = self.coordinate_exit(episode["episode_id"],
                                                                     reason=exit_reason)
                                action = f"{exit_reason}_EXIT_COORDINATED"
                                detail = outcome
                            except IndiaLiveExecutionBlocked as exc:
                                action = f"{exit_reason}_EXIT_ESCALATED"
                                detail = {"blocker": str(exc), "last_price": current,
                                          "target_price": episode["target_price"]}
                                coordination = self.ledger.exit_coordination(episode["episode_id"])
                                if not coordination or coordination["state"] != "ESCALATED":
                                    target_alerts.append(episode["episode_id"])
                            if not self.ledger.has_monitor_event(action=action,
                                    episode_id=episode["episode_id"]):
                                self.ledger.record_monitor_event(action=action,
                                    episode_id=episode["episode_id"], details=detail)
                        target_alerts.append(episode["episode_id"])
                refreshed_coord = self.ledger.exit_coordination(episode["episode_id"])
                if refreshed_coord and refreshed_coord["state"] == "ESCALATED":
                    raise IndiaLiveExecutionBlocked("EXIT_COORDINATION_ESCALATED")
                refreshed_orders = self.ledger.exit_orders(episode_id=episode["episode_id"])
                protected_qty = sum(max(0, int(row["quantity"]) - int(row["filled_quantity"]))
                    for row in refreshed_orders if row["role"] == "PROTECTIVE_STOP"
                    and row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED"})
                exiting_qty = 0
                if refreshed_coord and refreshed_coord["state"] in {"ACTIVE", "PARTIAL"}:
                    exiting_qty = sum(max(0, int(row["quantity"]) - int(row["filled_quantity"]))
                        for row in refreshed_orders if row["role"] != "PROTECTIVE_STOP"
                        and row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED"})
                if protected_qty + exiting_qty < int(episode["remaining_quantity"]):
                    raise IndiaLiveExecutionBlocked("OPEN_POSITION_PROTECTION_MISSING")
            except Exception as exc:
                protection_failures.append(exc)
                if not self.ledger.has_monitor_event(action="EPISODE_PROTECTION_FAILED",
                        episode_id=episode["episode_id"]):
                    self.ledger.record_monitor_event(action="EPISODE_PROTECTION_FAILED",
                        episode_id=episode["episode_id"], details={"error": type(exc).__name__})
        if protection_failures:
            raise protection_failures[0]
        # Entry submission independently requires a fresh MATCHED snapshot. The monitor's
        # health describes its own polling/protection coverage, so stale reconciliation
        # cannot disable ongoing stop supervision.
        if entry_failure is not None:
            raise IndiaLiveExecutionBlocked("ENTRY_REFRESH_FAILED_AFTER_PROTECTION_CHECK") from entry_failure
        if unresolved_entries:
            raise IndiaLiveExecutionBlocked("UNKNOWN_ENTRY_SUBMISSION_REQUIRES_RECONCILIATION")
        if entry_recovery["conflicts"] or exit_recovery["conflicts"]:
            raise IndiaLiveExecutionBlocked("DUPLICATE_BROKER_ORDER_TAG_REQUIRES_RECONCILIATION")
        stream_health = getattr(self.broker, "stream_health", None)
        stream = stream_health() if callable(stream_health) else None
        return {"status": "HEALTHY", "checked_at": self._now().isoformat(),
                "open_positions": len(open_positions),
                "entry_orders_refreshed": refreshed_entries,
                "exit_orders_refreshed": exit_report["orders_refreshed"],
                "exit_fills_recorded": exit_report["fills_recorded"],
                "entry_orders_recovered": entry_recovery["recovered"],
                "exit_orders_recovered": exit_recovery["recovered"],
                "target_alerts": target_alerts,
                "reconciliation_status": reconciliation["status"],
                "stream": stream,
                "market_open": bool(market.is_open)}

    def _target_timeout_due(self, order: Mapping[str, Any]) -> bool:
        if not self.settings.target_timeout_seconds or order["status"] == "CANCEL_PENDING":
            return False
        coordination = self.ledger.exit_coordination(order["episode_id"])
        if not coordination or coordination["state"] not in {"ACTIVE", "PARTIAL"}:
            return False
        return self._now() - datetime.fromisoformat(coordination["started_at"]) >= timedelta(
            seconds=self.settings.target_timeout_seconds)

    def _cancel_timed_out_target(self, order: Mapping[str, Any], coordination: Mapping[str, Any],
                                 filled_quantity: int) -> None:
        with self.ledger.entry_admission():
            current = self.ledger.exit_coordination(order["episode_id"])
            if not current or current["owner_token"] != coordination["owner_token"] \
                    or current["state"] not in {"ACTIVE", "PARTIAL"}:
                return
            self.ledger.update_exit_coordination(order["episode_id"],
                owner_token=current["owner_token"], state="CANCELING_EXIT",
                detail="target timeout reached; awaiting authoritative cancellation")
            self.ledger.update_exit_order(order["client_order_id"], status="CANCEL_PENDING",
                                          filled_quantity=filled_quantity)
        self.broker.cancel_order(str(order["broker_order_id"]))

    def _try_stop_reprice(self, episode: Mapping[str, Any], order: Mapping[str, Any]) -> bool:
        """Attempt one explicitly bounded price-only modification of the existing stop."""
        bps = self.settings.stop_reprice_max_bps
        modify = getattr(self.broker, "modify_order", None)
        authoritative = getattr(self.broker, "authoritative_order_status", None)
        instrument_status = getattr(self.broker, "instrument_market_status", None)
        if not bps or not callable(modify) or not callable(authoritative) or not callable(instrument_status):
            return False
        self._require_live_manual()
        self._require_same_session_ownership(episode)
        instrument = episode["instrument_id"]
        broker_id = order["broker_order_id"]
        attempt = order["client_order_id"]
        if (not broker_id or not instrument_status(instrument).is_open
                or self.ledger.has_monitor_event(action="STOP_REPRICE_INTENT", episode_id=attempt)):
            return False
        live_order = authoritative(broker_id)
        if live_order.broker_state != "OPEN" or live_order.filled_quantity != 0:
            return False
        if self.reconcile_account_state()["status"] != "MATCHED":
            return False
        if self.broker.managed_sellable_quantity(instrument, int(episode["remaining_quantity"])) \
                != int(episode["remaining_quantity"]):
            return False
        quote = self.broker.quote(instrument)
        age = self._now() - self._quote_time(quote).astimezone(timezone.utc)
        if not timedelta(0) <= age <= self.max_quote_age:
            return False
        price = self._finite_positive(quote.get("last_price"), "STOP_REPRICE_QUOTE_INVALID")
        tick = self.broker.tick_size(instrument)
        repriced = round(math.floor(price / tick + 1e-9) * tick, 8)
        floor = float(order["stop_price"]) * (1 - bps / 10_000)
        if not floor <= repriced < float(order["limit_price"]):
            return False
        with self.ledger.entry_admission():
            if self.ledger.has_monitor_event(action="STOP_REPRICE_INTENT", episode_id=attempt):
                return False
            self.ledger.record_monitor_event(action="STOP_REPRICE_INTENT", episode_id=attempt,
                details={"episode_id": episode["episode_id"], "limit_price": repriced})
        modify(broker_id, limit_price=repriced)
        return True

    @_exclusive_exit_episode
    def _recover_interrupted_exit(self, episode_id: str, episode: Mapping[str, Any],
                                  orders: list[dict[str, Any]],
                                  coordination: Mapping[str, Any]) -> None:
        """Recover pre-submit coordinator states after restart without repeating a sell."""
        current = self.ledger.exit_coordination(episode_id)
        if current is None or (current["owner_token"], current["state"]) != (
                coordination["owner_token"], coordination["state"]):
            return
        local_active_ids = {row["broker_order_id"] for row in orders
            if row["broker_order_id"] and row["status"] in {
                "ACCEPTED", "ACTIVE", "PARTIALLY_FILLED", "TRIGGERED_UNFILLED",
                "CANCEL_PENDING"}}
        unknown_orders = [order for order in self.broker.open_orders()
            if order.instrument_id == episode["instrument_id"]
            and order.broker_order_id not in local_active_ids]
        if unknown_orders:
            raise IndiaLiveExecutionBlocked("RESTART_EXIT_RECOVERY_FOUND_UNMAPPED_BROKER_ORDER")
        exiting = [row for row in orders if row["role"] != "PROTECTIVE_STOP"
                   and row["status"] not in {"CLOSED", "CANCELLED", "REJECTED", "FAILED"}]
        if exiting:
            raise IndiaLiveExecutionBlocked("RESTART_EXIT_RECOVERY_HAS_UNRESOLVED_EXIT_ORDER")
        remaining = int(episode["remaining_quantity"])
        covered = sum(max(0, int(row["quantity"]) - int(row["filled_quantity"]))
            for row in orders if row["role"] == "PROTECTIVE_STOP"
            and row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED"})
        if covered < remaining:
            approval = self.ledger.get_approval(episode["approval_id"])
            self._place_fill_protection(approval,
                f"restart-recovery:{coordination['owner_token']}:{remaining-covered}",
                remaining - covered)
        self.ledger.update_exit_coordination(episode["episode_id"],
            owner_token=coordination["owner_token"], state="ESCALATED",
            detail=f"recovered interrupted {coordination['state']} state; no exit was retried; protection restoration attempted")

    def reconcile_account_state(self) -> dict[str, Any]:
        """Compare isolated episodes/orders against current broker snapshots.

        Separate Kite holdings and net positions are never summed. If both report the
        same instrument, source attribution is ambiguous and reconciliation fails closed.
        """
        try:
            account = self.broker.account()
            if account.base_currency != "INR" or "INR" not in account.cash \
                    or float(account.cash["INR"]) < 0:
                raise IndiaLiveExecutionBlocked("BROKER_INR_FUNDS_INVALID")
            positions = tuple(self.broker.positions())
            holdings_method = getattr(self.broker, "holdings", None)
            if not callable(holdings_method):
                raise IndiaLiveExecutionBlocked("BROKER_HOLDINGS_UNAVAILABLE")
            holdings = tuple(holdings_method())
            by_source: dict[str, dict[str, int]] = {"positions": {}, "holdings": {}}
            unmanaged: dict[str, int] = {}
            for source, rows in (("positions", positions), ("holdings", holdings)):
                for row in rows:
                    if row.side.value != "LONG" or row.currency != "INR" or row.quantity <= 0:
                        raise IndiaLiveExecutionBlocked("BROKER_POSITION_STATE_UNSUPPORTED")
                    if source == "holdings" and row.instrument_id.startswith("UNMANAGED:NSE:"):
                        if row.instrument_id in unmanaged:
                            raise IndiaLiveExecutionBlocked("BROKER_DUPLICATE_UNMANAGED_HOLDING")
                        unmanaged[row.instrument_id] = int(row.quantity)
                        continue
                    by_source[source][row.instrument_id] = (
                        by_source[source].get(row.instrument_id, 0) + int(row.quantity))
            overlap = set(by_source["positions"]) & set(by_source["holdings"])
            overlap.update(
                instrument_id for instrument_id in by_source["positions"]
                if f"UNMANAGED:NSE:{instrument_id.removeprefix('XNSE:')}" in unmanaged)
            expected: dict[str, int] = {}
            for episode in self.ledger.episodes(status="OPEN"):
                self._require_same_session_ownership(episode)
                expected[episode["instrument_id"]] = expected.get(episode["instrument_id"], 0) + int(
                    episode["remaining_quantity"])
            actual: dict[str, int] = {}
            for instrument_id in set(by_source["positions"]) | set(by_source["holdings"]):
                if instrument_id in overlap:
                    raise IndiaLiveExecutionBlocked("BROKER_HOLDINGS_NET_POSITION_OVERLAP_AMBIGUOUS")
                actual[instrument_id] = (by_source["positions"].get(instrument_id)
                                         or by_source["holdings"].get(instrument_id, 0))
            if actual != expected:
                detail = "BROKER_MANAGED_POSITION_QUANTITY_MISMATCH"
                if unmanaged:
                    detail += f": verified_unmanaged_holdings={len(unmanaged)}"
                raise IndiaLiveExecutionBlocked(detail)
            active_entries = [row for row in self.ledger.orders(limit=1000)
                              if row["status"] in {"ACCEPTED", "PARTIALLY_FILLED", "CANCEL_PENDING"}
                              and row["broker_order_id"]]
            if any(self._is_prior_day_entry(row) for row in active_entries):
                raise IndiaLiveExecutionBlocked("PRIOR_DAY_ENTRY_REQUIRES_OPERATOR_RECONCILIATION")
            local_active = {row["broker_order_id"] for row in active_entries}
            local_active.update(row["broker_order_id"] for row in self.ledger.exit_orders()
                                if row["status"] in {"ACCEPTED", "ACTIVE", "PARTIALLY_FILLED",
                                                     "TRIGGERED_UNFILLED", "CANCEL_PENDING"}
                                and row["broker_order_id"])
            production = self.execution_environment == "PRODUCTION"
            if production:
                # Use one session book for the open-order and ownership checks so
                # the two comparisons cannot observe different broker snapshots.
                order_reader = getattr(self.broker, "all_orders", None)
                if not callable(order_reader):
                    raise IndiaLiveExecutionBlocked("BROKER_COMPLETED_ORDER_OR_TRADE_HISTORY_UNAVAILABLE")
                session_orders = tuple(order_reader())
                broker_active = {row.broker_order_id for row in session_orders if row.status in {
                    OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCEL_PENDING}}
            else:
                session_orders = ()
                broker_active = {row.broker_order_id for row in self.broker.open_orders()}
            if broker_active != local_active:
                raise IndiaLiveExecutionBlocked("BROKER_OPEN_ORDER_LEDGER_MISMATCH")
            # Kite orderbook and trade responses are session scoped. For the real Kite
            # adapter, flag session activity the application cannot attribute; never
            # attach it to a managed episode or infer ownership from symbol/quantity.
            # Mock adapters retain their own deterministic fixtures for unit coverage.
            if production:
                trade_reader = getattr(self.broker, "trades", None)
                if not callable(trade_reader):
                    raise IndiaLiveExecutionBlocked("BROKER_COMPLETED_ORDER_OR_TRADE_HISTORY_UNAVAILABLE")
                managed_ids = {str(row["broker_order_id"]) for row in self.ledger.orders(limit=1000)
                               if row["broker_order_id"]}
                managed_ids.update(str(row["broker_order_id"]) for row in self.ledger.exit_orders()
                                   if row["broker_order_id"])
                unowned_orders = [row for row in session_orders
                                  if str(row.broker_order_id) not in managed_ids]
                broker_order_ids = {str(row.broker_order_id) for row in session_orders}
                local_session_rows = [row for row in (*self.ledger.orders(limit=1000),
                    *self.ledger.exit_orders()) if row.get("broker_order_id")
                    and datetime.fromisoformat(row.get("submitted_at") or row["updated_at"]).astimezone(
                        ZoneInfo("Asia/Kolkata")).date() == self._now().astimezone(
                            ZoneInfo("Asia/Kolkata")).date()]
                missing_session_orders = [row for row in local_session_rows
                    if str(row["broker_order_id"]) not in broker_order_ids]
                session_trades = tuple(trade_reader())
                managed_session_trades = [row for row in session_trades
                    if str(row.get("order_id", "")) in managed_ids]
                ledger_trade_ids = {str(row["trade_id"]) for row in self.ledger.fills(limit=1000)}
                missing_fills = [row for row in managed_session_trades
                                 if str(row.get("trade_id", "")) not in ledger_trade_ids]
                unowned_trades = [row for row in session_trades
                                  if str(row.get("order_id", "")) not in managed_ids]
                if unowned_orders or missing_session_orders or missing_fills or unowned_trades:
                    raise IndiaLiveExecutionBlocked(
                        "BROKER_SESSION_ACTIVITY_UNRECONCILED: "
                        f"unowned_orders={len(unowned_orders)}, "
                        f"missing_managed_orders={len(missing_session_orders)}, "
                        f"unowned_trades={len(unowned_trades)}, "
                        f"missing_managed_fills={len(missing_fills)}")
            app_state = json.dumps({"positions": expected, "orders": sorted(local_active)},
                                   sort_keys=True, separators=(",", ":"))
            broker_state = json.dumps({"positions": actual, "orders": sorted(broker_active),
                                       "unmanaged_holdings": unmanaged,
                                       "cash_inr": float(account.cash["INR"])},
                                      sort_keys=True, separators=(",", ":"))
            status, detail = "MATCHED", "broker positions and open orders match managed ledger"
            if unmanaged:
                detail += f"; verified_unmanaged_holdings={len(unmanaged)}"
        except Exception as exc:
            app_state, broker_state = None, None
            status = "FAILED"
            detail = f"{type(exc).__name__}: {str(exc)[:700]}"
        import hashlib
        return self.ledger.record_reconciliation(status=status,
            app_state_hash=hashlib.sha256(app_state.encode()).hexdigest() if app_state else None,
            broker_state_hash=hashlib.sha256(broker_state.encode()).hexdigest() if broker_state else None,
            detail=detail)

    @_with_managed_protection
    def reconcile_unknown_exit_submissions(self) -> dict[str, int]:
        """Recover exit identities from order tags; never repeat an ambiguous submit."""
        all_orders = getattr(self.broker, "all_orders", None)
        rows = [row for row in self.ledger.exit_orders()
                if row["status"] in {"SUBMITTING", "OUTCOME_UNKNOWN"}]
        if not rows:
            return {"recovered": 0, "unresolved": 0, "conflicts": 0}
        if not callable(all_orders):
            raise IndiaLiveExecutionBlocked("BROKER_ORDER_HISTORY_UNAVAILABLE_FOR_EXITS")
        broker_orders = tuple(all_orders())
        recovered = unresolved = conflicts = 0
        for row in rows:
            tag = "c" + sha256(row["client_order_id"].encode("utf-8")).hexdigest()[:19]
            matches = [item for item in broker_orders if item.client_order_id == tag]
            if len(matches) > 1:
                self.ledger.update_exit_order(row["client_order_id"], status="FAILED",
                                              error_code="DUPLICATE_BROKER_CLIENT_TAG")
                conflicts += 1
            elif not matches:
                unresolved += 1
            else:
                match = matches[0]
                if match.status is OrderStatus.CANCEL_PENDING:
                    mapped = "CANCEL_PENDING"
                elif match.status is OrderStatus.PARTIALLY_FILLED:
                    mapped = "PARTIALLY_FILLED"
                elif match.status is OrderStatus.FILLED:
                    mapped = "FILLED"
                elif match.broker_state == "TRIGGER PENDING":
                    mapped = "ACTIVE"
                elif match.broker_state == "OPEN" and match.filled_quantity == 0:
                    mapped = "TRIGGERED_UNFILLED"
                else:
                    mapped = match.status.value
                self.ledger.update_exit_order(row["client_order_id"], status=mapped,
                    broker_order_id=match.broker_order_id,
                    filled_quantity=match.filled_quantity)
                recovered += 1
        return {"recovered": recovered, "unresolved": unresolved, "conflicts": conflicts}

    def check_monitor_readiness(self) -> str | None:
        try:
            self._require_monitor_healthy(self._now())
        except IndiaLiveExecutionBlocked as exc:
            return str(exc)
        return None

    def check_reconciliation_readiness(self) -> str | None:
        try:
            self._require_recent_reconciliation(self._now())
        except IndiaLiveExecutionBlocked as exc:
            return str(exc)
        return None

    def _require_monitor_healthy(self, now: datetime) -> None:
        if self._monitor_io_unavailable.is_set():
            raise IndiaLiveExecutionBlocked("INDIA_PROTECTIVE_MONITOR_STORAGE_UNAVAILABLE")
        health = self.ledger.monitor_health()
        if not health or health.get("status") != "HEALTHY":
            raise IndiaLiveExecutionBlocked("INDIA_PROTECTIVE_MONITOR_NOT_HEALTHY")
        checked = datetime.fromisoformat(health["checked_at"]).astimezone(timezone.utc)
        age = now - checked
        if age < timedelta(0) or age > self.max_monitor_age:
            raise IndiaLiveExecutionBlocked("INDIA_PROTECTIVE_MONITOR_STALE")

    @property
    def execution_environment(self) -> str:
        value = getattr(self.broker, "execution_environment", None)
        if value in {"MOCK", "SANDBOX", "PRODUCTION"}:
            return value
        return "MOCK" if type(self.broker).__module__.startswith("tests.") else "UNKNOWN_INJECTED_ADAPTER"

    @classmethod
    def _validate_bound_plan(cls, approval: Mapping[str, Any], entry_price: float,
                             now: datetime) -> None:
        snapshot = approval.get("risk_snapshot")
        if not isinstance(snapshot, Mapping):
            raise IndiaLiveExecutionBlocked("APPROVAL_PLAN_MISSING")
        try:
            planned_entry = cls._finite_positive(snapshot.get("entry_price"), "APPROVAL_ENTRY_INVALID")
            stop = cls._finite_positive(snapshot.get("stop_loss"), "APPROVAL_STOP_INVALID")
            target = cls._finite_positive(snapshot.get("target"), "APPROVAL_TARGET_INVALID")
            charges = snapshot.get("estimated_charges")
            import math
            if isinstance(charges, bool) or not isinstance(charges, (int, float)) \
                    or not math.isfinite(float(charges)) or charges < 0:
                raise IndiaLiveExecutionBlocked("APPROVAL_CHARGES_INVALID")
            quote_time = cls._quote_time({"timestamp": snapshot.get("quote_timestamp")})
        except (TypeError, ValueError):
            raise IndiaLiveExecutionBlocked("APPROVAL_PLAN_INVALID") from None
        if planned_entry != entry_price or not stop < entry_price < target:
            raise IndiaLiveExecutionBlocked("APPROVAL_PLAN_PARAMETER_MISMATCH")
        age = now - quote_time.astimezone(timezone.utc)
        if age < timedelta(0) or age > timedelta(minutes=5):
            raise IndiaLiveExecutionBlocked("APPROVAL_RESEARCH_QUOTE_STALE")

    def _require_recent_reconciliation(self, now: datetime) -> None:
        record = self.ledger.reconciliation()
        if not record or record["status"] != "MATCHED":
            raise IndiaLiveExecutionBlocked("LIVE_RECONCILIATION_NOT_MATCHED")
        checked = datetime.fromisoformat(record["checked_at"]).astimezone(timezone.utc)
        age = now - checked
        if age < timedelta(0) or age > self.max_reconciliation_age:
            raise IndiaLiveExecutionBlocked("LIVE_RECONCILIATION_STALE")

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("India live execution clock must be timezone-aware")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _finite_positive(value: Any, code: str) -> float:
        import math
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)) or value <= 0:
            raise IndiaLiveExecutionBlocked(code)
        return float(value)

    @staticmethod
    def _quote_time(quote: Mapping[str, Any]) -> datetime:
        value = quote.get("timestamp") or quote.get("last_trade_time")
        if not isinstance(value, (datetime, str)):
            raise IndiaLiveExecutionBlocked("LIVE_QUOTE_TIMESTAMP_MISSING")
        try:
            return parse_kite_timestamp(value)
        except ValueError:
            raise IndiaLiveExecutionBlocked("LIVE_QUOTE_TIMESTAMP_INVALID") from None
