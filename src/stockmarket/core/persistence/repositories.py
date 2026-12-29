"""Repositories over the relational schema. Domain objects go in and out; secrets are refused."""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timezone, timedelta
from enum import Enum
from typing import Any, Callable, Iterable, Iterator, Mapping
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from .database import Database, SQLiteDatabase

_SECRET_MARKERS = ("api_key", "apikey", "secret", "password", "passwd", "token",
                   "authorization", "credential", "private_key")
GENESIS_HASH = "0" * 64


def _history_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100000:
        raise ValueError("history limit must be an integer in [1, 100000]")


def bounded_rows(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    _history_limit(limit)
    if len(rows) > limit:
        raise ValueError("HISTORY_LIMIT_EXCEEDED: reconciliation is incomplete")
    return rows


def _pages(fetch: Callable[[tuple[str, str] | None, int], list[dict[str, Any]]],
           identity: str, *, page_size: int, max_rows: int) -> Iterator[dict[str, Any]]:
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 1000 \
            or isinstance(max_rows, bool) or not isinstance(max_rows, int) or not 1 <= max_rows <= 100000:
        raise ValueError("invalid history pagination bounds")
    cursor = None
    count = 0
    while True:
        rows = fetch(cursor, min(page_size, max_rows - count + 1))
        if not rows:
            return
        for row in rows:
            key = (row["timestamp"], row[identity])
            if cursor is not None and key <= cursor:
                raise ValueError("HISTORY_ORDER_INVALID: replay cursor did not advance")
            cursor = key
            count += 1
            if count > max_rows:
                raise ValueError("HISTORY_LIMIT_EXCEEDED: reconciliation is incomplete")
            yield row
        cursor = (rows[-1]["timestamp"], rows[-1][identity])


class SecretInPayloadError(ValueError):
    """A payload key looks like a credential; credentials must never be persisted."""


def _encode(value: Any) -> Any:
    if isinstance(value, (UUID, date, datetime, time)):
        return value.isoformat() if not isinstance(value, UUID) else str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in fields(value)}
    raise TypeError(f"cannot serialize {type(value).__name__}")


def _check_keys(value: Any, path: str = "") -> None:
    if isinstance(value, Mapping):
        for key, inner in value.items():
            if any(m in str(key).lower() for m in _SECRET_MARKERS):
                raise SecretInPayloadError(
                    f"refusing to persist secret-like key '{path}{key}'")
            _check_keys(inner, f"{path}{key}.")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_keys(item, path)


def to_json(payload: Any) -> str:
    text = json.dumps(payload, sort_keys=True,
                      separators=(",", ":"), default=_encode)
    _check_keys(json.loads(text))
    return text


def ts(value: datetime | None) -> str | None:
    """Timezone-aware datetimes are stored as UTC ISO-8601 text."""
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def _opt(value: Any) -> str | None:
    return None if value is None else str(value)


def _intent_value(value: Any) -> str | None:
    return None if value is None else str(getattr(value, "value", value))


class _Repository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def _upsert(self, table: str, key: str, row: Mapping[str, Any]) -> None:
        cols = list(row)
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != key)
        self._db.execute(
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
            f"ON CONFLICT({key}) DO UPDATE SET {updates}",
            [row[c] for c in cols])


class ExecutionReservationRepository(_Repository):
    """A durable account-wide submission claim; expiry never permits automatic takeover."""

    def has_reservations(self) -> bool:
        return bool(self._db.query("SELECT 1 FROM execution_reservations LIMIT 1"))

    def acquire(self, account_id: str, owner_id: str, now: datetime) -> None:
        with self._db.transaction():
            self._db.execute(
                """INSERT INTO execution_reservations
                   (account_id, owner_id, state, acquired_at, lease_until)
                   VALUES (?, ?, 'ACTIVE', ?, ?) ON CONFLICT(account_id) DO NOTHING""",
                (account_id, owner_id, ts(now), ts(now + timedelta(minutes=5))))
            row = self._db.query(
                "SELECT owner_id FROM execution_reservations WHERE account_id = ?", (account_id,))[0]
            if row["owner_id"] != owner_id:
                raise ValueError("EXECUTION_RESERVED: account requires completion or reconciliation")

    def finish(self, account_id: str, owner_id: str, *, failed: bool) -> None:
        if failed:
            self._db.execute(
                """UPDATE execution_reservations SET state = 'RECOVERY_REQUIRED'
                   WHERE account_id = ? AND owner_id = ?""", (account_id, owner_id))
        else:
            self._db.execute(
                "DELETE FROM execution_reservations WHERE account_id = ? AND owner_id = ?",
                (account_id, owner_id))

    def recover(self, now: datetime) -> list[str]:
        with self._db.transaction():
            self.assert_recovery_allowed(now)
            rows = self._db.query("SELECT * FROM execution_reservations")
            for row in rows:
                self._db.execute(
                    """DELETE FROM execution_reservations
                       WHERE account_id = ? AND owner_id = ? AND state = ? AND lease_until = ?""",
                    (row["account_id"], row["owner_id"], row["state"], row["lease_until"]))
            return [row["account_id"] for row in rows]

    def assert_recovery_allowed(self, now: datetime) -> None:
        rows = self._db.query(
            "SELECT lease_until FROM execution_reservations WHERE state = 'ACTIVE'")
        if any(datetime.fromisoformat(row["lease_until"]) > now for row in rows):
            raise ValueError("EXECUTION_RESERVED: an account submission may still be active")


