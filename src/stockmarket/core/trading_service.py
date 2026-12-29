"""Order entry service: the single place where tickets become risk-checked, tracked orders."""

from __future__ import annotations

from dataclasses import dataclass, replace
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import RLock
from types import MappingProxyType
from time import perf_counter as monotonic
from math import isfinite
from typing import Any, Callable, Iterator, Mapping
from uuid import UUID, uuid4

from .aggregation import AggregatedDecision
from .audit_trail import AuditContext, live_gaps
from .executors import TradingMode
from .models import (
    Instrument, OrderSide, OrderType, PositionSide, RiskDecision,
    RiskDecisionStatus, Signal, SignalSide, TradeIntent, coerce_trade_intent,
)
from .order_management import (
    IdempotencyConflict,
    ManagedOrder,
    OrderManager,
    OrderRequest,
    SubmissionResult,
    new_client_order_id,
)
from .portfolio import PortfolioManager
from .persistence.database import DatabaseError
from .risk import OrderIntent, RiskContext, RiskEngine
from .risk_portfolio import order_key_for
from .sizing import SizingLimits, SizingResult, size_position

QuoteSource = Callable[[str], "tuple[float, datetime] | None"]
MarketStats = Callable[[str], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class PreparedEntry:
    instrument_id: str
    started_at: datetime
    completed_at: datetime
    source: str
    complete: bool
    statistics: Mapping[str, Any]
    quotes: Mapping[str, tuple[float, datetime] | None]
    state: tuple[Any, ...]


@dataclass(frozen=True, slots=True)
class PreparedQuote:
    instrument_id: str
    price: float
    timestamp: datetime
    fetched_at: datetime
    source: str


class UnknownInstrument(ValueError):
    pass


class AutomaticSizingRejected(ValueError):
    """A sizing prerequisite failed before an order could be submitted."""


@dataclass(frozen=True, slots=True)
class OrderTicket:
    instrument_id: str
    side: OrderSide
    quantity: int
    order_type: OrderType
    strategy: str
    client_order_id: str | None = None
    limit_price: float | None = None
    stop_price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    signal_id: UUID | None = None
    intent: OrderIntent = OrderIntent.ENTRY
    market_regime: str | None = None
    # hash of the parameters the strategy is actually running
    parameters_hash: str | None = None
    audit: AuditContext | None = None
    signal: Signal | None = None
    # explicit BUY / SELL_TO_CLOSE / SHORT_SELL / COVER; required for SELL entries
    trade_intent: TradeIntent | None = None


class AmbiguousTradeIntent(ValueError):
    """A ticket's trade intent cannot be established without guessing."""


def ticket_trade_intent(ticket: OrderTicket) -> TradeIntent:
    """Explicit intent from the ticket or its signal; never inferred from current position.

    A BUY entry or a SELL/BUY exit is unambiguous given the declared ENTRY/EXIT purpose.
    A SELL entry must state SHORT_SELL explicitly.
    """
    declared = {value for value in (
        coerce_trade_intent(ticket.trade_intent),
        ticket.signal.intent if ticket.signal is not None else None,
    ) if value is not None}
    if len(declared) > 1:
        raise AmbiguousTradeIntent("ticket and signal declare different trade intents")
    if declared:
        return declared.pop()
    if ticket.intent is OrderIntent.EXIT:
        return (TradeIntent.COVER if ticket.side is OrderSide.BUY
                else TradeIntent.SELL_TO_CLOSE)
    if ticket.side is OrderSide.BUY:
        return TradeIntent.BUY
    raise AmbiguousTradeIntent(
        "a SELL entry must declare trade_intent SHORT_SELL; SELL alone is ambiguous")


@dataclass(frozen=True, slots=True)
class TicketResult:
    order: ManagedOrder
    risk: RiskDecision
    duplicate: bool


class TradingService:
    """Every order, from any caller, is risk-evaluated before the OrderManager can send it."""

    def __init__(
        self,
        *,
        mode: TradingMode,
        risk_engine: RiskEngine,
        order_manager: OrderManager,
        portfolio: PortfolioManager,
        instruments: Mapping[str, Instrument],
        quotes: QuoteSource,
        market_stats: MarketStats | None = None,
        sector_of: Callable[[str], str | None] | None = None,
        store: Any = None,
        clock: Callable[[], datetime] | None = None,
        gate: Any = None,
        strategy_approval: Callable[[str], str | None] | None = None,
        provenance_source: Callable[[str], Any] | None = None,
        sizing_limits: SizingLimits | None = None,
        paper_strategy_gate: Callable[[OrderTicket], str | None] | None = None,
        entry_admission: Callable[[], str | None] | None = None,
        allocation_account: Callable[..., dict[str, Any] | str] | None = None,
        count_opening_trades: bool = False,
    ) -> None:
        self.mode = mode
        self.order_manager = order_manager
        self.portfolio = portfolio
        self.instruments = instruments
        self._risk = risk_engine
        self._quotes = quotes
        self._stats = market_stats or (lambda iid: {})
        self._sector_of = sector_of or (lambda iid: None)
        self._store = store
        self._gate = gate
        self._strategy_approval = strategy_approval
        self._provenance_source = provenance_source
        self._sizing_limits = sizing_limits
        self._paper_strategy_gate = paper_strategy_gate
        self.entry_admission = entry_admission
        self._allocation_account = allocation_account
        self._count_opening_trades = count_opening_trades
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._submit_lock = RLock()
        self._reservation_depth = 0
        self._monitoring_problem: str | None = None
        self.execution_timings: list[dict[str, float]] = []
        if store is not None:  # write-ahead: each transition is stored before the next step runs
            order_manager.on_change = self._persist_transition

    def submit(
        self,
        ticket: OrderTicket,
        *,
        actor: str = "system",
        strategy_decision: AggregatedDecision | None = None,
        prepared: PreparedEntry | None = None,
        exit_quotes: Mapping[str, PreparedQuote] | None = None,
    ) -> TicketResult:
        ticket = self._validated_ticket(ticket, strategy_decision=strategy_decision)
        if ticket.intent is OrderIntent.ENTRY and prepared is None:
            with self._submit_lock:
                blocked = self._halt_decision(ticket, self._clock()) is not None
            if not blocked:
                prepared = self.prepare_entry(ticket.instrument_id)
        started = monotonic()
        with self._submit_lock:
            acquired = monotonic()
            try:
                with self._execution_reservation():
                    return self._submit_locked(
                        ticket, actor=actor, strategy_decision=strategy_decision, prepared=prepared,
                        exit_quotes=exit_quotes)
            finally:
                self.execution_timings.append({
                    "lock_wait_seconds": acquired - started,
                    "critical_seconds": monotonic() - acquired})
                del self.execution_timings[:-100]

    def _preparation_state(self) -> tuple[Any, ...]:
        """Only called under execution lock; detects changed inputs, not a risk approval."""
        return (
            self.portfolio.mutation_version,
            tuple(sorted(self.portfolio.cash.items())), self.portfolio.equity,
            self.portfolio.gross_exposure, len(self.portfolio.fills),
            tuple(sorted((o.instrument_id, self.portfolio.rate_to_base(
                self.instruments[o.instrument_id].currency))
                for o in self.order_manager.open_orders()
                if o.instrument_id in self.instruments)),
            tuple(sorted((iid, p.side.value, p.quantity, p.last_price, p.average_entry_price, p.opened_at,
                          self.portfolio.rate_to_base(p.currency))
                         for iid, p in self.portfolio.positions().items())),
            tuple((o.client_order_id, o.status.value, o.filled_quantity, o.quantity,
                   o.limit_price, o.stop_price) for o in self.order_manager.orders()),
        )

    def monitoring_state(self) -> tuple[Any, ...]:
        """Called within the execution boundary; includes positions, pending orders and revision."""
        return self._preparation_state()

    def monitoring_instrument_ids(self, market: str) -> set[str]:
        """Bounded, coherent read of instruments needing protection or reconciliation."""
        if not self._submit_lock.acquire(timeout=0.25):
            raise TimeoutError("monitoring instrument snapshot is busy")
        try:
            ids = set(self.portfolio.positions())
            ids.update(order.instrument_id for order in self.order_manager.open_orders())
            return {iid for iid in ids if iid in self.instruments
                    and self.instruments[iid].market == market}
        finally:
            self._submit_lock.release()

    def monitoring_result(self, problem: str | None) -> None:
        """Execution-lock owned, process-local admission barrier; restart still requires recovery."""
        self._monitoring_problem = problem

    def prepare_entry(self, instrument_id: str) -> PreparedEntry:
        if instrument_id not in self.instruments:
            raise UnknownInstrument(instrument_id)
        with self._submit_lock:
            state = self._preparation_state()
            quote_ids = {instrument_id, *(o.instrument_id for o in self.order_manager.open_orders()
                                         if o.limit_price is None)}
            rate = self.portfolio.rate_to_base(self.instruments[instrument_id].currency)
        started = self._clock()
        if started.tzinfo is None or started.utcoffset() is None:
            raise ValueError("entry preparation requires an aware clock")
        statistics = dict(self._stats(instrument_id))
        # Risk statistics are scalar metrics. Reject mutable/unrecognized shapes.
        if any(not isinstance(v, (int, float, str, bool, type(None), frozenset))
               for v in statistics.values()):
            raise ValueError("prepared statistics must contain immutable scalar metrics")
        if any(isinstance(v, (int, float)) and not isfinite(v) for v in statistics.values()):
            raise ValueError("prepared statistics must be finite")
        quotes = {iid: self._quotes(iid) for iid in sorted(quote_ids)}
        return PreparedEntry(
            instrument_id, started, self._clock(), type(self._stats).__name__,
            all(q is not None for q in quotes.values()),
            MappingProxyType(statistics), MappingProxyType(quotes), (state, rate))

    def _prepared_problem(self, prepared: PreparedEntry | None, instrument_id: str,
                          now: datetime) -> str | None:
        if prepared is None or prepared.instrument_id != instrument_id:
            return "PREPARED_INPUTS_UNAVAILABLE"
        limits = self._risk.limits
        max_age = limits.max_market_data_age if limits is not None else timedelta(seconds=60)
        if prepared.started_at > prepared.completed_at or prepared.completed_at > now \
                or now - prepared.started_at > max_age:
            return "PREPARED_INPUTS_STALE"
        rate = self.portfolio.rate_to_base(self.instruments[instrument_id].currency)
        if prepared.state != (self._preparation_state(), rate):
            return "PREPARED_STATE_CHANGED"
        return None

    @contextmanager
    def _execution_reservation(self) -> Iterator[None]:
        if self._store is None or self._reservation_depth:
            yield
            return
        owner = uuid4().hex
        repository = self._store.execution_reservations
        repository.acquire("PAPER", owner, self._clock())
        self._reservation_depth += 1
        execution_started = False
        try:
            durable_fills = Counter(
                (row["client_order_id"], row["fill_sequence"], row["instrument_id"], row["side"],
                 row["quantity"], row["price"], row["fee"], row["slippage"], row["currency"],
                 row["realized_pnl"], datetime.fromisoformat(row["timestamp"]))
                for row in self._store.fills.execution_state()
            )
            local_fills = Counter(
                (f.client_order_id, f.fill_sequence, f.instrument_id, f.side.value, f.quantity,
                 f.price, f.fee, f.slippage, f.currency, f.realized_pnl, f.timestamp)
                for f in self.portfolio.fills)
            durable_orders = {
                (row["client_order_id"], row["status"], row["filled_quantity"], row["quantity"],
                 row["instrument_id"], row["side"], row["order_type"], row["limit_price"],
                 row["stop_price"], row["average_fill_price"])
                for row in self._store.orders.execution_state()
            }
            local_orders = {
                (order.client_order_id, order.status.value, order.filled_quantity, order.quantity,
                 order.instrument_id, order.side.value, order.order_type.value, order.limit_price,
                 order.stop_price, order.average_fill_price)
                for order in self.order_manager.orders()
            }
            if durable_fills != local_fills or durable_orders != local_orders:
                raise RuntimeError("EXECUTION_STATE_STALE: reconstruct and reconcile before submitting")
            execution_started = True
            yield
        except (AmbiguousTradeIntent, IdempotencyConflict, AutomaticSizingRejected):
            repository.finish("PAPER", owner, failed=False)
            raise
        except BaseException as exc:
            if not execution_started and isinstance(exc, DatabaseError) and str(exc) == "DATABASE_LOCK_TIMEOUT":
                repository.finish("PAPER", owner, failed=False)
                raise
            try:
                repository.finish("PAPER", owner, failed=True)
            finally:
                if self._gate is not None:
                    self._gate.halt("EXECUTION_RESERVATION", "submission interrupted; reconcile before retrying")
            raise
        else:
            repository.finish("PAPER", owner, failed=False)
        finally:
            self._reservation_depth -= 1

    def _validated_ticket(
        self,
        ticket: OrderTicket,
        *,
        strategy_decision: AggregatedDecision | None = None,
    ) -> OrderTicket:
        instrument = self.instruments.get(ticket.instrument_id)
        if instrument is None:
            raise UnknownInstrument(ticket.instrument_id)
        if ticket.signal is not None:
            if not isinstance(ticket.signal, Signal):
                raise TypeError("ticket.signal must be a Signal or None")
            if (ticket.signal.instrument_id != ticket.instrument_id
                    or ticket.signal.symbol != instrument.symbol
                    or ticket.signal.strategy != ticket.strategy
                    or ticket.signal.signal_id != ticket.signal_id
                    or ticket.signal.side.value != ticket.side.value):
                raise ValueError("ticket signal identity and side must match the order ticket")
        if strategy_decision is not None:
            if not isinstance(strategy_decision, AggregatedDecision):
                raise TypeError("strategy_decision must be an AggregatedDecision or None")
            if ticket.signal is None or (
                strategy_decision.instrument_id != ticket.instrument_id
                or strategy_decision.symbol != instrument.symbol
                or strategy_decision.strategy != ticket.strategy
                or strategy_decision.action.value != ticket.side.value
                or ticket.audit is None
                or ticket.audit.strategy_decision_id != str(strategy_decision.decision_id)
            ):
                raise ValueError(
                    "strategy decision identity and action must match the audited signal")
        trade_intent = ticket_trade_intent(ticket)
        if ticket.trade_intent is not trade_intent:
            ticket = replace(ticket, trade_intent=trade_intent)
        return ticket

    def _submit_locked(
        self,
        ticket: OrderTicket,
        *,
        actor: str = "system",
        strategy_decision: AggregatedDecision | None = None,
        prepared: PreparedEntry | None = None,
        exit_quotes: Mapping[str, PreparedQuote] | None = None,
    ) -> TicketResult:
        instrument = self.instruments[ticket.instrument_id]
        trade_intent = ticket_trade_intent(ticket)
        now = self._clock()
        client_order_id = ticket.client_order_id or new_client_order_id()

        decision = self._halt_decision(ticket, now)
        if decision is None and ticket.intent is OrderIntent.ENTRY:
            problem = self._prepared_problem(prepared, ticket.instrument_id, now)
            if problem is not None:
                decision = RiskDecision(RiskDecisionStatus.REJECTED, now, problem,
                                        signal_id=ticket.signal_id)
        market_data = None
        if decision is None:
            if ticket.intent is OrderIntent.EXIT and exit_quotes is not None:
                q = exit_quotes.get(ticket.instrument_id)
                if q is None or q.instrument_id != ticket.instrument_id or q.fetched_at > now:
                    decision = RiskDecision(RiskDecisionStatus.REJECTED, now, "EXIT_QUOTE_UNAVAILABLE",
                                            signal_id=ticket.signal_id)
                else:
                    market_data = (q.price, q.timestamp)
            else:
                market_data = (prepared.quotes.get(ticket.instrument_id)
                           if ticket.intent is OrderIntent.ENTRY and prepared is not None
                           else self._quotes(ticket.instrument_id))
        if decision is None:
            decision = self._risk.evaluate_proposal(
                instrument, side=ticket.side, quantity=ticket.quantity, order_type=ticket.order_type,
                created_at=now, context=self._context(
                    ticket, instrument, now, market_data, prepared, exit_quotes),
                limit_price=ticket.limit_price, stop_price=ticket.stop_price,
                strategy=ticket.strategy, signal_id=ticket.signal_id,
                intent=trade_intent)
        request = OrderRequest(
            client_order_id=client_order_id, instrument_id=instrument.instrument_id,
            symbol=instrument.symbol, side=ticket.side, quantity=ticket.quantity,
            order_type=ticket.order_type, timestamp=now, strategy=ticket.strategy,
            signal_id=ticket.signal_id, limit_price=ticket.limit_price, stop_price=ticket.stop_price,
            trade_intent=trade_intent)
        self._record_provenance(client_order_id, ticket, now, market_data)
        self._record_audit(
            client_order_id, ticket, now, decision, market_data, strategy_decision, prepared, exit_quotes)
        result = self.order_manager.submit(request, decision)
        if not result.duplicate and not result.order.is_terminal:
            result = SubmissionResult(self.order_manager.sync(client_order_id))
        self._record_broker_response(result.order)
        self._persist(result, decision, actor, "ORDER_SUBMITTED")
        return TicketResult(result.order, decision, result.duplicate)

    def submit_sized_signal(
        self,
        signal: Signal,
        *,
        actor: str = "system",
        audit: AuditContext | None = None,
        strategy_decision: AggregatedDecision | None = None,
        client_order_id: str | None = None,
        order_type: OrderType = OrderType.STOP,
    ) -> tuple[TicketResult, SizingResult]:
        """Size from a fresh quote, then run the ordinary final RiskEngine gate."""
        if self.mode is not TradingMode.PAPER:
            raise RuntimeError("automatic signal sizing is restricted to PAPER mode")
        if self._sizing_limits is None:
            raise RuntimeError("automatic sizing is not configured")
        risk_limits = self._risk.limits
        if risk_limits is None:
            raise RuntimeError("risk limits are not configured")
        if signal.side not in (SignalSide.BUY, SignalSide.SELL) \
                or signal.stop_loss is None or signal.entry_price is None:
            raise ValueError("automatic sizing requires a directional signal with entry and stop prices")
        instrument = self.instruments.get(signal.instrument_id)
        if instrument is None:
            raise UnknownInstrument(signal.instrument_id)

        prepared = self.prepare_entry(signal.instrument_id)
        with self._submit_lock, self._execution_reservation():
            now = self._clock()
            problem = self._prepared_problem(prepared, signal.instrument_id, now)
            if problem:
                raise AutomaticSizingRejected(problem)
            quote = prepared.quotes.get(signal.instrument_id)
            if quote is None:
                raise AutomaticSizingRejected("QUOTE_UNAVAILABLE")
            price, timestamp = quote
            age = now - timestamp
            max_age = risk_limits.max_market_data_age
            if age < timedelta(0) or age > max_age:
                raise AutomaticSizingRejected("STALE_OR_FUTURE_QUOTE")
            rate = self.portfolio.rate_to_base(instrument.currency)
            if rate <= 0:
                raise AutomaticSizingRejected("INVALID_FX_RATE")
            base_limits = self._sizing_limits
            approved_quantity = (audit.sizing or {}).get("approved_quantity") if audit else None
            max_quantity = base_limits.broker.max_order_quantity
            if self._allocation_account is not None and isinstance(approved_quantity, int) and approved_quantity > 0:
                max_quantity = min(max_quantity or approved_quantity, approved_quantity)
            local_limits = replace(
                base_limits,
                max_order_notional=base_limits.max_order_notional / rate,
                max_total_notional=(base_limits.max_total_notional / rate
                                    if base_limits.max_total_notional is not None else None),
                broker=replace(
                    base_limits.broker,
                    max_order_quantity=max_quantity,
                    max_order_notional=(
                        base_limits.broker.max_order_notional / rate
                        if base_limits.broker.max_order_notional is not None else None),
                ),
            )
            position = self.portfolio.positions().get(instrument.instrument_id)
            sector = self._sector_of(instrument.instrument_id)
            allocation_account = self._allocation_account(
                instrument, now, include_market_stats=False, exclude_signal_id=str(signal.signal_id),
            ) if self._allocation_account is not None else None
            if isinstance(allocation_account, str):
                raise AutomaticSizingRejected("OPEN_ORDER_RESERVATION_UNAVAILABLE")
            if allocation_account and allocation_account["open_orders_for_instrument"]:
                raise AutomaticSizingRejected("ENTRY_CAPACITY_ALREADY_RESERVED")
            reservations = (0.0, {}, 0.0, 0.0) if allocation_account else self._open_order_reservations(
                instrument_id=instrument.instrument_id,
                currency=instrument.currency,
                sector=sector,
                reference_quote=quote,
                now=now,
                prepared_quotes=prepared.quotes,
            )
            if reservations is None:
                raise AutomaticSizingRejected("OPEN_ORDER_RESERVATION_UNAVAILABLE")
            reserved_total, reserved_sector, reserved_current, reserved_cash = reservations
            allocated_risk = allocation_account["risk_state"] if allocation_account else None
            sizing = size_position(
                instrument,
                OrderSide(signal.side.value),
                # Size against the persisted trigger price. The fresh quote is
                # still required for admission, but a stop entry may trigger later.
                entry_price=signal.entry_price,
                stop_price=signal.stop_loss,
                equity=self.portfolio.equity / rate,
                available_cash=allocation_account["available_cash"] / rate if allocation_account else max(
                    0.0,
                    self.portfolio.cash.get(instrument.currency.upper(), 0.0)
                    - reserved_cash / rate
                    - (self.portfolio.short_cash_reserve(instrument.currency)
                       if base_limits.max_total_notional is not None else 0.0),
                ),
                limits=local_limits,
                gross_exposure=(allocated_risk.gross_notional_exposure if allocated_risk else
                                self.portfolio.gross_exposure + reserved_total) / rate,
                sector_exposure=(
                    allocated_risk.sector_exposure.get(sector or "UNKNOWN", 0.0) if allocated_risk else
                    self.portfolio.sector_exposure().get(sector or "UNKNOWN", 0.0)
                    + reserved_sector.get(sector or "UNKNOWN", 0.0)
                ) / rate,
                current_position_notional=(
                    allocated_risk.current_position_notional / rate if allocated_risk else
                    abs(position.quantity) * position.last_price if position else 0.0
                ) + reserved_current / rate,
            )
            if not sizing.approved:
                raise AutomaticSizingRejected(
                    sizing.reason or "NO_APPROVED_QUANTITY")
            sizing_audit = replace(
                audit or AuditContext(),
                sizing={
                    "method": "AUTOMATIC_SIZING",
                    "quantity": sizing.quantity,
                    "risk_budget": sizing.risk_budget,
                    "stop_distance": sizing.stop_distance,
                    "raw_quantity": sizing.raw_quantity,
                    "binding_constraint": sizing.binding_constraint,
                    "caps": dict(sizing.caps),
                    "sizing_quote": price,
                    "entry_trigger_price": signal.entry_price,
                    "sizing_quote_at": timestamp.isoformat(),
                    "currency": instrument.currency,
                },
            )
            result = self.submit_signal(
                signal,
                sizing.quantity,
                actor=actor,
                audit=sizing_audit,
                strategy_decision=strategy_decision,
                client_order_id=client_order_id,
                prepared=prepared,
                order_type=order_type,
            )
            return result, sizing

    def submit_signal(
        self,
        signal: Signal,
        quantity: int,
        *,
        actor: str = "system",
        audit: AuditContext | None = None,
        strategy_decision: AggregatedDecision | None = None,
        client_order_id: str | None = None,
        prepared: PreparedEntry | None = None,
        order_type: OrderType = OrderType.STOP,
    ) -> TicketResult:
        """Route a priced deterministic signal through the normal risk/order boundary."""
        if self.mode is not TradingMode.PAPER:
            raise RuntimeError("signal submission is currently restricted to PAPER mode")
        if not isinstance(signal, Signal):
            raise TypeError("signal must be a Signal")
        if signal.side not in (SignalSide.BUY, SignalSide.SELL) or not signal.intent.is_entry:
            raise ValueError("only BUY or SHORT_SELL entry signals can be submitted")
        if signal.entry_price is None:
            raise ValueError("a priced signal is required")
        if audit is not None and not isinstance(audit, AuditContext):
            raise TypeError("audit must be an AuditContext or None")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError("quantity must be a positive integer")
        return self.submit(
            OrderTicket(
                instrument_id=signal.instrument_id,
                side=OrderSide(signal.side.value),
                quantity=quantity,
                order_type=order_type,
                strategy=signal.strategy,
                client_order_id=client_order_id,
                stop_price=signal.entry_price if order_type is OrderType.STOP else None,
                stop_loss=signal.stop_loss,
                take_profit=signal.take_profit,
                signal_id=signal.signal_id,
                signal=signal,
                market_regime=signal.regime,
                audit=audit,
                trade_intent=signal.intent,
            ),
            actor=actor,
            strategy_decision=strategy_decision,
            prepared=prepared,
        )

    @property
    def disabled_controls(self) -> dict[str, str]:
        return self._risk.disabled_controls

    @contextmanager
    def paper_monitoring(self, timeout: float | None = None) -> Iterator[None]:
        """Serialize protection reads and decisions without creating an execution reservation."""
        if self.mode is not TradingMode.PAPER:
            raise ValueError("protective monitoring requires PAPER mode")
        if not self._submit_lock.acquire(timeout=-1 if timeout is None else timeout):
            raise RuntimeError("PROTECTIVE_EXECUTION_LOCK_TIMEOUT")
        try:
            yield
        finally:
            self._submit_lock.release()

    @contextmanager
    def paper_execution_change(self) -> Iterator[None]:
        """Protect a simulator operation that can change orders or fills."""
        with self._submit_lock, self._execution_reservation():
            yield

    @contextmanager
    def paper_strategy_change(self) -> Iterator[None]:
        """Serialize registry changes with paper submissions and the account reservation."""
        if self.mode is not TradingMode.PAPER:
            raise ValueError("paper strategy changes require PAPER mode")
        problem = None
        with self._submit_lock, self._execution_reservation():
            try:
                yield
            except (ValueError, KeyError) as exc:
                problem = exc
        if problem is not None:
            raise problem

    def _halt_decision(self, ticket: OrderTicket, now: datetime) -> RiskDecision | None:
        if ticket.intent is not OrderIntent.EXIT and self._monitoring_problem is not None:
            return RiskDecision(RiskDecisionStatus.REJECTED, now, self._monitoring_problem,
                                signal_id=ticket.signal_id)
        if ticket.intent is not OrderIntent.EXIT and self.entry_admission is not None:
            reason = self.entry_admission()
            if reason is not None:
                return RiskDecision(RiskDecisionStatus.REJECTED, now, reason,
                                    signal_id=ticket.signal_id)
        if self.mode is TradingMode.PAPER and ticket.intent is not OrderIntent.EXIT \
                and self._paper_strategy_gate is not None:
            problem = self._paper_strategy_gate(ticket)
            if problem is not None:
                return RiskDecision(RiskDecisionStatus.REJECTED, now, problem,
                                    signal_id=ticket.signal_id)
        reason = self._gate.blocked_reason() if self._gate is not None else None
        if reason is None and self.mode is TradingMode.LIVE and ticket.intent is not OrderIntent.EXIT:
            # Live entries need an active, approved strategy configuration; missing wiring counts as not approved.
            problem = (self._strategy_approval(ticket.strategy) if self._strategy_approval is not None
                       else "no strategy approval registry configured")
            if problem is not None:
                return RiskDecision(RiskDecisionStatus.REJECTED, now, f"STRATEGY_NOT_APPROVED: {problem}",
                                    signal_id=ticket.signal_id)
            info = self._provenance_source(
                ticket.strategy) if self._provenance_source is not None else None
            if info is None or ticket.parameters_hash != info.parameters_hash:
                return RiskDecision(RiskDecisionStatus.REJECTED, now,
                                    "PARAMETERS_UNVERIFIED: running parameters do not match the approved configuration",
                                    signal_id=ticket.signal_id)
        if reason is None and self.mode is TradingMode.LIVE:
            gaps = live_gaps(
                ticket.audit, is_exit=ticket.intent is OrderIntent.EXIT)
            if gaps:
                return RiskDecision(RiskDecisionStatus.REJECTED, now,
                                    f"AUDIT_CONTEXT_MISSING: live orders must include {', '.join(gaps)}",
                                    signal_id=ticket.signal_id)
        if reason is None or ticket.intent is OrderIntent.EXIT:
            return None  # exits stay possible while entries are halted
        return RiskDecision(RiskDecisionStatus.REJECTED, now, f"TRADING_HALTED: {reason}",
                            signal_id=ticket.signal_id)

    def _record_provenance(
        self, client_order_id: str, ticket: OrderTicket, now: datetime,
        market_data: tuple[float, datetime] | None,
    ) -> None:
        """Stored before the order is sent, so every decision can be traced to a strategy version and its data."""
        if self._store is None:
            return
        info = self._provenance_source(
            ticket.strategy) if self._provenance_source is not None else None
        self._store.execution_records.save(
            client_order_id=client_order_id, mode=self.mode.value, strategy_name=ticket.strategy,
            strategy_version=info.strategy_version if info else "UNVERSIONED",
            parameter_version=info.parameter_version if info else None,
            parameters_hash=info.parameters_hash if info is not None and self.mode is TradingMode.PAPER
                else ticket.parameters_hash or (info.parameters_hash if info else None),
            signal_id=ticket.signal_id, market_regime=ticket.market_regime,
            data_timestamp=market_data[1] if market_data else None,
            decision_timestamp=now, versioned=info is not None,
            timeframe=info.timeframe if info else None)

    def _record_audit(self, client_order_id: str, ticket: OrderTicket, now: datetime,
                      decision: RiskDecision, market_data: tuple[float, datetime] | None,
                      strategy_decision: AggregatedDecision | None,
                      prepared: PreparedEntry | None = None,
                      exit_quotes: Mapping[str, PreparedQuote] | None = None) -> None:
        """Decision inputs are stored before the order is sent; the broker response is added afterwards."""
        if self._store is None:
            return
        if ticket.signal is not None and not (
                self.mode is TradingMode.PAPER and self._paper_strategy_gate is not None
                and ticket.strategy.startswith("lab_")):
            self._store.signals.save(ticket.signal)
        if strategy_decision is not None:
            self._store.strategy_decisions.save(strategy_decision)
        a = ticket.audit or AuditContext()
        self._store.order_audit.record(
            client_order_id,
            market_data={"instrument_id": ticket.instrument_id,
                         "price": market_data[0], "timestamp": market_data[1]} if market_data else None,
            technical_signals=dict(a.technical_signals) or None, news_signals=dict(a.news_signals) or None,
            ai_analysis_ids=list(a.ai_analysis_ids) or None, strategy_decision_id=a.strategy_decision_id,
            sizing=dict(a.sizing) or None, data_reference=a.data_reference, exit_reason=a.exit_reason,
            risk_inputs={"risk_decision_id": decision.decision_id, "status": decision.status,
                         "reason": decision.reason, "assessed_at": now, "stop_loss": ticket.stop_loss,
                         "take_profit": ticket.take_profit, "intent": ticket.intent,
                         "trade_intent": ticket.trade_intent,
                         "exit_quote_preparation": None if exit_quotes is None else {
                             "quotes": dict(exit_quotes), "complete": ticket.instrument_id in exit_quotes},
                         "preparation": None if prepared is None else {
                             "started_at": prepared.started_at, "completed_at": prepared.completed_at,
                             "source": prepared.source, "quotes_complete": prepared.complete,
                             "statistics": dict(prepared.statistics),
                             "quotes": dict(prepared.quotes)}})

    def _record_broker_response(self, order: ManagedOrder) -> None:
        if self._store is None or order.broker_order_id is None:
            return
        status = self.order_manager.broker_status(order.client_order_id)
        response = {k: getattr(status, k) for k in status.__slots__} if hasattr(status, "__slots__") else \
            {"broker_order_id": order.broker_order_id}
        self._store.order_audit.record(
            order.client_order_id, broker_response=response)

    def _persist_transition(self, order: ManagedOrder, event: Any) -> None:
        self._store.orders.save_with_events(
            order, self.order_manager.events(order.client_order_id))

    def cancel(self, client_order_id: str, *, actor: str = "system") -> ManagedOrder:
        with self._submit_lock, self._execution_reservation():
            return self._cancel_locked(client_order_id, actor=actor)

    def _cancel_locked(self, client_order_id: str, *, actor: str) -> ManagedOrder:
        self.order_manager.sync(client_order_id)
        order = self.order_manager.cancel(client_order_id)
        order = self.order_manager.sync(client_order_id)
        self._record_broker_response(order)
        if self._store is not None:
            self._store.orders.save_with_events(
                order, self.order_manager.events(client_order_id))
            self._store.audit.append(actor, "ORDER_CANCEL_REQUESTED", "order", client_order_id,
                                     {"mode": self.mode.value})
        return order

    # ---- internals ----
    def _context(
        self, t: OrderTicket, inst: Instrument, now: datetime,
        quote: tuple[float, datetime] | None,
        prepared: PreparedEntry | None = None,
        exit_quotes: Mapping[str, PreparedQuote] | None = None,
    ) -> RiskContext:
        position = self.portfolio.positions().get(inst.instrument_id)
        orders = self.order_manager.orders()
        # A recovery-authorized identical resubmission must not reserve its own exposure twice.
        pending_retry = getattr(self.order_manager, "pending_safe_retry", None)
        retrying = pending_retry(t.client_order_id) if pending_retry is not None else None
        excluded = retrying.client_order_id if retrying is not None else None
        open_orders = tuple(
            o for o in self.order_manager.open_orders() if o.client_order_id != excluded)
        # Liquidity/correlation statistics are entry-only checks in RiskEngine.
        stats = dict(prepared.statistics) if t.intent is OrderIntent.ENTRY and prepared is not None else {}
        stats.setdefault("orders_last_minute",
                         sum(1 for o in orders if now - o.timestamp <= timedelta(minutes=1)))
        stats.setdefault("recent_order_keys", frozenset(
            order_key_for(o.instrument_id, o.side.value, o.signal_id, o.quantity) for o in open_orders))
        today = now.date()
        reserved_buy_quantity = sum(
            order.remaining_quantity
            for order in open_orders
            if order.instrument_id == inst.instrument_id and order.side is OrderSide.BUY)
        reserved_sell_quantity = sum(
            order.remaining_quantity
            for order in open_orders
            if order.instrument_id == inst.instrument_id and order.side is OrderSide.SELL)
        reserved_new_positions = {
            order.instrument_id for order in open_orders
            if order.instrument_id not in self.portfolio.positions()
        }
        if position is not None:
            current_quantity = position.quantity
            current_side = position.side
            if current_side is PositionSide.LONG:
                current_quantity = max(0, current_quantity - reserved_sell_quantity)
            else:
                current_quantity = max(0, current_quantity - reserved_buy_quantity)
        elif reserved_buy_quantity and reserved_sell_quantity:
            current_quantity = reserved_buy_quantity + reserved_sell_quantity
            current_side = (
                PositionSide.SHORT if t.side is OrderSide.BUY else PositionSide.LONG)
        elif reserved_buy_quantity:
            current_quantity = reserved_buy_quantity
            current_side = PositionSide.LONG
        elif reserved_sell_quantity:
            current_quantity = reserved_sell_quantity
            current_side = PositionSide.SHORT
        else:
            current_quantity = 0
            current_side = None
        instrument_rate = self.portfolio.rate_to_base(inst.currency)
        portfolio_state = self.portfolio.risk_state(
            inst.instrument_id, sector=self._sector_of(inst.instrument_id), **stats)
        allocation_account = self._allocation_account(
            inst, now, include_market_stats=False, exclude_order_id=excluded,
            exclude_signal_id=str(t.signal.signal_id) if t.signal is not None else None,
        ) if self._allocation_account is not None and t.intent is OrderIntent.ENTRY else None
        reservations = ((0.0, {}, 0.0, 0.0) if isinstance(allocation_account, dict) else None
                        ) if allocation_account is not None else self._open_order_reservations(
            instrument_id=inst.instrument_id,
            currency=inst.currency,
            sector=self._sector_of(inst.instrument_id),
            reference_quote=quote,
            now=now,
            exclude_client_order_id=excluded,
            prepared_quotes=(prepared.quotes if prepared is not None else
                             {iid: (q.price, q.timestamp) for iid, q in exit_quotes.items()}
                             if exit_quotes is not None else None),
        )
        if reservations is None:
            portfolio_state = replace(
                portfolio_state, gross_notional_exposure=float("inf"))
            reserved_current = 0.0
            reserved_cash = float("inf")
            reserved_sector = dict(portfolio_state.sector_exposure)
        else:
            reserved_total, reserved_sector_totals, reserved_current, reserved_cash = reservations
            reserved_sector = dict(portfolio_state.sector_exposure)
            for name, amount in reserved_sector_totals.items():
                reserved_sector[name] = reserved_sector.get(name, 0.0) + amount
        portfolio_state = replace(
            portfolio_state,
            gross_notional_exposure=(
                portfolio_state.gross_notional_exposure
                + (reserved_total if reservations is not None else 0.0)),
            sector_exposure=reserved_sector,
            current_position_notional=(
                portfolio_state.current_position_notional + reserved_current),
        )
        available_cash = max(
            0.0, self.portfolio.cash.get(inst.currency.upper(), 0.0) - reserved_cash / instrument_rate
            - (self.portfolio.short_cash_reserve(inst.currency)
               if t.intent is OrderIntent.ENTRY and self._sizing_limits is not None
               and self._sizing_limits.max_total_notional is not None else 0.0),
        )
        open_positions = len(self.portfolio.positions()) + len(reserved_new_positions)
        if isinstance(allocation_account, dict):
            allocated_risk = allocation_account["risk_state"]
            portfolio_state = replace(
                portfolio_state, gross_notional_exposure=allocated_risk.gross_notional_exposure,
                sector_exposure=allocated_risk.sector_exposure,
                current_position_notional=allocated_risk.current_position_notional,
            )
            available_cash = (0.0 if allocation_account["open_orders_for_instrument"]
                              else allocation_account["available_cash"] / instrument_rate)
            open_positions = allocation_account["open_positions"]
        return RiskContext(
            assessed_at=now,
            market_data_timestamp=quote[1] if quote else None,
            market_data_valid=quote is not None,
            reference_price=quote[0] if quote else None,
            available_cash=available_cash,
            estimated_fees=0.0,
            current_position_quantity=current_quantity,
            current_position_side=current_side,
            open_positions=open_positions,
            trades_today=self.portfolio.opening_trade_count(now) if self._count_opening_trades else sum(
                1 for f in self.portfolio.fills if f.timestamp.date() == today),
            intent=t.intent, stop_loss=t.stop_loss, take_profit=t.take_profit,
            signal=t.signal,
            portfolio=portfolio_state,
            trade_intent=coerce_trade_intent(t.trade_intent))

    def _open_order_reservations(
        self,
        *,
        instrument_id: str,
        currency: str,
        sector: str | None,
        reference_quote: tuple[float, datetime] | None,
        now: datetime,
        exclude_client_order_id: str | None = None,
        prepared_quotes: Mapping[str, tuple[float, datetime] | None] | None = None,
    ) -> tuple[float, dict[str, float], float, float] | None:
        total = 0.0
        sector_totals: dict[str, float] = {}
        current = 0.0
        cash = 0.0
        risk_limits = self._risk.limits
        max_age = risk_limits.max_market_data_age if risk_limits is not None else None
        for order in self.order_manager.open_orders():
            if order.client_order_id == exclude_client_order_id:
                continue
            order_instrument = self.instruments.get(order.instrument_id)
            if order_instrument is None:
                return None
            if order.limit_price is not None:
                price = order.limit_price
            else:
                quote = reference_quote if order.instrument_id == instrument_id \
                    else (prepared_quotes.get(order.instrument_id) if prepared_quotes is not None
                          else self._quotes(order.instrument_id))
                if quote is None:
                    return None
                age = now - quote[1]
                if age < timedelta(0) or (max_age is not None and age > max_age):
                    return None
                price = quote[0]
            rate = self.portfolio.rate_to_base(order_instrument.currency)
            notional = order.remaining_quantity * price * rate
            total += notional
            order_sector = self._sector_of(order.instrument_id) or "UNKNOWN"
            sector_totals[order_sector] = (
                sector_totals.get(order_sector, 0.0) + notional)
            if order.instrument_id == instrument_id:
                current += notional
            if order.side is OrderSide.BUY:
                cash += notional
        return total, sector_totals, current, cash

    def _persist(self, result: SubmissionResult, decision: RiskDecision, actor: str, action: str) -> None:
        if self._store is None or result.duplicate:
            return
        o = result.order
        self._store.risk_decisions.save(
            decision, {"client_order_id": o.client_order_id})
        self._store.orders.save_with_events(
            o, self.order_manager.events(o.client_order_id))
        self._store.audit.append(actor, action, "order", o.client_order_id, {
            "mode": self.mode.value, "status": o.status.value, "risk_decision_id": str(decision.decision_id),
            "risk_status": decision.status.value, "error": o.error})


def summarize_trades(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Headline statistics over stored trade rows (net_pnl in each trade's own currency)."""
    pnls = [float(r["net_pnl"]) for r in rows]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    return {
        "count": len(pnls),
        "net_pnl": sum(pnls),
        "win_rate": len(wins) / len(pnls) if pnls else None,
        "profit_factor": sum(wins) / -sum(losses) if losses else None,
        "expectancy": sum(pnls) / len(pnls) if pnls else None,
    }