class InstrumentRepository(_Repository):
    def save(self, i: Any) -> None:
        self._upsert("instruments", "instrument_id", {
            "instrument_id": i.instrument_id, "symbol": i.symbol, "exchange": i.exchange,
            "market": i.market, "asset_class": i.asset_class.value, "currency": i.currency,
            "timezone": i.timezone, "tick_size": i.tick_size, "lot_size": i.lot_size,
            "trading_status": i.trading_status.value,
            "payload": to_json({
                "trading_hours": i.trading_hours, "price_precision": i.price_precision,
                "minimum_order_quantity": i.minimum_order_quantity, "shortable": i.shortable,
                "name": i.name, "country": i.country, "sector": i.sector,
                "industry": i.industry, "isin": i.isin, "figi": i.figi,
                "cusip": i.cusip, "mic": i.mic, "exchange_symbol": i.exchange_symbol,
                "provider_symbol": i.provider_symbol, "active": i.active,
                "tradable": i.tradable, "market_cap": i.market_cap}),
            "updated_at": ts(datetime.now(timezone.utc))})

    def get(self, instrument_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM instruments WHERE instrument_id = ?", (instrument_id,))
        return rows[0] if rows else None

    def list(self, market: str | None = None) -> list[dict[str, Any]]:
        if market:
            return self._db.query("SELECT * FROM instruments WHERE market = ? ORDER BY symbol", (market,))
        return self._db.query("SELECT * FROM instruments ORDER BY market, symbol")


class MarketDataMetadataRepository(_Repository):
    def save(self, provider: str, instrument_id: str, timeframe: str, *,
             first_timestamp: datetime | None, last_timestamp: datetime | None, row_count: int) -> None:
        self._upsert("market_data_metadata", "id", {
            "id": f"{provider}|{instrument_id}|{timeframe}", "provider": provider,
            "instrument_id": instrument_id, "timeframe": timeframe,
            "first_timestamp": ts(first_timestamp), "last_timestamp": ts(last_timestamp),
            "row_count": row_count, "updated_at": ts(datetime.now(timezone.utc))})

    def last_timestamp(self, provider: str, instrument_id: str, timeframe: str) -> str | None:
        rows = self._db.query("SELECT last_timestamp FROM market_data_metadata WHERE id = ?",
                              (f"{provider}|{instrument_id}|{timeframe}",))
        return rows[0]["last_timestamp"] if rows else None


class SignalRepository(_Repository):
    def get(self, signal_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM signals WHERE signal_id = ?", (signal_id,))
        return rows[0] if rows else None

    def save(self, s: Any) -> None:
        self._upsert("signals", "signal_id", {
            "signal_id": str(s.signal_id), "instrument_id": s.instrument_id, "symbol": s.symbol,
            "timestamp": ts(s.timestamp), "strategy": s.strategy, "side": s.side.value,
            "confidence": s.confidence,
            "payload": to_json({
                "entry_price": s.entry_price, "stop_loss": s.stop_loss, "take_profit": s.take_profit,
                "reward_risk": s.reward_risk, "expected_edge": s.expected_edge, "regime": s.regime,
                "reasons": s.reasons, "invalidation_conditions": s.invalidation_conditions,
                "intent": _intent_value(getattr(s, "intent", None))})})

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM signals ORDER BY timestamp DESC LIMIT ?", (limit,))


class RiskDecisionRepository(_Repository):
    def save(self, d: Any, inputs: Mapping[str, Any] | None = None) -> None:
        self._upsert("risk_decisions", "decision_id", {
            "decision_id": str(d.decision_id), "status": d.status.value, "reason": d.reason,
            "timestamp": ts(d.timestamp), "signal_id": _opt(d.signal_id), "order_id": _opt(d.order_id),
            "payload": to_json(inputs or {})})

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM risk_decisions ORDER BY timestamp DESC LIMIT ?", (limit,))

    def get(self, decision_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM risk_decisions WHERE decision_id = ?", (decision_id,))
        return rows[0] if rows else None


class StrategyDecisionRepository(_Repository):
    def get(self, decision_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM strategy_decisions WHERE decision_id = ?", (decision_id,))
        return rows[0] if rows else None

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM strategy_decisions ORDER BY timestamp DESC LIMIT ?", (limit,))

    def save(self, d: Any) -> None:
        self._upsert("strategy_decisions", "decision_id", {
            "decision_id": str(d.decision_id), "input_hash": d.input_hash,
            "instrument_id": d.instrument_id, "symbol": d.symbol, "strategy": d.strategy,
            "action": d.action.value, "confidence": d.confidence, "timestamp": ts(d.timestamp),
            "explanation": to_json(d.explanation)})


class OrderRepository(_Repository):
    def save(self, o: Any) -> None:
        self._upsert("orders", "client_order_id", {
            "client_order_id": o.client_order_id, "broker_order_id": o.broker_order_id,
            "instrument_id": o.instrument_id, "symbol": o.symbol, "side": o.side.value,
            "quantity": o.quantity, "order_type": o.order_type.value, "limit_price": o.limit_price,
            "stop_price": o.stop_price, "timestamp": ts(o.timestamp), "strategy": o.strategy,
            "signal_id": _opt(o.signal_id), "risk_decision_id": _opt(o.risk_decision_id),
            "status": o.status.value, "filled_quantity": o.filled_quantity,
            "average_fill_price": o.average_fill_price, "error": o.error,
            "trade_intent": _intent_value(getattr(o, "trade_intent", None)),
            "updated_at": ts(datetime.now(timezone.utc))})

    def save_with_events(self, order: Any, events: Iterable[Any]) -> None:
        """Order row plus its full transition history, atomically; replays are idempotent."""
        with self._db.transaction():
            self.save(order)
            for n, e in enumerate(events):
                self._upsert("order_events", "event_id", {
                    "event_id": f"{order.client_order_id}:{n}",
                    "client_order_id": order.client_order_id, "timestamp": ts(e.timestamp),
                    "from_status": e.from_status.value if e.from_status else None,
                    "to_status": e.to_status.value, "detail": e.detail,
                    "fill_quantity": e.fill_quantity, "fill_price": e.fill_price})

    def get(self, client_order_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM orders WHERE client_order_id = ?", (client_order_id,))
        return rows[0] if rows else None

    def all(self) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM orders ORDER BY timestamp")

    def execution_state(self, limit: int = 10000) -> list[dict[str, Any]]:
        _history_limit(limit)
        return bounded_rows(self._db.query(
            "SELECT client_order_id, status, filled_quantity, quantity, instrument_id, side, "
            "order_type, limit_price, stop_price, average_fill_price FROM orders "
            "ORDER BY client_order_id LIMIT ?", (limit + 1,)), limit)

    def iter_all(self, *, page_size: int = 500, max_rows: int = 100000) -> Iterator[dict[str, Any]]:
        def fetch(cursor: tuple[str, str] | None, limit: int) -> list[dict[str, Any]]:
            if cursor is None:
                return self._db.query(
                    "SELECT * FROM orders ORDER BY timestamp, client_order_id LIMIT ?", (limit,))
            return self._db.query(
                "SELECT * FROM orders WHERE (timestamp, client_order_id) > (?, ?) "
                "ORDER BY timestamp, client_order_id LIMIT ?", (*cursor, limit))
        revision = self._db.history_revision()
        expected = self._db.query("SELECT COUNT(*) AS count FROM orders")[0]["count"]
        _history_limit(max_rows)
        if expected > max_rows:
            raise ValueError("HISTORY_LIMIT_EXCEEDED: order recovery requires a validated checkpoint")
        count = 0
        for row in _pages(fetch, "client_order_id", page_size=page_size, max_rows=max_rows):
            count += 1
            yield row
        if count != expected or revision != self._db.history_revision():
            raise ValueError("HISTORY_SNAPSHOT_CHANGED: order replay is incomplete")

    def open_orders(self) -> list[dict[str, Any]]:
        return self._db.query(
            "SELECT * FROM orders WHERE status NOT IN ('FILLED','CANCELLED','REJECTED','FAILED') "
            "ORDER BY timestamp")

    def events(self, client_order_id: str) -> list[dict[str, Any]]:
        return bounded_rows(self._db.query(
            "SELECT * FROM order_events WHERE client_order_id = ? "
            "ORDER BY timestamp, event_id LIMIT 10001", (client_order_id,)), 10000)


class FillRepository(_Repository):
    def save(self, f: Any, client_order_id: str | None = None) -> str:
        order_id = client_order_id or getattr(f, "client_order_id", None)
        sequence = getattr(f, "fill_sequence", None)
        fill_id = (
            str(uuid5(NAMESPACE_URL, f"paper-fill:{order_id}:{sequence}"))
            if order_id is not None and sequence is not None
            else str(uuid4())
        )
        with self._db.transaction():
            self._upsert("fills", "fill_id", {
                "fill_id": fill_id, "client_order_id": order_id, "instrument_id": f.instrument_id,
                "side": f.side.value, "quantity": f.quantity, "price": f.price, "fee": f.fee,
                "slippage": f.slippage, "currency": f.currency, "realized_pnl": f.realized_pnl,
                "timestamp": ts(f.timestamp), "fill_sequence": sequence})
            self._db.execute(
                """INSERT INTO paper_feedback_fills (fill_id, ordinal)
                   SELECT ?, COALESCE(MAX(ordinal), 0) + 1 FROM paper_feedback_fills WHERE 1 = 1
                   ON CONFLICT(fill_id) DO NOTHING""", (fill_id,))
        return fill_id

    def all(self) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM fills ORDER BY timestamp")

    def execution_state(self, limit: int = 10000) -> list[dict[str, Any]]:
        _history_limit(limit)
        return bounded_rows(self._db.query(
            "SELECT client_order_id, fill_sequence, instrument_id, side, quantity, price, fee, "
            "slippage, currency, realized_pnl, timestamp FROM fills ORDER BY fill_id LIMIT ?",
            (limit + 1,)), limit)

    def iter_all(self, *, page_size: int = 500, max_rows: int = 100000) -> Iterator[dict[str, Any]]:
        revision = self._db.history_revision()
        expected = self._db.query("SELECT COUNT(*) AS count FROM fills")[0]["count"]
        _history_limit(max_rows)
        if expected > max_rows:
            raise ValueError("HISTORY_LIMIT_EXCEEDED: fill recovery requires a validated checkpoint")
        def fetch(cursor: tuple[str, str] | None, limit: int) -> list[dict[str, Any]]:
            if cursor is None:
                return self._db.query(
                    "SELECT f.* FROM fills f LEFT JOIN paper_feedback_fills p ON p.fill_id = f.fill_id "
                    "WHERE p.fill_id IS NULL ORDER BY f.timestamp, f.fill_id LIMIT ?", (limit,))
            return self._db.query(
                "SELECT f.* FROM fills f LEFT JOIN paper_feedback_fills p ON p.fill_id = f.fill_id "
                "WHERE p.fill_id IS NULL AND (f.timestamp, f.fill_id) > (?, ?) "
                "ORDER BY f.timestamp, f.fill_id LIMIT ?", (*cursor, limit))
        count = 0
        seen: set[tuple[str, str]] = set()
        # Match outcome-feedback ordering: legacy first, then durable execution ordinal.
        for row in _pages(fetch, "fill_id", page_size=page_size, max_rows=max_rows):
            key = (row["instrument_id"], row["timestamp"])
            if key in seen:
                raise ValueError("ambiguous same-time legacy fills: reconcile ordering before recovery")
            seen.add(key)
            count += 1
            yield row
        ordinal = 0
        while True:
            rows = self._db.query(
                "SELECT f.*, p.ordinal AS replay_ordinal FROM paper_feedback_fills p "
                "JOIN fills f ON f.fill_id = p.fill_id WHERE p.ordinal > ? "
                "ORDER BY p.ordinal LIMIT ?", (ordinal, min(page_size, max_rows - count + 1)))
            if not rows:
                if count != expected or revision != self._db.history_revision():
                    raise ValueError("HISTORY_SNAPSHOT_CHANGED: fill replay is incomplete")
                return
            for row in rows:
                if row["replay_ordinal"] != ordinal + 1:
                    raise ValueError("HISTORY_ORDINAL_GAP: fill replay is incomplete")
                ordinal = row["replay_ordinal"]
                count += 1
                if count > max_rows:
                    raise ValueError("HISTORY_LIMIT_EXCEEDED: reconciliation is incomplete")
                yield row
            ordinal = rows[-1]["replay_ordinal"]

    def for_position(self, instrument_id: str, opened_at: datetime,
                     limit: int = 1000) -> list[dict[str, Any]]:
        _history_limit(limit)
        rows = bounded_rows(self._db.query(
            "SELECT f.*, p.ordinal AS replay_ordinal FROM fills f "
            "LEFT JOIN paper_feedback_fills p ON p.fill_id = f.fill_id "
            "WHERE f.instrument_id = ? AND f.timestamp >= ? "
            "ORDER BY f.timestamp, p.ordinal, f.fill_id LIMIT ?",
            (instrument_id, ts(opened_at), limit + 1)), limit)
        legacy_stamps: set[str] = set()
        for row in rows:
            if row["replay_ordinal"] is None:
                if row["timestamp"] in legacy_stamps:
                    raise ValueError("ambiguous same-time legacy position fills")
                legacy_stamps.add(row["timestamp"])
        return rows

    def for_order(self, client_order_id: str) -> list[dict[str, Any]]:
        return bounded_rows(self._db.query(
            "SELECT * FROM fills WHERE client_order_id = ? ORDER BY fill_sequence, timestamp LIMIT ?",
            (client_order_id, 1001)), 1000)

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query(
            "SELECT * FROM fills ORDER BY timestamp DESC, fill_id DESC LIMIT ?", (limit,))


class PositionRepository(_Repository):
    def replace_all(self, positions: Iterable[Any], as_of: datetime) -> None:
        """Current-state table: the persisted set always equals the supplied set."""
        with self._db.transaction():
            self._db.execute("DELETE FROM positions")
            for p in positions:
                self._upsert("positions", "instrument_id", {
                    "instrument_id": p.instrument_id, "side": p.side.value, "quantity": p.quantity,
                    "average_entry_price": p.average_entry_price, "last_price": p.last_price,
                    "currency": p.currency, "sector": p.sector, "opened_at": ts(p.opened_at),
                    "updated_at": ts(as_of)})

    def all(self) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM positions ORDER BY instrument_id")


class PaperExecutionRepository(_Repository):
    """Durable local paper-executor state, keyed by the OrderManager client identity."""

    def get_by_client_order_id(self, client_order_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM paper_execution_orders WHERE client_order_id = ?",
            (client_order_id,))
        if rows:
            rows[0]["order_payload"] = json.loads(rows[0]["order_payload"])
            return rows[0]
        return None

    def lock_order(self, client_order_id: str) -> dict[str, Any] | None:
        suffix = " FOR UPDATE" if self._db.dialect == "postgresql" else ""
        rows = self._db.query(
            "SELECT status, filled_quantity FROM paper_execution_orders WHERE client_order_id = ?"
            + suffix, (client_order_id,))
        return rows[0] if rows else None

    def get_by_broker_order_id(self, broker_order_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM paper_execution_orders WHERE broker_order_id = ?",
            (broker_order_id,))
        if rows:
            rows[0]["order_payload"] = json.loads(rows[0]["order_payload"])
            return rows[0]
        return None

    def all(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT * FROM paper_execution_orders ORDER BY updated_at, client_order_id")
        for row in rows:
            row["order_payload"] = json.loads(row["order_payload"])
        return rows

    def save_order(
        self,
        *,
        client_order_id: str,
        broker_order_id: str,
        instrument_id: str,
        status: str,
        quantity: int,
        limit_price: float | None,
        stop_price: float | None,
        filled_quantity: int,
        average_fill_price: float | None,
        error: str | None,
        fill_events: int,
        order_payload: Mapping[str, Any],
    ) -> None:
        self._upsert("paper_execution_orders", "client_order_id", {
            "client_order_id": client_order_id,
            "broker_order_id": broker_order_id,
            "instrument_id": instrument_id,
            "status": status,
            "quantity": quantity,
            "limit_price": limit_price,
            "stop_price": stop_price,
            "filled_quantity": filled_quantity,
            "average_fill_price": average_fill_price,
            "error": error,
            "fill_events": fill_events,
            "order_payload": to_json(order_payload),
            "updated_at": ts(datetime.now(timezone.utc)),
        })

    def save_attempt(
        self,
        *,
        attempt_id: str,
        client_order_id: str,
        attempt_number: int,
        state: str,
        error: str | None = None,
    ) -> None:
        now = ts(datetime.now(timezone.utc))
        self._upsert("paper_execution_attempts", "attempt_id", {
            "attempt_id": attempt_id,
            "client_order_id": client_order_id,
            "attempt_number": attempt_number,
            "state": state,
            "error": error,
            "created_at": now,
            "updated_at": now,
        })

    def attempts(self, client_order_id: str) -> list[dict[str, Any]]:
        return self._db.query(
            """SELECT * FROM paper_execution_attempts
               WHERE client_order_id = ? ORDER BY attempt_number""",
            (client_order_id,))

    def transaction(self):
        return self._db.transaction()


class TradeRepository(_Repository):
    def save(self, t: Any, *, run_id: str, strategy: str) -> str:
        trade_id = str(uuid4())
        self._upsert("trades", "trade_id", {
            "trade_id": trade_id, "run_id": run_id, "strategy": strategy,
            "instrument_id": t.instrument_id, "side": t.side.value, "quantity": t.quantity,
            "entry_time": ts(t.entry_time), "exit_time": ts(t.exit_time),
            "entry_price": t.entry_price, "exit_price": t.exit_price, "gross_pnl": t.gross_pnl,
            "fees": t.fees, "net_pnl": t.net_pnl, "exit_reason": t.exit_reason})
        return trade_id

    def for_run(self, run_id: str) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM trades WHERE run_id = ? ORDER BY entry_time", (run_id,))

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM trades ORDER BY exit_time DESC LIMIT ?", (limit,))


class PnLRepository(_Repository):
    def snapshot(self, portfolio: Any, timestamp: datetime,
                 snapshot_id: str | None = None) -> str:
        snapshot_id = snapshot_id or str(uuid4())
        if self._db.query(
                "SELECT 1 FROM pnl_snapshots WHERE snapshot_id = ?", (snapshot_id,)):
            return snapshot_id
        self._upsert("pnl_snapshots", "snapshot_id", {
            "snapshot_id": snapshot_id, "timestamp": ts(timestamp),
            "base_currency": portfolio.base_currency, "equity": portfolio.equity,
            "realized_pnl": portfolio.realized_pnl, "unrealized_pnl": portfolio.unrealized_pnl,
            "fees": portfolio.fees, "drawdown": portfolio.drawdown,
            "daily_pnl": portfolio.daily_pnl, "monthly_pnl": portfolio.monthly_pnl})
        return snapshot_id

    def latest(self) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM pnl_snapshots ORDER BY timestamp DESC LIMIT 1")
        return rows[0] if rows else None

    def recent(self, limit: int = 500) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM pnl_snapshots ORDER BY timestamp DESC LIMIT ?", (limit,))


class NewsRepository(_Repository):
    def analyses_by_id(self, ids: Iterable[str]) -> list[dict[str, Any]]:
        found = []
        for analysis_id in ids:
            found += self._db.query(
                "SELECT * FROM ai_analyses WHERE analysis_id = ?", (analysis_id,))
        return found

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM news_events ORDER BY timestamp DESC LIMIT ?", (limit,))

    def recent_analyses(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM ai_analyses ORDER BY analyzed_at DESC LIMIT ?", (limit,))

    def save_event(self, e: Any) -> None:
        self._upsert("news_events", "event_id", {
            "event_id": str(e.event_id), "timestamp": ts(e.timestamp), "symbol": e.symbol,
            "source": e.source, "headline": e.headline, "event_type": e.event_type.value,
            "sentiment": e.sentiment.value,
            "payload": to_json({
                "content": e.content, "reference": e.reference,
                "sentiment_confidence": e.sentiment_confidence, "market_impact": e.market_impact,
                "relevance": e.relevance, "affected_sector": e.affected_sector,
                "affected_market": e.affected_market, "provider_event_id": e.provider_event_id})})

    def save_analysis(self, a: Any) -> None:
        self._upsert("ai_analyses", "analysis_id", {
            "analysis_id": str(a.analysis_id), "event_id": str(a.event_id),
            "analyzed_at": ts(a.analyzed_at), "analyzer": a.analyzer,
            "payload": to_json({
                "summary": a.summary, "event_type": a.event_type, "sentiment": a.sentiment,
                "sentiment_confidence": a.sentiment_confidence, "market_impact": a.market_impact,
                "relevance": a.relevance, "key_points": a.key_points, "risks": a.risks})})


class SystemEventRepository(_Repository):
    def record(self, component: str, severity: str, message: str, *, timestamp: datetime | None = None,
               correlation_id: str | None = None, payload: Mapping[str, Any] | None = None) -> str:
        event_id = str(uuid4())
        self._upsert("system_events", "event_id", {
            "event_id": event_id, "timestamp": ts(timestamp or datetime.now(timezone.utc)),
            "component": component, "severity": severity, "message": message,
            "correlation_id": correlation_id, "payload": to_json(payload or {})})
        return event_id

    def recent(self, limit: int = 100, severity: str | None = None) -> list[dict[str, Any]]:
        if severity:
            return self._db.query("SELECT * FROM system_events WHERE severity = ? ORDER BY timestamp DESC LIMIT ?",
                                  (severity, limit))
        return self._db.query("SELECT * FROM system_events ORDER BY timestamp DESC LIMIT ?", (limit,))


class AuditRepository(_Repository):
    """Append-only and hash-chained, so edits or deletions of past entries are detectable."""

    def append(self, actor: str, action: str, entity_type: str, entity_id: str,
               payload: Mapping[str, Any] | None = None, *, timestamp: datetime | None = None) -> int:
        body = to_json(payload or {})
        stamp = ts(timestamp or datetime.now(timezone.utc))
        event_id = str(uuid4())
        with self._db.transaction():
            last = self._db.query(
                "SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1")
            seq = (last[0]["seq"] + 1) if last else 1
            prev = last[0]["hash"] if last else GENESIS_HASH
            digest = self._digest(prev, seq, event_id, stamp,
                                  actor, action, entity_type, entity_id, body)
            self._db.execute(
                "INSERT INTO audit_log (seq, event_id, timestamp, actor, action, entity_type, entity_id, "
                "payload, prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, event_id, stamp, actor, action, entity_type, entity_id, body, prev, digest))
        return seq

    @staticmethod
    def _digest(prev: str, *parts: Any) -> str:
        return hashlib.sha256(json.dumps([prev, *parts]).encode("utf-8")).hexdigest()

    def entries(self, entity_id: str | None = None) -> list[dict[str, Any]]:
        if entity_id:
            return self._db.query("SELECT * FROM audit_log WHERE entity_id = ? ORDER BY seq", (entity_id,))
        return self._db.query("SELECT * FROM audit_log ORDER BY seq")

    def latest(self, actions: Iterable[str]) -> dict[str, Any] | None:
        names = list(actions)
        rows = self._db.query(
            f"SELECT * FROM audit_log WHERE action IN ({', '.join('?' for _ in names)}) ORDER BY seq DESC LIMIT 1",
            names)
        return rows[0] if rows else None

    def verify_chain(self) -> list[str]:
        """Return a description of every inconsistency found (empty means intact)."""
        problems, prev, expected = [], GENESIS_HASH, 1
        for r in self.entries():
            if r["seq"] != expected:
                problems.append(f"sequence gap before seq {r['seq']}")
                expected = r["seq"]
            digest = self._digest(prev, r["seq"], r["event_id"], r["timestamp"], r["actor"], r["action"],
                                  r["entity_type"], r["entity_id"], r["payload"])
            if r["prev_hash"] != prev or r["hash"] != digest:
                problems.append(f"hash mismatch at seq {r['seq']}")
            prev, expected = r["hash"], expected + 1
        return problems


class StrategyConfigRepository(_Repository):
    def save(self, c: Any) -> None:
        with self._db.transaction():
            self._db.execute(
                "DELETE FROM strategy_configs WHERE strategy_name = ? AND parameter_version = ?",
                (c.strategy_name, c.parameter_version))
            self._db.execute(
                "INSERT INTO strategy_configs (strategy_name, parameter_version, strategy_version, parameters_hash, "
                "parameters, validation_start, validation_end, validation_summary, proposed_by, created_at, status, "
                "approved_at, approved_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (c.strategy_name, c.parameter_version, c.strategy_version, c.parameters_hash, to_json(c.parameters),
                 c.validation_period[0].isoformat(
                ), c.validation_period[1].isoformat(),
                    to_json(c.validation_summary), c.proposed_by, ts(
                     c.created_at), c.status.value,
                    ts(c.approved_at), c.approved_by))

    def load_all(self) -> list[Any]:
        from ..learning import ConfigStatus, LiveStrategyConfig

        out = []
        for r in self._db.query("SELECT * FROM strategy_configs ORDER BY strategy_name, parameter_version"):
            out.append(LiveStrategyConfig(
                r["strategy_name"], r["strategy_version"], r["parameter_version"], json.loads(
                    r["parameters"]),
                r["parameters_hash"], (date.fromisoformat(
                    r["validation_start"]), date.fromisoformat(r["validation_end"])),
                json.loads(r["validation_summary"]), r["proposed_by"], datetime.fromisoformat(
                    r["created_at"]),
                ConfigStatus(r["status"]),
                datetime.fromisoformat(r["approved_at"]) if r["approved_at"] else None, r["approved_by"]))
        return out


class OrderAuditRepository(_Repository):
    """Decision inputs per order; sections arrive at different times and are merged."""

    _JSON = ("market_data", "technical_signals", "news_signals", "ai_analysis_ids", "sizing",
             "risk_inputs", "broker_response")
    _TEXT = ("strategy_decision_id", "exit_reason", "data_reference")

    def record(self, client_order_id: str, **sections: Any) -> None:
        unknown = set(sections) - set(self._JSON) - set(self._TEXT)
        if unknown:
            raise ValueError(f"unknown audit sections: {sorted(unknown)}")
        with self._db.transaction():
            rows = self._db.query(
                "SELECT * FROM order_audit WHERE client_order_id = ?", (client_order_id,))
            row = dict(rows[0]) if rows else {
                c: None for c in (*self._JSON, *self._TEXT)}
            for name, value in sections.items():
                if value is None:
                    continue
                row[name] = to_json(
                    value) if name in self._JSON else str(value)
            row["client_order_id"] = client_order_id
            row["updated_at"] = ts(datetime.now(timezone.utc))
            self._upsert("order_audit", "client_order_id", row)

    def get(self, client_order_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM order_audit WHERE client_order_id = ?", (client_order_id,))
        if not rows:
            return None
        out = dict(rows[0])
        for name in self._JSON:
            out[name] = json.loads(out[name]) if out[name] else None
        return out


class ExecutionRecordRepository(_Repository):
    """Which strategy version, parameters, regime and data produced each order."""

    def save(self, *, client_order_id: str, mode: str, strategy_name: str, strategy_version: str,
             parameter_version: int | None, parameters_hash: str | None, signal_id: Any,
             market_regime: str | None, data_timestamp: datetime | None, decision_timestamp: datetime,
             versioned: bool, timeframe: str | None = None) -> None:
        self._upsert("execution_records", "client_order_id", {
            "client_order_id": client_order_id, "mode": mode, "strategy_name": strategy_name,
            "strategy_version": strategy_version, "parameter_version": parameter_version,
            "parameters_hash": parameters_hash, "signal_id": _opt(signal_id), "market_regime": market_regime,
            "data_timestamp": ts(data_timestamp), "decision_timestamp": ts(decision_timestamp),
            "versioned": 1 if versioned else 0, "timeframe": timeframe})

    def paper_test_stats(self) -> dict[str, int]:
        """Evidence that the strategy ran in paper mode: filled paper orders and distinct decision days."""
        rows = self._db.query(
            "SELECT COUNT(*) AS filled, COUNT(DISTINCT SUBSTR(e.decision_timestamp, 1, 10)) AS days "
            "FROM execution_records e JOIN orders o ON o.client_order_id = e.client_order_id "
            "WHERE e.mode = 'PAPER' AND o.status = 'FILLED'")
        return {"filled_orders": int(rows[0]["filled"]), "trading_days": int(rows[0]["days"])}

    def for_order(self, client_order_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM execution_records WHERE client_order_id = ?", (client_order_id,))
        return rows[0] if rows else None

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query("SELECT * FROM execution_records ORDER BY decision_timestamp DESC LIMIT ?", (limit,))


class ScannerRunRepository(_Repository):
    """Durable scanner runs and candidate audit data, isolated from order persistence."""

    def save_scan(self, result: Any, *, candidates: Iterable[Any] | None = None) -> None:
        candidate_rows = tuple(result.candidates if candidates is None else candidates)
        with self._db.transaction():
            self._db.execute(
                """INSERT INTO scanner_runs
                   (scan_id, universe_id, markets, mode, started_at, completed_at, status,
                    requested_count, evaluated_count, accepted_count, rejected_count,
                    failed_count, failure_summary, payload, as_of)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    result.scan_id, result.universe_id, to_json(result.markets),
                    result.mode.value,
                    ts(result.started_at), ts(result.completed_at), result.status.value,
                    result.requested_count, result.evaluated_count, result.accepted_count,
                    result.rejected_count, result.failed_count, to_json(result.failure_summary),
                    to_json({"scan_id": result.scan_id, "universe_id": result.universe_id,
                             "mode": result.mode, "status": result.status}),
                    ts(result.as_of or result.started_at),
                ),
            )
            accepted_ids = {
                candidate.instrument_id for candidate in candidate_rows
                if not candidate.rejection_reasons and not candidate.evaluation_failed
            }
            selected_ids = {candidate.instrument_id for candidate in result.candidates}
            for candidate in candidate_rows:
                self._db.execute(
                    """INSERT INTO scanner_candidates
                       (scan_id, instrument_id, accepted, selected, score, data_timestamp,
                        quality_status, payload)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        result.scan_id, candidate.instrument_id,
                        1 if candidate.instrument_id in accepted_ids else 0,
                        1 if candidate.instrument_id in selected_ids else 0,
                        candidate.preliminary_score, ts(candidate.data_timestamp),
                        candidate.data_quality.value, to_json(candidate),
                    ),
                )

    def get(self, scan_id: str) -> dict[str, Any] | None:
        rows = self._db.query("SELECT * FROM scanner_runs WHERE scan_id = ?", (scan_id,))
        if not rows:
            return None
        row = rows[0]
        row["markets"] = json.loads(row["markets"])
        row["failure_summary"] = json.loads(row["failure_summary"])
        row["payload"] = json.loads(row["payload"])
        return row

    def candidates(
        self,
        scan_id: str,
        *,
        accepted_only: bool = False,
        selected_only: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be non-negative")
        sql = (
            "SELECT instrument_id, accepted, selected, score, data_timestamp, quality_status, payload "
            "FROM scanner_candidates WHERE scan_id = ?"
        )
        if accepted_only:
            sql += " AND accepted = 1"
        if selected_only:
            sql += " AND selected = 1"
        rows = self._db.query(
            sql + " ORDER BY selected DESC, accepted DESC, score DESC, instrument_id LIMIT ? OFFSET ?",
            (scan_id, limit, offset),
        )
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows


class CandidateResearchRepository(_Repository):
    """Persist source evidence separately from scanner and execution records."""

    def save_run(self, run: Any, snapshots: Iterable[Any]) -> None:
        run_row = (run.run_id, run.scan_id, ts(run.as_of), ts(run.created_at), run.status,
                   run.requested_count, run.completed_count, run.failed_count,
                   to_json(run.failure_summary), to_json(run))
        snapshot_rows = []
        evidence_rows = []
        for snapshot in snapshots:
            snapshot_rows.append((snapshot.snapshot_id, snapshot.run_id, snapshot.instrument_id,
                                  snapshot.scanner_rank, snapshot.scanner_score, ts(snapshot.as_of),
                                  snapshot.status, to_json(snapshot)))
            evidence_rows.extend(
                (item.evidence_id, snapshot.snapshot_id, item.component, ts(item.observed_at),
                 ts(item.retrieved_at), item.source, item.quality.value, to_json(item))
                for item in snapshot.evidence
            )
        with self._db.transaction():
            self._db.execute(
                """INSERT INTO research_runs
                   (run_id, scan_id, as_of, created_at, status, requested_count,
                    completed_count, failed_count, failure_summary, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                run_row,
            )
            self._db.execute_many(
                """INSERT INTO research_snapshots
                   (snapshot_id, run_id, instrument_id, scanner_rank, scanner_score,
                    as_of, status, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                snapshot_rows,
            )
            self._db.execute_many(
                """INSERT INTO research_evidence
                   (evidence_id, snapshot_id, component, observed_at,
                    retrieved_at, source, quality, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                evidence_rows,
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM research_runs WHERE run_id = ?", (run_id,))
        if not rows:
            return None
        row = rows[0]
        for name in ("failure_summary", "payload"):
            row[name] = json.loads(row[name])
        return row

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM research_snapshots WHERE snapshot_id = ?", (snapshot_id,))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        return row

    def snapshot_for_instrument(
        self, run_id: str, instrument_id: str,
    ) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT snapshot_id FROM research_snapshots
               WHERE run_id = ? AND instrument_id = ?""",
            (run_id, instrument_id))
        return self.get_snapshot(rows[0]["snapshot_id"]) if rows else None

    def snapshots(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT snapshot_id, instrument_id, scanner_rank, scanner_score, "
            "as_of, status, payload FROM research_snapshots "
            "WHERE run_id = ? ORDER BY scanner_rank",
            (run_id,))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def evidence(self, snapshot_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT evidence_id, component, observed_at, retrieved_at, source, "
            "quality, payload FROM research_evidence WHERE snapshot_id = ? "
            "ORDER BY component, observed_at",
            (snapshot_id,))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def save_opportunity(self, opportunity: Any, *, decision: Mapping[str, Any] | None = None) -> None:
        assessment = opportunity.assessment
        with self._db.transaction():
            self._db.execute(
                """INSERT INTO ai_research_assessments
                   (assessment_id, snapshot_id, status, provider, model_version,
                    prompt_version, schema_version, assessed_at, strategy_valid,
                    recommended_strategy, error, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (assessment.assessment_id, assessment.snapshot_id,
                 assessment.status.value, assessment.provider,
                 assessment.model_version, assessment.prompt_version,
                 assessment.schema_version, ts(assessment.assessed_at),
                 int(assessment.recommended_strategy is not None),
                 assessment.recommended_strategy, assessment.error,
                 to_json(assessment)),
            )
            ranking_score = (
                opportunity.ranking.score if opportunity.ranking is not None else None)
            self._db.execute(
                """INSERT INTO research_opportunities
                   (opportunity_id, assessment_id, state, ranking_score,
                    lifecycle, created_at, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (opportunity.opportunity_id, assessment.assessment_id,
                 opportunity.state.value, ranking_score,
                 to_json(opportunity.lifecycle), ts(opportunity.created_at),
                 to_json(opportunity)),
            )
            if decision is not None:
                 ProspectiveRepository(self._db).save_decision(decision)

    def get_assessment(self, assessment_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM ai_research_assessments WHERE assessment_id = ?",
            (assessment_id,),
        )
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        opportunities = self._db.query(
            """SELECT opportunity_id, state, ranking_score, lifecycle,
                      created_at, payload
               FROM research_opportunities WHERE assessment_id = ?""",
            (assessment_id,),
        )
        if opportunities:
            opportunity = opportunities[0]
            opportunity["lifecycle"] = json.loads(opportunity["lifecycle"])
            opportunity["payload"] = json.loads(opportunity["payload"])
            row["opportunity"] = opportunity
        return row

    def opportunity_for_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT o.payload
               FROM research_opportunities o
               JOIN ai_research_assessments a ON a.assessment_id = o.assessment_id
               WHERE a.snapshot_id = ?
               ORDER BY a.assessed_at DESC, a.assessment_id DESC
               LIMIT 1""",
            (snapshot_id,))
        return json.loads(rows[0]["payload"]) if rows else None

    def get_opportunity(self, opportunity_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM research_opportunities WHERE opportunity_id = ?",
            (opportunity_id,),
        )
        if not rows:
            return None
        row = rows[0]
        row["lifecycle"] = json.loads(row["lifecycle"])
        row["payload"] = json.loads(row["payload"])
        return row

    def list_opportunities(
        self, *, limit: int = 100, offset: int = 0,
    ) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        rows = self._db.query(
            """SELECT opportunity_id, assessment_id, state, ranking_score,
                      lifecycle, created_at, payload
               FROM research_opportunities
               ORDER BY CASE WHEN ranking_score IS NULL THEN 1 ELSE 0 END,
                        ranking_score DESC, created_at DESC, opportunity_id
               LIMIT ? OFFSET ?""",
            (limit, offset),
        )
        for row in rows:
            row["lifecycle"] = json.loads(row["lifecycle"])
            row["payload"] = json.loads(row["payload"])
        return rows


class ProposalSubmissionRepository(_Repository):
    """Durable, one-shot claim and outcome for an accepted research proposal."""

    def get(self, proposal_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM proposal_submissions WHERE proposal_id = ?",
            (proposal_id,))
        return rows[0] if rows else None

    def begin(
        self,
        *,
        proposal_id: str,
        client_order_id: str,
        operator: str,
        sizing_mode: str,
        quantity: int | None,
        proposal_as_of: datetime,
        generated_at: datetime,
        proposal_payload: Any,
    ) -> bool:
        with self._db.transaction():
            if self.get(proposal_id) is not None:
                return False
            now = ts(datetime.now(timezone.utc))
            self._db.execute(
                """INSERT INTO proposal_submissions
                   (proposal_id, client_order_id, state, operator, sizing_mode,
                    quantity, proposal_as_of, generated_at, proposal_payload,
                    error, created_at, updated_at)
                   VALUES (?, ?, 'SUBMITTING', ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
                (proposal_id, client_order_id, operator, sizing_mode, quantity,
                 ts(proposal_as_of), ts(generated_at), to_json(proposal_payload),
                 now, now),
            )
            return True

    def retry(self, proposal_id: str) -> bool:
        with self._db.transaction():
            current = self.get(proposal_id)
            if current is None or current["state"] != "RETRYABLE":
                return False
            self._db.execute(
                """UPDATE proposal_submissions
                   SET state = 'SUBMITTING', error = NULL, updated_at = ?
                   WHERE proposal_id = ?""",
                (ts(datetime.now(timezone.utc)), proposal_id))
            return True

    def finish(
        self,
        proposal_id: str,
        *,
        state: str,
        quantity: int | None,
        error: str | None,
    ) -> None:
        with self._db.transaction():
            self._db.execute(
                """UPDATE proposal_submissions
                   SET state = ?, quantity = ?, error = ?, updated_at = ?
                   WHERE proposal_id = ?""",
                (state, quantity, error, ts(datetime.now(timezone.utc)),
                 proposal_id),
            )

    def for_order(self, client_order_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM proposal_submissions WHERE client_order_id = ?",
            (client_order_id,))
        if not rows:
            return None
        row = rows[0]
        row["proposal_payload"] = json.loads(row["proposal_payload"])
        return row

    def set_state(
        self,
        proposal_id: str,
        *,
        state: str,
        error: str | None = None,
    ) -> None:
        with self._db.transaction():
            self._db.execute(
                """UPDATE proposal_submissions
                   SET state = ?, error = ?, updated_at = ?
                   WHERE proposal_id = ?""",
                (state, error, ts(datetime.now(timezone.utc)), proposal_id))

    def incomplete(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT * FROM proposal_submissions
               WHERE state = 'SUBMITTING' ORDER BY created_at, proposal_id""")
        for row in rows:
            row["proposal_payload"] = json.loads(row["proposal_payload"])
        return rows

    def terminal_order_matches(self) -> list[dict[str, Any]]:
        return self._db.query(
            """SELECT s.proposal_id, s.client_order_id, s.state, o.status, o.error,
                      o.filled_quantity,
                      (SELECT COALESCE(SUM(f.quantity), 0) FROM fills f
                       WHERE f.client_order_id = o.client_order_id) AS durable_fill_quantity
               FROM proposal_submissions s
               JOIN trade_proposals p ON p.proposal_id = s.proposal_id
               JOIN orders o ON o.client_order_id = s.client_order_id
                            AND o.signal_id = p.signal_id
                            AND o.instrument_id = p.instrument_id
                            AND o.side = p.side
               WHERE o.status IN ('FILLED', 'CANCELLED', 'REJECTED', 'FAILED')
               ORDER BY s.created_at, s.proposal_id""")


class AutonomousResearchRepository(_Repository):
    """Durable idempotency and per-candidate checkpoints for research-only runs."""

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM autonomous_research_runs WHERE run_id = ?", (run_id,))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        return row

    def get_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM autonomous_research_runs WHERE idempotency_key = ?",
            (idempotency_key,))
        if not rows:
            return None
        return self.get_run(rows[0]["run_id"])

    def create_run(
        self, *, run_id: str, idempotency_key: str, request_hash: str,
        as_of: datetime, now: datetime, payload: Mapping[str, Any],
    ) -> None:
        with self._db.transaction():
            self._db.execute(
                """INSERT INTO autonomous_research_runs
                   (run_id, idempotency_key, request_hash, status, stage,
                    created_at, updated_at, as_of, payload)
                   VALUES (?, ?, ?, 'RUNNING', 'CREATED', ?, ?, ?, ?)""",
                (run_id, idempotency_key, request_hash, ts(now), ts(now),
                 ts(as_of), to_json(payload)))

    def update_run(
        self, run_id: str, *, status: str, stage: str, now: datetime,
        payload: Mapping[str, Any],
    ) -> None:
        self._db.execute(
            """UPDATE autonomous_research_runs
               SET status = ?, stage = ?, updated_at = ?, payload = ?
               WHERE run_id = ?""",
            (status, stage, ts(now), to_json(payload), run_id))

    def save_candidate(
        self, run_id: str, instrument_id: str, *, stage: str,
        now: datetime, payload: Mapping[str, Any], snapshot_id: str | None = None,
        opportunity_id: str | None = None, error: str | None = None,
    ) -> None:
        self._db.execute(
            """INSERT INTO autonomous_research_candidates
               (run_id, instrument_id, stage, snapshot_id, opportunity_id,
                error, updated_at, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (run_id, instrument_id) DO UPDATE SET
                 stage = excluded.stage, snapshot_id = excluded.snapshot_id,
                 opportunity_id = excluded.opportunity_id, error = excluded.error,
                 updated_at = excluded.updated_at, payload = excluded.payload""",
            (run_id, instrument_id, stage, snapshot_id, opportunity_id,
             error, ts(now), to_json(payload)))

    def candidates(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT * FROM autonomous_research_candidates
               WHERE run_id = ? ORDER BY instrument_id""", (run_id,))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def get_candidate(
        self, run_id: str, candidate_id: str,
    ) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT * FROM autonomous_research_candidates
               WHERE run_id = ? AND (instrument_id = ? OR opportunity_id = ?)""",
            (run_id, candidate_id, candidate_id))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        return row


class SignalGenerationRepository(_Repository):
    """Persist deterministic signal results and provenance with database idempotency."""

    def get_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM generated_strategy_signals WHERE idempotency_key = ?",
            (idempotency_key,))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        return row

    def latest_for_candidate(
        self, run_id: str, candidate_id: str, *, execution_only: bool = False,
    ) -> dict[str, Any] | None:
        query = """SELECT * FROM generated_strategy_signals
                   WHERE run_id = ? AND candidate_id = ?
                   ORDER BY generated_at DESC, generation_id DESC"""
        if not execution_only:
            query += " LIMIT 1"
        for row in self._db.query(query, (run_id, candidate_id)):
            row["payload"] = json.loads(row["payload"])
            if not execution_only or (row["status"] == "SIGNAL_GENERATED"
                                      and not row["payload"].get("research_only")):
                return row
        return None

    def get_by_signal(self, signal_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT * FROM generated_strategy_signals
               WHERE signal_id = ? AND status = 'SIGNAL_GENERATED'""",
            (signal_id,))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        return row

    def save_result(
        self,
        *,
        generation_id: str,
        idempotency_key: str,
        run_id: str,
        candidate_id: str,
        opportunity_id: str,
        snapshot_id: str,
        instrument_id: str,
        strategy_name: str,
        strategy_version: str,
        evaluation_as_of: datetime,
        data_timestamp: datetime | None,
        input_fingerprint: str,
        status: str,
        reason: str | None,
        signal: Any | None,
        generated_at: datetime,
        payload: Mapping[str, Any],
        previous_watch_generation_id: str | None = None,
    ) -> dict[str, Any]:
        with self._db.transaction():
            if status not in {"SIGNAL_GENERATED", "REJECTED"}:
                raise ValueError("unsupported signal generation status")
            existing = self.get_by_key(idempotency_key)
            if existing is not None:
                existing["payload"]["duplicate"] = True
                return existing
            if status == "SIGNAL_GENERATED":
                if signal is None:
                    raise ValueError("SIGNAL_GENERATED requires a domain signal")
                candidate_rows = self._db.query(
                    """SELECT payload, stage FROM autonomous_research_candidates
                       WHERE run_id = ? AND instrument_id = ?""",
                    (run_id, candidate_id))
                research_only = payload.get("research_only") is True
                allowed_stages = ({"STRATEGY_SELECTED", "SIGNAL_GENERATED"}
                                  if research_only or previous_watch_generation_id else {"STRATEGY_SELECTED"})
                if not candidate_rows or candidate_rows[0]["stage"] not in allowed_stages:
                    raise RuntimeError(
                        "signal generation requires a STRATEGY_SELECTED candidate")
                candidate_payload = json.loads(candidate_rows[0]["payload"])
                if not research_only:
                    if previous_watch_generation_id is not None:
                        previous = candidate_payload.get("signal_generation") or {}
                        previous_bar = previous.get("provenance", {}).get("data_timestamp")
                        if (candidate_rows[0]["stage"] != "SIGNAL_GENERATED"
                                or previous.get("generation_id") != previous_watch_generation_id
                                or not previous_bar or data_timestamp is None
                                or data_timestamp <= datetime.fromisoformat(previous_bar)):
                            raise RuntimeError("breakout watch changed or has no new completed bar")
                    candidate_payload["stage"] = "SIGNAL_GENERATED"
                    candidate_payload["signal_generation"] = payload
                    self._db.execute(
                        """UPDATE autonomous_research_candidates
                           SET stage = 'SIGNAL_GENERATED', updated_at = ?, payload = ?
                           WHERE run_id = ? AND instrument_id = ?
                             AND stage = ?""",
                        (ts(generated_at), to_json(candidate_payload),
                         run_id, candidate_id, candidate_rows[0]["stage"]))
                    claimed_candidate = self._db.query(
                        """SELECT payload, stage FROM autonomous_research_candidates
                           WHERE run_id = ? AND instrument_id = ?""",
                        (run_id, candidate_id))
                    if not claimed_candidate or claimed_candidate[0]["stage"] != "SIGNAL_GENERATED" \
                            or json.loads(claimed_candidate[0]["payload"]).get(
                                "signal_generation", {}).get("generation_id") \
                            != payload.get("generation_id"):
                        existing = self.get_by_key(idempotency_key)
                        if existing is not None:
                            existing["payload"]["duplicate"] = True
                            return existing
                        raise RuntimeError(
                            "candidate was claimed by a different signal evaluation")
                self._upsert("signals", "signal_id", {
                    "signal_id": str(signal.signal_id),
                    "instrument_id": signal.instrument_id,
                    "symbol": signal.symbol,
                    "timestamp": ts(signal.timestamp),
                    "strategy": signal.strategy,
                    "side": signal.side.value,
                    "confidence": signal.confidence,
                    "payload": to_json({
                        "entry_price": signal.entry_price,
                        "stop_loss": signal.stop_loss,
                        "take_profit": signal.take_profit,
                        "reward_risk": signal.reward_risk,
                        "expected_edge": signal.expected_edge,
                        "regime": signal.regime,
                        "reasons": signal.reasons,
                        "invalidation_conditions": signal.invalidation_conditions,
                        "intent": _intent_value(signal.intent),
                        "research_only": research_only,
                    }),
                })
            elif signal is not None:
                raise ValueError("REJECTED signal generation cannot include a signal")
            self._db.execute(
                """INSERT INTO generated_strategy_signals
                   (generation_id, idempotency_key, run_id, candidate_id,
                    opportunity_id, snapshot_id, instrument_id, strategy_name,
                    strategy_version, evaluation_as_of, data_timestamp,
                    input_fingerprint, status, reason, signal_id, generated_at,
                    payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(idempotency_key) DO NOTHING""",
                (generation_id, idempotency_key, run_id, candidate_id,
                 opportunity_id, snapshot_id, instrument_id, strategy_name,
                 strategy_version, ts(evaluation_as_of), ts(data_timestamp),
                 input_fingerprint, status, reason,
                 str(signal.signal_id) if signal is not None else None,
                 ts(generated_at), to_json(payload)))
            persisted = self.get_by_key(idempotency_key)
            if persisted is None:
                raise RuntimeError("signal generation result was not persisted")
            return persisted

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) \
                or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        rows = self._db.query(
            """SELECT * FROM generated_strategy_signals
               ORDER BY generated_at DESC, generation_id DESC LIMIT ?""", (limit,))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows


class TradeProposalRepository(_Repository):
    """Durable risk decisions and immutable, risk-approved proposal records."""

    def get_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM risk_evaluations WHERE idempotency_key = ?",
            (idempotency_key,))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        return row

    def get_by_signal(self, signal_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT e.*, p.payload AS proposal_payload
               FROM trade_proposals p
               JOIN risk_evaluations e ON e.evaluation_id = p.evaluation_id
               WHERE p.signal_id = ?""",
            (signal_id,))
        if not rows:
            return None
        row = rows[0]
        proposal = json.loads(row.pop("proposal_payload"))
        row["payload"] = json.loads(row["payload"])
        return {"evaluation": row, "payload": proposal}

    def get_by_id(self, proposal_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT p.*, e.status AS evaluation_status,
                      e.reason AS evaluation_reason,
                      e.evaluated_at AS evaluated_at,
                      e.payload AS evaluation_payload
               FROM trade_proposals p
               JOIN risk_evaluations e ON e.evaluation_id = p.evaluation_id
               WHERE p.proposal_id = ?""",
            (proposal_id,))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        row["evaluation_payload"] = json.loads(row["evaluation_payload"])
        return row

    def latest_for_signal_candidate(
        self, run_id: str, candidate_id: str,
    ) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT * FROM risk_evaluations
               WHERE run_id = ? AND candidate_id = ?
               ORDER BY evaluated_at DESC, evaluation_id DESC LIMIT 1""",
            (run_id, candidate_id))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        return row

    def has_approved_for_instrument(self, instrument_id: str) -> bool:
        return bool(self._db.query(
            "SELECT proposal_id FROM trade_proposals WHERE instrument_id = ? LIMIT 1",
            (instrument_id,)))

    def approved(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT proposal_id, instrument_id, side, sector, position_exposure, "
            "required_cash, payload FROM trade_proposals ORDER BY created_at, proposal_id")
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def save_result(
        self,
        *,
        evaluation_id: str,
        idempotency_key: str,
        decision: Any,
        run_id: str,
        candidate_id: str,
        signal_id: str,
        generation_id: str,
        evaluated_at: datetime,
        input_fingerprint: str,
        context: Mapping[str, Any],
        sizing: Any,
        proposal: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        with self._db.transaction():
            existing = self.get_by_key(idempotency_key)
            if existing is not None:
                existing["payload"]["duplicate"] = True
                return existing
            existing_proposal = self.get_by_signal(signal_id)
            if proposal is not None and existing_proposal is not None:
                existing_proposal["evaluation"]["payload"]["duplicate"] = True
                return existing_proposal["evaluation"]

            status = decision.status.value
            if proposal is not None and status != "APPROVED":
                raise ValueError("a rejected risk decision cannot create a TradeProposal")
            signal_summary = context.get("signal_summary", {})
            result = {
                "evaluation_id": evaluation_id,
                "status": (
                    "RISK_APPROVED" if status == "APPROVED" else "RISK_REJECTED"),
                "decision": decision,
                "risk_decision": decision,
                "reason": decision.reason,
                "rejection_reason": decision.reason if status == "REJECTED" else None,
                "signal_id": signal_id,
                "run_id": run_id,
                "candidate_id": candidate_id,
                "proposal_id": proposal.get("proposal_id") if proposal else None,
                "trade_proposal": proposal,
                "provenance": context,
                "input_fingerprint": input_fingerprint,
                "idempotency_key": idempotency_key,
                "sizing": sizing,
                "execution": "NOT_SUBMITTED",
                "order_id": None,
                "instrument_id": signal_summary.get("instrument_id"),
                "symbol": signal_summary.get("symbol"),
                "strategy": signal_summary.get("strategy"),
                "side": signal_summary.get("side"),
                "entry_price": signal_summary.get("entry_price"),
                "stop_price": signal_summary.get("stop_price"),
                "quantity": getattr(sizing, "quantity", 0),
            }
            entry = signal_summary.get("entry_price")
            stop = signal_summary.get("stop_price")
            quantity = getattr(sizing, "quantity", 0)
            fx_rate = context.get("fx_rate_to_account")
            equity = context.get("equity", 0.0)
            if proposal is None and all(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                for value in (entry, stop, quantity, fx_rate, equity)
            ) and quantity > 0 and equity > 0 and fx_rate > 0:
                risk_amount = abs(entry - stop) * fx_rate * quantity
                exposure = entry * fx_rate * quantity
                result.update({
                    "risk_amount": risk_amount,
                    "risk_percentage": risk_amount / equity,
                    "position_exposure": exposure,
                    "portfolio_exposure": (
                        float(context.get("gross_exposure", 0.0)) + exposure),
                })
            elif proposal is not None:
                result.update({
                    "risk_amount": proposal.get("risk_amount"),
                    "risk_percentage": proposal.get("risk_percentage"),
                    "position_exposure": proposal.get("position_exposure"),
                    "portfolio_exposure": proposal.get("portfolio_exposure"),
                })
            self._db.execute(
                """INSERT INTO risk_decisions
                   (decision_id, status, reason, timestamp, signal_id, order_id, payload)
                   VALUES (?, ?, ?, ?, ?, NULL, ?)""",
                (str(decision.decision_id), status, decision.reason,
                 ts(evaluated_at), signal_id,
                 to_json({"context": context, "sizing": sizing,
                          "proposal": proposal, "input_fingerprint": input_fingerprint})))
            self._db.execute(
                """INSERT INTO risk_evaluations
                   (evaluation_id, idempotency_key, run_id, candidate_id,
                    signal_id, generation_id, status, reason, evaluated_at,
                    proposal_id, input_fingerprint, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (evaluation_id, idempotency_key, run_id, candidate_id,
                 signal_id, generation_id, status, decision.reason or "",
                 ts(evaluated_at), proposal.get("proposal_id") if proposal else None,
                 input_fingerprint, to_json(result)))
            if proposal is not None:
                self._db.execute(
                    """INSERT INTO trade_proposals
                       (proposal_id, evaluation_id, idempotency_key, signal_id,
                        run_id, candidate_id, opportunity_id, snapshot_id,
                        generation_id, instrument_id, side, sector,
                        position_exposure, required_cash, created_at, payload)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (proposal["proposal_id"], evaluation_id, idempotency_key,
                     signal_id, run_id, candidate_id, proposal["opportunity_id"],
                     proposal["snapshot_id"], generation_id,
                     proposal["instrument_id"], proposal["side"], proposal.get("sector"),
                     proposal["position_exposure"], proposal["required_cash"],
                     ts(evaluated_at), to_json(proposal)))
            return {"payload": result, "duplicate": False}


class PositionExitProposalRepository(_Repository):
    """Idempotent, persisted exit triggers routed through the normal order boundary."""

    def prepare(
        self,
        *,
        proposal_id: str,
        instrument_id: str,
        entry_client_order_id: str,
        trigger_reason: str,
        side: str,
        quantity: int,
        quote_price: float,
        quote_timestamp: datetime,
        client_order_id: str,
        payload: Mapping[str, Any],
    ) -> None:
        now = ts(datetime.now(timezone.utc))
        self._upsert("position_exit_proposals", "proposal_id", {
            "proposal_id": proposal_id,
            "instrument_id": instrument_id,
            "entry_client_order_id": entry_client_order_id,
            "trigger_reason": trigger_reason,
            "side": side,
            "quantity": quantity,
            "quote_price": quote_price,
            "quote_timestamp": ts(quote_timestamp),
            "client_order_id": client_order_id,
            "status": "PROPOSED",
            "risk_decision_id": None,
            "error": None,
            "created_at": now,
            "updated_at": now,
            "payload": to_json(payload),
        })

    def finish(
        self,
        proposal_id: str,
        *,
        status: str,
        risk_decision_id: str | None,
        error: str | None,
    ) -> None:
        with self._db.transaction():
            self._db.execute(
                """UPDATE position_exit_proposals
                   SET status = ?, risk_decision_id = ?, error = ?, updated_at = ?
                   WHERE proposal_id = ?""",
                (status, risk_decision_id, error,
                 ts(datetime.now(timezone.utc)), proposal_id))

    def for_entry(self, entry_client_order_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT * FROM position_exit_proposals
               WHERE entry_client_order_id = ? ORDER BY created_at, proposal_id LIMIT 1001""",
            (entry_client_order_id,))
        bounded_rows(rows, 1000)
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows


class AutonomousPaperCycleRepository(_Repository):
    """Durable, idempotent cycle state, candidate checkpoints, and cycle leases."""

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT * FROM autonomous_paper_cycles WHERE run_id = ?", (run_id,))
        if not rows:
            return None
        row = rows[0]
        row["payload"] = json.loads(row["payload"])
        return row

    def get_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT run_id FROM autonomous_paper_cycles WHERE idempotency_key = ?",
            (idempotency_key,))
        return self.get_run(rows[0]["run_id"]) if rows else None

    def create(
        self,
        *,
        run_id: str,
        idempotency_key: str,
        request_hash: str,
        universe_id: str,
        market_scope: str,
        account_id: str,
        as_of: datetime,
        payload: Mapping[str, Any],
        owner_token: str,
        lease_until: datetime,
        now: datetime | None = None,
    ) -> None:
        now = now or datetime.now(timezone.utc)
        with self._db.transaction():
            existing = self._db.query(
                "SELECT run_id FROM autonomous_paper_cycle_locks WHERE scope_key = ?",
                (market_scope,))
            if existing:
                raise ValueError(
                    f"paper cycle {existing[0]['run_id']} already holds this execution scope")
            self._db.execute(
                """INSERT INTO autonomous_paper_cycles
                   (run_id, idempotency_key, request_hash, mode, universe_id,
                    market_scope, account_id, status, stage, created_at,
                    updated_at, as_of, payload)
                   VALUES (?, ?, ?, 'PAPER', ?, ?, ?, 'RUNNING', 'CREATED',
                           ?, ?, ?, ?)""",
                (run_id, idempotency_key, request_hash, universe_id, market_scope,
                 account_id, ts(now), ts(now), ts(as_of), to_json(payload)))
            self._db.execute(
                """INSERT INTO autonomous_paper_cycle_locks
                   (scope_key, run_id, owner_token, lease_until)
                   VALUES (?, ?, ?, ?)""",
                (market_scope, run_id, owner_token, ts(lease_until)))

    def acquire_recovery(
        self,
        run_id: str,
        *,
        owner_token: str,
        lease_until: datetime,
        now: datetime | None = None,
    ) -> bool:
        now = now or datetime.now(timezone.utc)
        with self._db.transaction():
            run = self.get_run(run_id)
            if run is None or run["status"] in {"COMPLETE", "FAILED"}:
                return False
            locks = self._db.query(
                "SELECT * FROM autonomous_paper_cycle_locks WHERE scope_key = ?",
                (run["market_scope"],))
            if locks:
                lock = locks[0]
                if lock["run_id"] != run_id:
                    raise ValueError(
                        f"paper cycle {lock['run_id']} holds this execution scope")
                lease_expiry = datetime.fromisoformat(lock["lease_until"])
                if lease_expiry > now and lock["owner_token"] != owner_token:
                    raise ValueError(
                        f"paper cycle {run_id} still holds its execution lease")
                self._db.execute(
                    """UPDATE autonomous_paper_cycle_locks
                       SET owner_token = ?, lease_until = ? WHERE scope_key = ?""",
                    (owner_token, ts(lease_until), run["market_scope"]))
            else:
                self._db.execute(
                    """INSERT INTO autonomous_paper_cycle_locks
                       (scope_key, run_id, owner_token, lease_until)
                       VALUES (?, ?, ?, ?)""",
                    (run["market_scope"], run_id, owner_token, ts(lease_until)))
            self._db.execute(
                """UPDATE autonomous_paper_cycles
                   SET status = 'RECOVERING', updated_at = ?
                   WHERE run_id = ?""",
                (ts(now), run_id))
            return True

    def renew_lock(
        self,
        run_id: str,
        *,
        owner_token: str,
        lease_until: datetime,
        now: datetime | None = None,
    ) -> bool:
        with self._db.transaction():
            rows = self._db.query(
                """SELECT scope_key, lease_until FROM autonomous_paper_cycle_locks
                   WHERE run_id = ? AND owner_token = ?""",
                (run_id, owner_token))
            if not rows or datetime.fromisoformat(rows[0]["lease_until"]) <= (
                now or datetime.now(timezone.utc)
            ):
                return False
            self._db.execute(
                """UPDATE autonomous_paper_cycle_locks
                   SET lease_until = ? WHERE run_id = ? AND owner_token = ?""",
                (ts(lease_until), run_id, owner_token))
            return True

    def owns_lock(self, run_id: str, owner_token: str, now: datetime) -> bool:
        rows = self._db.query(
            """SELECT lease_until FROM autonomous_paper_cycle_locks
               WHERE run_id = ? AND owner_token = ?""", (run_id, owner_token))
        return bool(rows and datetime.fromisoformat(rows[0]["lease_until"]) > now)

    def update_run(
        self,
        run_id: str,
        *,
        status: str,
        stage: str,
        payload: Mapping[str, Any],
        owner_token: str | None = None,
    ) -> None:
        now = ts(datetime.now(timezone.utc))
        with self._db.transaction():
            if owner_token is not None:
                owned = self._db.query(
                    """SELECT 1 AS owned FROM autonomous_paper_cycle_locks
                       WHERE run_id = ? AND owner_token = ?""",
                    (run_id, owner_token))
                if not owned:
                    raise ValueError("paper cycle execution lease is not held")
            self._db.execute(
                """UPDATE autonomous_paper_cycles
                   SET status = ?, stage = ?, updated_at = ?, payload = ?
                   WHERE run_id = ?""",
                (status, stage, now, to_json(payload), run_id))
            if status in {"COMPLETE", "PARTIAL", "FAILED"}:
                if owner_token is None:
                    self._db.execute(
                        "DELETE FROM autonomous_paper_cycle_locks WHERE run_id = ?",
                        (run_id,))
                else:
                    self._db.execute(
                        """DELETE FROM autonomous_paper_cycle_locks
                           WHERE run_id = ? AND owner_token = ?""",
                        (run_id, owner_token))

    def candidates(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT * FROM autonomous_paper_cycle_candidates
               WHERE run_id = ? ORDER BY candidate_id""",
            (run_id,))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def get_candidate(self, run_id: str, candidate_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT * FROM autonomous_paper_cycle_candidates
               WHERE run_id = ? AND candidate_id = ?""",
            (run_id, candidate_id))
        if not rows:
            return None
        rows[0]["payload"] = json.loads(rows[0]["payload"])
        return rows[0]

    def save_candidate(
        self,
        run_id: str,
        candidate_id: str,
        *,
        status: str,
        payload: Mapping[str, Any],
    ) -> None:
        self._db.execute(
            """INSERT INTO autonomous_paper_cycle_candidates
               (run_id, candidate_id, status, updated_at, payload)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(run_id, candidate_id) DO UPDATE SET
                 status = excluded.status, updated_at = excluded.updated_at,
                 payload = excluded.payload""",
            (run_id, candidate_id, status, ts(datetime.now(timezone.utc)),
             to_json(payload)))

    def record_event(
        self,
        *,
        event_id: str,
        run_id: str,
        candidate_id: str | None,
        event_type: str,
        correlation_id: str,
        payload: Mapping[str, Any],
        timestamp: datetime | None = None,
    ) -> None:
        self._db.execute(
            """INSERT INTO autonomous_paper_cycle_events
               (event_id, run_id, candidate_id, event_type, timestamp,
                correlation_id, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(event_id) DO NOTHING""",
            (event_id, run_id, candidate_id, event_type,
             ts(timestamp or datetime.now(timezone.utc)), correlation_id,
             to_json(payload)))

    def events(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT * FROM autonomous_paper_cycle_events
               WHERE run_id = ? ORDER BY timestamp, event_id""",
            (run_id,))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def unfinished(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT run_id FROM autonomous_paper_cycles
               WHERE status IN ('RUNNING', 'RECOVERING', 'PARTIAL')
               ORDER BY created_at, run_id""")
        return [run for row in rows if (run := self.get_run(row["run_id"])) is not None]

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT run_id FROM autonomous_paper_cycles
               ORDER BY created_at DESC, run_id DESC LIMIT ?""",
            (limit,))
        return [
            run for row in rows
            if (run := self.get_run(row["run_id"])) is not None
        ]


class PositionExitEvaluationRepository(_Repository):
    """Records every deterministic position-monitoring decision once per quote."""

    def latest_before(self, entry_client_order_id: str, timestamp: datetime) -> dict[str, Any]:
        rows = self._db.query(
            """SELECT payload FROM position_exit_evaluations WHERE entry_client_order_id = ?
               AND quote_timestamp <= ? AND json_type(payload, '$.profit_exit_policy.active_stop') IS NOT NULL
               ORDER BY quote_timestamp DESC LIMIT 1""",
            (entry_client_order_id, ts(timestamp)))
        return json.loads(rows[0]["payload"]) if rows else {}

    def get(self, entry_client_order_id: str, quote_timestamp: datetime) -> dict[str, Any] | None:
        rows = self._db.query(
            """SELECT * FROM position_exit_evaluations
               WHERE entry_client_order_id = ? AND quote_timestamp = ?""",
            (entry_client_order_id, ts(quote_timestamp)))
        if not rows:
            return None
        rows[0]["payload"] = json.loads(rows[0]["payload"])
        return rows[0]

    def save(
        self,
        *,
        evaluation_id: str,
        entry_client_order_id: str,
        instrument_id: str,
        quote_timestamp: datetime,
        status: str,
        trigger_reason: str | None,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        self._db.execute(
            """INSERT INTO position_exit_evaluations
               (evaluation_id, entry_client_order_id, instrument_id,
                quote_timestamp, status, trigger_reason, payload, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(entry_client_order_id, quote_timestamp) DO NOTHING""",
            (evaluation_id, entry_client_order_id, instrument_id,
             ts(quote_timestamp), status, trigger_reason, to_json(payload),
             ts(datetime.now(timezone.utc))))
        row = self.get(entry_client_order_id, quote_timestamp)
        if row is None:
            raise RuntimeError("position exit evaluation was not persisted")
        return row

    def for_entry(self, entry_client_order_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT * FROM position_exit_evaluations
               WHERE entry_client_order_id = ? ORDER BY quote_timestamp""",
            (entry_client_order_id,))
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows


class PersonalResearchRepository(_Repository):
    def get(self, run_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT payload FROM personal_research_runs WHERE run_id = ?", (run_id,))
        return json.loads(rows[0]["payload"]) if rows else None

    def get_by_key(self, key: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT payload FROM personal_research_runs WHERE idempotency_key = ?", (key,))
        return json.loads(rows[0]["payload"]) if rows else None

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT payload FROM personal_research_runs ORDER BY created_at DESC LIMIT ?", (limit,))
        return [json.loads(row["payload"]) for row in rows]

    def create(self, payload: Mapping[str, Any]) -> None:
        self._db.execute(
            """INSERT INTO personal_research_runs
               (run_id, idempotency_key, request_hash, status, created_at, payload)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (payload["run_id"], payload["idempotency_key"], payload["request_hash"],
             payload["status"], payload["created_at"], to_json(payload)))

    def finish(self, payload: Mapping[str, Any]) -> None:
        self._db.execute(
            "UPDATE personal_research_runs SET status = ?, payload = ? WHERE run_id = ?",
            (payload["status"], to_json(payload), payload["run_id"]))


class PaperOutcomeRepository(_Repository):
    def save(self, outcome: Mapping[str, Any], known_at: datetime) -> bool:
        body = to_json(outcome)
        rows = self._db.query(
            "SELECT payload FROM paper_outcomes WHERE outcome_id = ?",
            (outcome["outcome_id"],))
        if rows:
            if rows[0]["payload"] != body:
                raise ValueError("immutable paper outcome conflicts with persisted fills or attribution")
            return False
        self._db.execute(
            "INSERT INTO paper_outcomes (outcome_id, closed_at, known_at, payload) VALUES (?, ?, ?, ?)",
            (outcome["outcome_id"], outcome["closed_at"], ts(known_at), body))
        return True

    def available(self, as_of: datetime) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT payload, known_at FROM paper_outcomes
               WHERE closed_at <= ? AND known_at <= ? ORDER BY closed_at, outcome_id LIMIT 10001""",
            (ts(as_of), ts(as_of)))
        return [{**json.loads(row["payload"]), "known_at": row["known_at"]}
                for row in bounded_rows(rows, 10000)]

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT payload, known_at FROM paper_outcomes ORDER BY closed_at DESC, outcome_id LIMIT ?",
            (limit,))
        outcomes = [{**json.loads(row["payload"]), "known_at": row["known_at"]} for row in rows]
        for outcome in outcomes:
            if outcome.get("market") != "IN":
                continue
            entry_side = "BUY" if outcome["side"] == "LONG" else "SELL"
            entries = self._db.query(
                """SELECT f.client_order_id, s.proposal_payload FROM fills f
                   LEFT JOIN proposal_submissions s ON s.client_order_id = f.client_order_id
                   WHERE f.side = ? AND f.fill_id IN (SELECT value FROM json_each(?))""",
                (entry_side, to_json(outcome["fill_ids"])))
            expected = None
            if entries and len({row["client_order_id"] for row in entries}) == 1 and entries[0]["proposal_payload"]:
                proposal = json.loads(entries[0]["proposal_payload"])
                if proposal.get("quantity") == outcome["entry_quantity"]:
                    expected = (proposal.get("provenance") or {}).get(
                        "expected_round_trip_after_costs", {}).get("net_pnl")
            outcome["expected_net_pnl"] = expected
            outcome["net_pnl_variance"] = outcome["net_pnl"] - expected if expected is not None else None
        return outcomes

    def ordered_fills(self) -> list[dict[str, Any]]:
        # Legacy same-time fills have no ordering provenance. Refuse to invent it.
        legacy = self._db.query(
            """SELECT f.* FROM fills f LEFT JOIN paper_feedback_fills p ON p.fill_id = f.fill_id
               WHERE p.fill_id IS NULL ORDER BY f.timestamp, f.fill_id""")
        stamps: set[tuple[str, str]] = set()
        for fill in legacy:
            key = (fill["instrument_id"], fill["timestamp"])
            if key in stamps:
                raise ValueError("ambiguous same-time legacy fills: outcome ordering requires reconciliation")
            stamps.add(key)
        return legacy + self._db.query(
            """SELECT f.* FROM fills f JOIN paper_feedback_fills p ON p.fill_id = f.fill_id
               ORDER BY p.ordinal""")


class StrategyLabRepository(_Repository):
    def save_comparison_data(self, payload: Mapping[str, Any], created_at: datetime) -> None:
        self._insert_immutable("strategy_comparison_data", "data_hash",
                               payload["data_hash"], payload, created_at)

    def comparison_data(self, data_hash: str) -> dict[str, Any] | None:
        rows = self._db.query("SELECT payload FROM strategy_comparison_data WHERE data_hash = ?", (data_hash,))
        return json.loads(rows[0]["payload"]) if rows else None

    def save_comparison(self, payload: Mapping[str, Any], created_at: datetime) -> None:
        self._insert_immutable("strategy_comparisons", "comparison_id",
                               payload["comparison_id"], payload, created_at)

    def comparison(self, comparison_id: str) -> dict[str, Any] | None:
        rows = self._db.query("SELECT payload FROM strategy_comparisons WHERE comparison_id = ?",
                              (comparison_id,))
        return json.loads(rows[0]["payload"]) if rows else None

    def reserved_windows(self, instrument_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT p.payload AS proposal, h.payload AS holdout FROM strategy_lab_holdouts h
               JOIN strategy_lab_proposals p ON p.proposal_id = h.proposal_id""")
        return [json.loads(row["holdout"]) for row in rows
                if json.loads(row["proposal"])["instrument_id"] == instrument_id]

    def state(self, proposal_id: str) -> dict[str, Any]:
        rows = self._db.query(
            "SELECT state, revision, updated_at, payload FROM strategy_lab_states WHERE proposal_id = ?",
            (proposal_id,))
        if rows:
            return {**rows[0], "details": json.loads(rows[0]["payload"])}
        evaluations = self.evaluations(proposal_id)
        review = next((e for e in evaluations if e["status"] == "HOLDOUT_REVIEW_REQUIRED"), None)
        return {"state": "HOLDOUT_REVIEW_REQUIRED" if review else "EVALUATED" if evaluations else "DRAFT",
                "revision": 0, "updated_at": None, "details": {}}

    def transition_request(self, request_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT payload FROM strategy_lab_transitions WHERE request_id = ?", (request_id,))
        return json.loads(rows[0]["payload"]) if rows else None

    def transition(
        self, proposal_id: str, expected_revision: int, target: str,
        payload: Mapping[str, Any], now: datetime,
    ) -> None:
        with self._db.transaction():
            self._db.execute(
                """INSERT INTO strategy_lab_states
                   (proposal_id, state, revision, updated_at, payload) VALUES (?, 'DRAFT', 0, ?, '{}')
                   ON CONFLICT(proposal_id) DO NOTHING""", (proposal_id, ts(now)))
            self._db.execute(
                """UPDATE strategy_lab_states SET state = ?, revision = revision + 1,
                   updated_at = ?, payload = ? WHERE proposal_id = ? AND revision = ?""",
                (target, ts(now), to_json(payload), proposal_id, expected_revision))
            current = self.state(proposal_id)
            if current["revision"] != expected_revision + 1 or current["details"] != json.loads(to_json(payload)):
                raise ValueError("strategy state changed concurrently; retry with a new request")
            self._insert_immutable("strategy_lab_transitions", "request_id",
                                   payload["request_id"], payload, now, proposal_id=proposal_id)

    def lifecycle_proposals(self) -> list[dict[str, Any]]:
        rows = self._db.query("SELECT proposal_id FROM strategy_lab_states ORDER BY proposal_id")
        return [self.get(row["proposal_id"]) for row in rows]

    def save_ranking(self, payload: Mapping[str, Any], now: datetime) -> None:
        self._insert_immutable("strategy_rankings", "assessment_id",
                               payload["assessment_id"], payload, now)

    def rankings(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT payload FROM strategy_rankings ORDER BY created_at DESC LIMIT ?", (limit,))
        return [json.loads(row["payload"]) for row in rows]

    def save_holdout(self, payload: Mapping[str, Any], created_at: datetime) -> None:
        self._insert_immutable("strategy_lab_holdouts", "proposal_id",
                               payload["proposal_id"], payload, created_at)

    def holdout(self, proposal_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT payload, created_at FROM strategy_lab_holdouts WHERE proposal_id = ?",
            (proposal_id,))
        return {**json.loads(rows[0]["payload"]), "registered_at": rows[0]["created_at"]} if rows else None

    def evaluations(self, proposal_id: str) -> list[dict[str, Any]]:
        rows = self._db.query(
            """SELECT payload, created_at FROM strategy_lab_evaluations WHERE proposal_id = ?
               ORDER BY created_at DESC, evaluation_id""", (proposal_id,))
        return [{**json.loads(row["payload"]), "evaluated_at": row["created_at"]} for row in rows]

    def save_proposal(self, payload: Mapping[str, Any], created_at: datetime) -> None:
        with self._db.transaction():
            new = self.get(payload["proposal_id"]) is None
            self._insert_immutable("strategy_lab_proposals", "proposal_id",
                                   payload["proposal_id"], payload, created_at)
            if new:
                self._db.execute(
                    """INSERT INTO strategy_lab_states
                       (proposal_id, state, revision, updated_at, payload) VALUES (?, 'DRAFT', 0, ?, '{}')""",
                    (payload["proposal_id"], ts(created_at)))

    def save_evaluation(self, payload: Mapping[str, Any], created_at: datetime) -> None:
        self._insert_immutable("strategy_lab_evaluations", "evaluation_id",
                               payload["evaluation_id"], payload, created_at,
                               proposal_id=payload["proposal_id"])

    def _insert_immutable(
        self, table: str, key: str, identity: str, payload: Mapping[str, Any],
        created_at: datetime, **extra: Any,
    ) -> None:
        body = to_json(payload)
        with self._db.transaction():
            self._db.execute(
                f"INSERT INTO {table} ({key}, created_at, payload"
                + "".join(f", {name}" for name in extra)
                + ") VALUES (?, ?, ?" + ", ?" * len(extra)
                + f") ON CONFLICT({key}) DO NOTHING",
                (identity, ts(created_at), body, *extra.values()))
            stored = self._db.query(
                f"SELECT payload FROM {table} WHERE {key} = ?", (identity,))[0]
            if stored["payload"] != body:
                raise ValueError("immutable strategy laboratory identity conflict")

    def get(self, proposal_id: str) -> dict[str, Any] | None:
        rows = self._db.query(
            "SELECT payload FROM strategy_lab_proposals WHERE proposal_id = ?", (proposal_id,))
        return json.loads(rows[0]["payload"]) if rows else None

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT proposal_id, payload FROM strategy_lab_proposals ORDER BY created_at DESC LIMIT ?",
            (limit,))
        result = []
        for row in rows:
            result.append({**json.loads(row["payload"]),
                           "lifecycle": self.state(row["proposal_id"]),
                           "holdout": self.holdout(row["proposal_id"]),
                           "evaluations": self.evaluations(row["proposal_id"])})
        return result


class ProspectiveRepository(_Repository):
    """Application append-only records, verified on every read; no historical migration backfill."""

    @staticmethod
    def digest(payload: Mapping[str, Any]) -> str:
        import hashlib
        return hashlib.sha256(to_json(payload).encode()).hexdigest()

    def _save(self, table: str, identity: str, payload: Mapping[str, Any],
              extra: Mapping[str, str]) -> None:
        body = to_json(payload)
        insert, select = {
            "prospective_decisions": (
                """INSERT INTO prospective_decisions
                   (decision_id, payload_hash, payload, opportunity_id, decision_at)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(decision_id) DO NOTHING""",
                "SELECT payload FROM prospective_decisions WHERE decision_id = ?"),
            "prospective_attachments": (
                """INSERT INTO prospective_attachments
                   (attachment_id, payload_hash, payload, decision_id, recorded_at)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(attachment_id) DO NOTHING""",
                "SELECT payload FROM prospective_attachments WHERE attachment_id = ?"),
            "prospective_datasets": (
                """INSERT INTO prospective_datasets
                   (manifest_id, payload_hash, payload, created_at)
                   VALUES (?, ?, ?, ?) ON CONFLICT(manifest_id) DO NOTHING""",
                "SELECT payload FROM prospective_datasets WHERE manifest_id = ?"),
            "prospective_experiments": (
                """INSERT INTO prospective_experiments
                   (experiment_id, payload_hash, payload, created_at)
                   VALUES (?, ?, ?, ?) ON CONFLICT(experiment_id) DO NOTHING""",
                "SELECT payload FROM prospective_experiments WHERE experiment_id = ?"),
        }[table]
        digest = self.digest(payload)
        with self._db.transaction():
            self._db.execute(insert, (identity, digest, body, *extra.values()))
            rows = self._db.query(select, (identity,))
            if rows[0]["payload"] != body:
                raise ValueError("immutable prospective evidence identity conflict")

    def _read(self, query: str, args: tuple = ()) -> list[dict[str, Any]]:
        rows = self._db.query(query, args)
        result = []
        for row in rows:
            payload = json.loads(row["payload"])
            if self.digest(payload) != row["payload_hash"]:
                raise ValueError("prospective evidence integrity check failed")
            if "recorded_at" in row:
                payload = {**payload, "recorded_at": row["recorded_at"]}
            result.append(payload)
        return result

    def save_decision(self, payload: Mapping[str, Any]) -> None:
        self._save("prospective_decisions", payload["decision_id"], payload,
                   {"opportunity_id": payload["opportunity_id"], "decision_at": payload["decision_at"]})

    def save_experiment(self, payload: Mapping[str, Any]) -> None:
        self._save("prospective_experiments", payload["experiment_id"], payload,
                   {"created_at": payload["created_at"]})

    def experiment(self, identity: str) -> dict[str, Any] | None:
        rows = self._read(
            "SELECT payload_hash, payload FROM prospective_experiments WHERE experiment_id = ?",
            (identity,))
        return rows[0] if rows else None

    def decisions(self) -> list[dict[str, Any]]:
        return bounded_rows(self._read(
            "SELECT payload_hash, payload FROM prospective_decisions ORDER BY decision_at, decision_id LIMIT 10001"), 10000)

    def decision(self, identity: str) -> dict[str, Any] | None:
        rows = self._read("SELECT payload_hash, payload FROM prospective_decisions WHERE decision_id = ?", (identity,))
        return rows[0] if rows else None

    def save_attachment(self, payload: Mapping[str, Any], now: datetime) -> bool:
        identity = self.digest(payload)
        exists = self._read("SELECT payload_hash, payload FROM prospective_attachments WHERE attachment_id = ?", (identity,))
        self._save("prospective_attachments", identity, payload,
                   {"decision_id": payload["decision_id"], "recorded_at": ts(now)})
        return not exists

    def attachments(self, identity: str) -> list[dict[str, Any]]:
        return bounded_rows(self._read(
            """SELECT payload_hash, payload, recorded_at FROM prospective_attachments
               WHERE decision_id = ? ORDER BY recorded_at, attachment_id LIMIT 10001""",
            (identity,)), 10000)

    def manifest(self, identity: str) -> dict[str, Any] | None:
        rows = self._read("SELECT payload_hash, payload FROM prospective_datasets WHERE manifest_id = ?", (identity,))
        return rows[0] if rows else None

    def assigned(self) -> set[str]:
        return {r["decision_id"] for r in self._db.query("SELECT decision_id FROM prospective_membership")}

    def save_manifest(self, payload: Mapping[str, Any], now: datetime) -> None:
        with self._db.transaction():
            self._save("prospective_datasets", payload["manifest_id"], payload,
                       {"created_at": ts(now)})
            for partition, rows in payload["partitions"].items():
                for row in rows:
                    existing = self._db.query(
                        "SELECT manifest_id, partition_name FROM prospective_membership WHERE decision_id = ?",
                        (row["decision_id"],))
                    if existing and existing[0] != {"manifest_id": payload["manifest_id"],
                                                   "partition_name": partition}:
                        raise ValueError("prospective observation already assigned to another frozen dataset")
                    self._db.execute(
                        """INSERT INTO prospective_membership VALUES (?, ?, ?)
                           ON CONFLICT(decision_id) DO NOTHING""",
                        (row["decision_id"], payload["manifest_id"], partition))


class MarketWatchlistRepository(_Repository):
    def list(self) -> list[dict[str, Any]]:
        return self._db.query(
            "SELECT instrument_id, added_at FROM market_watchlist ORDER BY instrument_id LIMIT 101")

    def add(self, instrument_id: str, at: datetime) -> None:
        with self._db.transaction():
            # Acquire SQLite's writer lock before capacity admission, including an empty list.
            self._db.execute("UPDATE market_watchlist SET added_at = added_at WHERE instrument_id = ?",
                            (instrument_id,))
            if self._db.query("SELECT instrument_id FROM market_watchlist WHERE instrument_id = ?",
                              (instrument_id,)):
                return
            if len(self.list()) >= 100:
                raise ValueError("shared watchlist is limited to 100 instruments")
            self._db.execute(
                "INSERT INTO market_watchlist (instrument_id, added_at) VALUES (?, ?)",
                (instrument_id, at.isoformat()))

    def remove(self, instrument_id: str) -> None:
        self._db.execute("DELETE FROM market_watchlist WHERE instrument_id = ?", (instrument_id,))


class KiteUsageRepository(_Repository):
    """Durable request-attempt ledger and atomic rolling-window budget admission."""

    def reserve(
        self, *, request_id: str, requested_at: datetime, category: str, method: str,
        endpoint: str, purpose: str, essential: bool, rolling_since: datetime,
        request_budget: int, nonessential_limit: int,
    ) -> tuple[int, bool]:
        with self._db.transaction():
            if self._db.dialect == "sqlite":
                self._db.execute(
                    "UPDATE kite_usage_budget_lock SET singleton = singleton WHERE singleton = 1")
            elif self._db.dialect == "postgresql":
                self._db.query(
                    "SELECT singleton FROM kite_usage_budget_lock WHERE singleton = 1 FOR UPDATE")
            else:
                raise ValueError("KITE_USAGE_UNSUPPORTED_DATABASE_DIALECT")
            used = self._db.query(
                "SELECT COUNT(*) AS count FROM kite_rest_usage WHERE requested_at >= ?",
                (ts(rolling_since),))[0]["count"]
            if used >= request_budget:
                return used, False
            if not essential and used >= nonessential_limit:
                return used, False
            self._db.execute(
                """INSERT INTO kite_rest_usage
                   (request_id, requested_at, category, method, endpoint, purpose, essential,
                    response_status, outcome, completed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'STARTED', NULL)""",
                (request_id, ts(requested_at), category, method, endpoint, purpose,
                 int(essential)))
            return used + 1, True

    def complete(
        self, request_id: str, *, response_status: int | None,
        outcome: str, completed_at: datetime,
    ) -> None:
        if outcome not in {
            "HTTP_RESPONSE", "HTTP_ERROR", "TIMEOUT", "CONNECTION_ERROR",
            "AUTHENTICATION_ERROR", "PERMISSION_ERROR", "INVALID_REQUEST",
            "PROVIDER_ERROR",
        }:
            raise ValueError("KITE_USAGE_INVALID_OUTCOME")
        if response_status is not None and (
            isinstance(response_status, bool) or not isinstance(response_status, int)
            or not 100 <= response_status <= 599
        ):
            raise ValueError("KITE_USAGE_INVALID_RESPONSE_STATUS")
        with self._db.transaction():
            row = self._db.query(
                "SELECT outcome FROM kite_rest_usage WHERE request_id = ?",
                (request_id,))
            if not row:
                raise ValueError("KITE_USAGE_REQUEST_NOT_FOUND")
            if row[0]["outcome"] != "STARTED":
                raise ValueError("KITE_USAGE_REQUEST_ALREADY_COMPLETED")
            self._db.execute(
                """UPDATE kite_rest_usage
                   SET response_status = ?, outcome = ?, completed_at = ?
                   WHERE request_id = ? AND outcome = 'STARTED'""",
                (response_status, outcome, ts(completed_at), request_id))
            completed = self._db.query(
                "SELECT outcome FROM kite_rest_usage WHERE request_id = ?",
                (request_id,))
            if not completed or completed[0]["outcome"] != outcome:
                raise RuntimeError("KITE_USAGE_COMPLETION_NOT_PERSISTED")

    def snapshot(self, *, rolling_since: datetime) -> dict[str, Any]:
        snapshot = (self._db.read_snapshot() if isinstance(self._db, SQLiteDatabase)
                    and self._db.path != ":memory:" else nullcontext())
        with snapshot:
            rows = self._db.query(
                """SELECT COUNT(*) AS request_count,
                      SUM(CASE WHEN essential = 1 THEN 1 ELSE 0 END) AS essential_count,
                      SUM(CASE WHEN essential = 0 THEN 1 ELSE 0 END) AS nonessential_count,
                      SUM(CASE WHEN outcome = 'STARTED' THEN 1 ELSE 0 END) AS in_flight_count
               FROM kite_rest_usage WHERE requested_at >= ?""",
                (ts(rolling_since),))
            latest_error = self._db.query(
                """SELECT requested_at, category, endpoint, response_status, outcome
               FROM kite_rest_usage
               WHERE requested_at >= ? AND outcome NOT IN ('STARTED', 'HTTP_RESPONSE')
               ORDER BY requested_at DESC LIMIT 1""",
                (ts(rolling_since),))
        row = rows[0]
        return {
            "tracked_rest_requests": row["request_count"] or 0,
            "essential_requests": row["essential_count"] or 0,
            "nonessential_requests": row["nonessential_count"] or 0,
            "in_flight_requests": row["in_flight_count"] or 0,
            "last_api_error": latest_error[0] if latest_error else None,
        }


class Store:
    """One handle to every repository; migrations must already have been applied."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.instruments = InstrumentRepository(db)
        self.watchlist = MarketWatchlistRepository(db)
        self.personal_research = PersonalResearchRepository(db)
        self.market_data = MarketDataMetadataRepository(db)
        self.signals = SignalRepository(db)
        self.risk_decisions = RiskDecisionRepository(db)
        self.strategy_decisions = StrategyDecisionRepository(db)
        self.orders = OrderRepository(db)
        self.fills = FillRepository(db)
        self.positions = PositionRepository(db)
        self.trades = TradeRepository(db)
        self.pnl = PnLRepository(db)
        self.news = NewsRepository(db)
        self.system_events = SystemEventRepository(db)
        self.audit = AuditRepository(db)
        self.strategy_configs = StrategyConfigRepository(db)
        self.execution_records = ExecutionRecordRepository(db)
        self.order_audit = OrderAuditRepository(db)
        self.proposal_submissions = ProposalSubmissionRepository(db)
        self.position_exit_proposals = PositionExitProposalRepository(db)
        self.position_exit_evaluations = PositionExitEvaluationRepository(db)
        self.autonomous_paper_cycles = AutonomousPaperCycleRepository(db)
        self.paper_execution = PaperExecutionRepository(db)
        self.scanner_runs = ScannerRunRepository(db)
        self.research_runs = CandidateResearchRepository(db)
        self.autonomous_research = AutonomousResearchRepository(db)
        self.signal_generations = SignalGenerationRepository(db)
        self.trade_proposals = TradeProposalRepository(db)
        self.execution_reservations = ExecutionReservationRepository(db)
        self.paper_outcomes = PaperOutcomeRepository(db)
        self.strategy_lab = StrategyLabRepository(db)
        self.prospective = ProspectiveRepository(db)
        self.kite_usage = KiteUsageRepository(db)
