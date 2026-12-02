"""Small dedicated persistence boundary for India live approvals and controls.

This schema is opened only from the configured India live database. It never shares the
paper Store. Broker submission is delegated to the separately gated execution service.
"""

from __future__ import annotations

import json
import math
from hashlib import sha256
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo

from .india_live import pending_approval_identity
from .persistence.database import Database


class IndiaLiveLedgerError(RuntimeError):
    pass


class IndiaLiveLedger:
    def __init__(self, db: Database, *, clock=lambda: datetime.now(timezone.utc),
                 data_retention_permitted: bool = False) -> None:
        self.db = db
        self._clock = clock
        self._data_retention_permitted = data_retention_permitted
        self._initialize()

    def _initialize(self) -> None:
        statements = (
            """CREATE TABLE IF NOT EXISTS india_live_control (
                singleton INTEGER PRIMARY KEY, entries_paused INTEGER NOT NULL,
                automated_enabled INTEGER NOT NULL, updated_at TEXT NOT NULL,
                updated_by TEXT NOT NULL, note TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_risk_lock (
                singleton INTEGER PRIMARY KEY, revision INTEGER NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_approvals (
                approval_id TEXT PRIMARY KEY, approval_key TEXT NOT NULL UNIQUE,
                candidate_id TEXT NOT NULL, proposal_id TEXT NOT NULL,
                instrument_id TEXT NOT NULL, symbol TEXT NOT NULL,
                side TEXT NOT NULL, quantity INTEGER NOT NULL,
                order_type TEXT NOT NULL, limit_price DOUBLE PRECISION NOT NULL,
                stop_price DOUBLE PRECISION, strategy_version TEXT NOT NULL,
                risk_snapshot TEXT NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                decided_at TEXT, decided_by TEXT, decision_note TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_orders (
                client_order_id TEXT PRIMARY KEY, approval_id TEXT NOT NULL UNIQUE,
                broker_order_id TEXT UNIQUE, instrument_id TEXT NOT NULL,
                status TEXT NOT NULL, requested_quantity INTEGER NOT NULL,
                filled_quantity INTEGER NOT NULL, average_fill_price DOUBLE PRECISION,
                submitted_at TEXT, updated_at TEXT NOT NULL, error_code TEXT)""",
            """CREATE TABLE IF NOT EXISTS india_live_fills (
                trade_id TEXT PRIMARY KEY, broker_order_id TEXT NOT NULL,
                instrument_id TEXT NOT NULL, quantity INTEGER NOT NULL,
                price DOUBLE PRECISION NOT NULL, charges DOUBLE PRECISION NOT NULL,
                net_pnl DOUBLE PRECISION, filled_at TEXT NOT NULL, payload TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_reconciliation (
                singleton INTEGER PRIMARY KEY, checked_at TEXT NOT NULL,
                status TEXT NOT NULL, app_state_hash TEXT, broker_state_hash TEXT,
                detail TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_monitor_health (
                singleton INTEGER PRIMARY KEY, status TEXT NOT NULL, checked_at TEXT NOT NULL,
                cycles INTEGER NOT NULL, consecutive_failures INTEGER NOT NULL,
                detail TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_episodes (
                episode_id TEXT PRIMARY KEY, approval_id TEXT NOT NULL UNIQUE,
                instrument_id TEXT NOT NULL, symbol TEXT NOT NULL,
                entry_quantity INTEGER NOT NULL, remaining_quantity INTEGER NOT NULL,
                average_entry_price DOUBLE PRECISION NOT NULL,
                stop_loss DOUBLE PRECISION NOT NULL, target_price DOUBLE PRECISION NOT NULL,
                entry_charges DOUBLE PRECISION NOT NULL, entry_charges_status TEXT NOT NULL,
                realized_gross_pnl DOUBLE PRECISION NOT NULL, realized_net_pnl DOUBLE PRECISION,
                status TEXT NOT NULL, exit_reason TEXT, opened_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_episode_entries (
                trade_id TEXT PRIMARY KEY, episode_id TEXT NOT NULL, quantity INTEGER NOT NULL,
                price DOUBLE PRECISION NOT NULL, charges DOUBLE PRECISION NOT NULL,
                charges_status TEXT NOT NULL, filled_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_episode_exits (
                trade_id TEXT PRIMARY KEY, episode_id TEXT NOT NULL, quantity INTEGER NOT NULL,
                price DOUBLE PRECISION NOT NULL, charges DOUBLE PRECISION NOT NULL,
                charges_status TEXT NOT NULL, exit_reason TEXT NOT NULL, filled_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_exit_orders (
                client_order_id TEXT PRIMARY KEY, episode_id TEXT NOT NULL,
                broker_order_id TEXT UNIQUE, role TEXT NOT NULL, quantity INTEGER NOT NULL,
                filled_quantity INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
                stop_price DOUBLE PRECISION, limit_price DOUBLE PRECISION,
                updated_at TEXT NOT NULL, error_code TEXT)""",
            """CREATE TABLE IF NOT EXISTS india_live_exit_coordination (
                episode_id TEXT PRIMARY KEY, owner_token TEXT NOT NULL, state TEXT NOT NULL,
                reason TEXT NOT NULL, requested_quantity INTEGER NOT NULL,
                client_order_id TEXT, detail TEXT NOT NULL,
                started_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS india_live_events (
                event_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
                actor TEXT NOT NULL, action TEXT NOT NULL,
                entity_id TEXT NOT NULL, details TEXT NOT NULL)""",
            "CREATE INDEX IF NOT EXISTS idx_india_live_approval_status ON india_live_approvals(status, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_india_live_orders_status ON india_live_orders(status, updated_at)",
        )
        with self.db.transaction():
            for sql in statements:
                self.db.execute(sql)
            self.db.execute(
                "INSERT INTO india_live_risk_lock(singleton, revision) VALUES (1, 0) "
                "ON CONFLICT(singleton) DO NOTHING")
            if self.db.dialect == "sqlite":
                columns = {row["name"] for row in self.db.query(
                    "PRAGMA table_info(india_live_exit_orders)")}
            else:
                columns = {row["column_name"] for row in self.db.query(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = ?", ("india_live_exit_orders",))}
            if "filled_quantity" not in columns:
                self.db.execute(
                    "ALTER TABLE india_live_exit_orders ADD COLUMN filled_quantity INTEGER NOT NULL DEFAULT 0")
            row = self.db.query("SELECT singleton FROM india_live_control WHERE singleton = 1")
            if not row:
                self.db.execute(
                    "INSERT INTO india_live_control VALUES (1, 1, 0, ?, ?, ?)",
                    (self._now(), "system:init", "entries paused; automation disabled by default"))

    def control(self) -> dict[str, Any]:
        rows = self.db.query("SELECT * FROM india_live_control WHERE singleton = 1")
        if not rows:
            raise IndiaLiveLedgerError("INDIA_LIVE_CONTROL_MISSING")
        row = rows[0]
        row["entries_paused"] = bool(row["entries_paused"])
        row["automated_enabled"] = bool(row["automated_enabled"])
        return row

    def pause_entries(self, *, actor: str, note: str) -> dict[str, Any]:
        return self._set_control(actor=actor, action="PAUSE_ENTRIES", note=note,
                                 entries_paused=True)

    def disable_automation(self, *, actor: str, note: str) -> dict[str, Any]:
        return self._set_control(actor=actor, action="DISABLE_AUTOMATION", note=note,
                                 automated_enabled=False)

    def _set_control(self, *, actor: str, action: str, note: str,
                     entries_paused: bool | None = None,
                     automated_enabled: bool | None = None) -> dict[str, Any]:
        actor, note = self._required_text(actor, "actor", 64), self._required_text(note, "note", 500)
        fields, params = [], []
        if entries_paused is not None:
            fields.append("entries_paused = ?")
            params.append(int(entries_paused))
        if automated_enabled is not None:
            fields.append("automated_enabled = ?")
            params.append(int(automated_enabled))
        fields.extend(("updated_at = ?", "updated_by = ?", "note = ?"))
        params.extend((self._now(), actor, note))
        with self.db.transaction():
            self.db.execute(f"UPDATE india_live_control SET {', '.join(fields)} WHERE singleton = 1", params)
            self._event(actor, action, "india-live-control", {"note": note})
        return self.control()

    def create_approval(self, *, candidate_id: str, proposal_id: str,
                        instrument_id: str, symbol: str, quantity: int,
                        order_type: str, limit_price: float, stop_price: float | None,
                        strategy_version: str, risk_snapshot: Mapping[str, Any],
                        expires_at: datetime,
                        max_position_value_inr: float = 5_000,
                        capital_allocation_inr: float = 20_000,
                        max_simultaneous_exposure_inr: float = 15_000,
                        max_concurrent_positions: int = 3,
                        currently_allocated_capital_inr: float = 0.0,
                        open_positions: int = 0) -> dict[str, Any]:
        """Persist a backend-validated long entry plan as pending human approval."""
        if not self._data_retention_permitted:
            raise IndiaLiveLedgerError("KITE_DATA_RETENTION_PERMISSION_UNCONFIRMED")
        required = {
            "candidate_id": candidate_id, "proposal_id": proposal_id,
            "instrument_id": instrument_id, "symbol": symbol,
            "strategy_version": strategy_version,
        }
        for name, value in required.items():
            self._required_text(value, name, 200)
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise ValueError("quantity must be a positive integer")
        if isinstance(max_position_value_inr, bool) \
                or not isinstance(max_position_value_inr, (int, float)) \
                or not math.isfinite(max_position_value_inr) or max_position_value_inr <= 0:
            raise ValueError("max_position_value_inr must be finite and positive")
        if order_type not in {"LIMIT", "STOP_LIMIT"}:
            raise ValueError("India manual entry must use LIMIT or STOP_LIMIT")
        if isinstance(limit_price, bool) or not isinstance(limit_price, (int, float)) \
                or not math.isfinite(limit_price) or limit_price <= 0 \
                or quantity * limit_price > max_position_value_inr:
            raise ValueError("order price must be positive and position value must not exceed the configured pilot cap")
        if order_type == "STOP_LIMIT" and (
            isinstance(stop_price, bool) or not isinstance(stop_price, (int, float))
                or not math.isfinite(stop_price) or stop_price <= 0
        ):
            raise ValueError("STOP_LIMIT requires a finite positive stop price")
        if not isinstance(risk_snapshot, Mapping) or risk_snapshot.get("status") != "APPROVED":
            raise IndiaLiveLedgerError("LIVE_RISK_APPROVAL_REQUIRED")
        if not isinstance(expires_at, datetime) or expires_at.tzinfo is None \
                or expires_at.utcoffset() is None:
            raise ValueError("approval expiry must be timezone-aware")
        now = self._now_dt()
        expiry = expires_at.astimezone(timezone.utc)
        if expiry <= now:
            raise ValueError("approval expiry must be in the future")
        approval_key = pending_approval_identity(proposal_id, strategy_version)
        snapshot = json.dumps(dict(risk_snapshot), sort_keys=True, separators=(",", ":"))
        if max_simultaneous_exposure_inr <= 0 or max_concurrent_positions < 1 \
                or currently_allocated_capital_inr < 0 or open_positions < 0:
            raise ValueError("approval risk reservation inputs are invalid")
        with self.db.transaction():
            # A singleton row lock serializes capacity reservations across DB connections
            # and works for both SQLite and PostgreSQL-backed live ledgers.
            self.db.execute(
                "UPDATE india_live_risk_lock SET revision = revision + 1 WHERE singleton = 1")
            existing = self.db.query(
                "SELECT * FROM india_live_approvals WHERE approval_key = ?", (approval_key,))
            if existing:
                row = existing[0]
                same = all((row[name] == value for name, value in (
                    ("candidate_id", candidate_id), ("proposal_id", proposal_id),
                    ("instrument_id", instrument_id), ("symbol", symbol), ("quantity", quantity),
                    ("order_type", order_type), ("limit_price", float(limit_price)),
                    ("stop_price", stop_price), ("risk_snapshot", snapshot),
                )))
                if not same:
                    raise IndiaLiveLedgerError("APPROVAL_IDEMPOTENCY_CONFLICT")
                return self._decode_approval(row)
            active = self.db.query(
                """SELECT o.approval_id, o.requested_quantity, o.filled_quantity, a.limit_price,
                          EXISTS(SELECT 1 FROM india_live_episodes e
                                 WHERE e.approval_id=o.approval_id AND e.status='OPEN') AS has_position
                   FROM india_live_orders o JOIN india_live_approvals a USING(approval_id)
                   WHERE o.status IN ('SUBMITTING','OUTCOME_UNKNOWN','ACCEPTED',
                                      'PARTIALLY_FILLED','CANCEL_PENDING')""")
            pending_exposure = sum(max(0, int(row["requested_quantity"])
                - int(row["filled_quantity"])) * float(row["limit_price"]) for row in active)
            pending_slots = len({row["approval_id"] for row in active if not row["has_position"]})
            reserved = self.db.query(
                """SELECT approval_id, quantity, limit_price FROM india_live_approvals a
                   WHERE status IN ('PENDING','APPROVED') AND expires_at > ?
                     AND NOT EXISTS(SELECT 1 FROM india_live_orders o
                                    WHERE o.approval_id=a.approval_id)""",
                (now.isoformat(),))
            pending_exposure += sum(int(row["quantity"]) * float(row["limit_price"])
                                    for row in reserved)
            pending_slots += len(reserved)
            requested_value = quantity * float(limit_price)
            if requested_value > max_position_value_inr:
                raise IndiaLiveLedgerError("PILOT_POSITION_VALUE_LIMIT")
            if currently_allocated_capital_inr + pending_exposure + requested_value \
                    > max_simultaneous_exposure_inr:
                raise IndiaLiveLedgerError("PILOT_MAX_SIMULTANEOUS_EXPOSURE")
            if open_positions + pending_slots + 1 > max_concurrent_positions:
                raise IndiaLiveLedgerError("PILOT_MAX_CONCURRENT_POSITIONS")
            if currently_allocated_capital_inr + pending_exposure + requested_value \
                    > capital_allocation_inr:
                raise IndiaLiveLedgerError("PILOT_CAPITAL_ALLOCATION_LIMIT")
            approval_id = str(uuid4())
            self.db.execute(
                """INSERT INTO india_live_approvals
                   (approval_id, approval_key, candidate_id, proposal_id, instrument_id, symbol,
                    side, quantity, order_type, limit_price, stop_price, strategy_version,
                    risk_snapshot, status, created_at, expires_at, decided_at, decided_by, decision_note)
                   VALUES (?, ?, ?, ?, ?, ?, 'BUY', ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, NULL, NULL, '')""",
                (approval_id, approval_key, candidate_id, proposal_id, instrument_id, symbol,
                 quantity, order_type, float(limit_price), stop_price, strategy_version,
                 snapshot, self._now(), expiry.isoformat()))
            self._event("strategy-pipeline", "APPROVAL_QUEUED", approval_id,
                        {"proposal_id": proposal_id, "instrument_id": instrument_id})
        return self.get_approval(approval_id)

    def decide_approval(self, approval_id: str, *, approve: bool,
                        actor: str, note: str) -> dict[str, Any]:
        actor = self._required_text(actor, "actor", 64)
        note = self._required_text(note, "note", 500)
        expired = False
        with self.db.transaction():
            rows = self.db.query(
                "SELECT * FROM india_live_approvals WHERE approval_id = ?", (approval_id,))
            if not rows:
                raise KeyError(approval_id)
            row = rows[0]
            if row["status"] != "PENDING":
                if row["status"] == ("APPROVED" if approve else "REJECTED") \
                        and row["decided_by"] == actor:
                    return self._decode_approval(row)
                raise IndiaLiveLedgerError("APPROVAL_ALREADY_DECIDED")
            if datetime.fromisoformat(row["expires_at"]) <= self._now_dt():
                self.db.execute(
                    "UPDATE india_live_approvals SET status = 'EXPIRED' WHERE approval_id = ?",
                    (approval_id,))
                self._event(actor, "APPROVAL_EXPIRED", approval_id, {"note": note})
                expired = True
            else:
                status = "APPROVED" if approve else "REJECTED"
                now = self._now()
                self.db.execute(
                    """UPDATE india_live_approvals SET status = ?, decided_at = ?,
                       decided_by = ?, decision_note = ? WHERE approval_id = ? AND status = 'PENDING'""",
                    (status, now, actor, note, approval_id))
                self._event(actor, status, approval_id, {"note": note})
        if expired:
            raise IndiaLiveLedgerError("APPROVAL_EXPIRED")
        return self.get_approval(approval_id)

    def get_approval(self, approval_id: str) -> dict[str, Any]:
        rows = self.db.query("SELECT * FROM india_live_approvals WHERE approval_id = ?", (approval_id,))
        if not rows:
            raise KeyError(approval_id)
        return self._decode_approval(rows[0])

    def approvals(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError("limit must be in [1, 500]")
        if status is not None and status not in {"PENDING", "APPROVED", "REJECTED", "EXPIRED", "SUBMITTED"}:
            raise ValueError("unknown approval status")
        if status:
            rows = self.db.query(
                "SELECT * FROM india_live_approvals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit))
        else:
            rows = self.db.query(
                "SELECT * FROM india_live_approvals ORDER BY created_at DESC LIMIT ?", (limit,))
        return [self._decode_approval(row) for row in rows]

    def record_reconciliation(self, *, status: str, app_state_hash: str | None,
                              broker_state_hash: str | None, detail: str) -> dict[str, Any]:
        if status not in {"MATCHED", "MISMATCH", "FAILED"}:
            raise ValueError("reconciliation status must be MATCHED, MISMATCH, or FAILED")
        now = self._now()
        with self.db.transaction():
            self.db.execute("DELETE FROM india_live_reconciliation WHERE singleton = 1")
            self.db.execute(
                "INSERT INTO india_live_reconciliation VALUES (1, ?, ?, ?, ?, ?)",
                (now, status, app_state_hash, broker_state_hash, detail[:1000]))
        return {"checked_at": now, "status": status, "app_state_hash": app_state_hash,
                "broker_state_hash": broker_state_hash, "detail": detail[:1000]}

    def reconciliation(self) -> dict[str, Any] | None:
        rows = self.db.query("SELECT * FROM india_live_reconciliation WHERE singleton = 1")
        return rows[0] if rows else None

    def record_monitor_health(self, *, status: str, detail: str,
                              consecutive_failures: int = 0) -> dict[str, Any]:
        if status not in {"HEALTHY", "DEGRADED", "FAILED", "STOPPED"}:
            raise ValueError("invalid India monitoring health status")
        if isinstance(consecutive_failures, bool) or not isinstance(consecutive_failures, int) \
                or consecutive_failures < 0:
            raise ValueError("consecutive_failures must be a non-negative integer")
        with self.db.transaction():
            previous = self.db.query(
                "SELECT cycles FROM india_live_monitor_health WHERE singleton = 1")
            cycles = int(previous[0]["cycles"]) + 1 if previous else 1
            self.db.execute(
                """INSERT INTO india_live_monitor_health VALUES (1, ?, ?, ?, ?, ?)
                   ON CONFLICT(singleton) DO UPDATE SET status=excluded.status,
                   checked_at=excluded.checked_at, cycles=excluded.cycles,
                   consecutive_failures=excluded.consecutive_failures, detail=excluded.detail""",
                (status, self._now(), cycles, consecutive_failures, detail[:2000]))
        return self.monitor_health() or {}

    def monitor_health(self) -> dict[str, Any] | None:
        rows = self.db.query("SELECT * FROM india_live_monitor_health WHERE singleton = 1")
        return rows[0] if rows else None

    def record_monitor_event(self, *, action: str, episode_id: str,
                             details: Mapping[str, Any]) -> None:
        self._event("india-position-monitor", self._required_text(action, "action", 80),
                    self._required_text(episode_id, "episode_id", 100), details)

    def has_monitor_event(self, *, action: str, episode_id: str) -> bool:
        rows = self.db.query(
            "SELECT event_id FROM india_live_events WHERE action = ? AND entity_id = ? LIMIT 1",
            (action, episode_id))
        return bool(rows)

    def monitor_events(self, *, limit: int = 200) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("monitor event limit must be in [1, 1000]")
        rows = self.db.query(
            """SELECT event_id, created_at, action, entity_id, details
               FROM india_live_events WHERE actor = 'india-position-monitor'
               ORDER BY created_at DESC LIMIT ?""", (limit,))
        for row in rows:
            row["details"] = json.loads(row["details"])
        return rows

    @contextmanager
    def entry_admission(self) -> Iterator[None]:
        """Serialize risk admission with approval and submission reservation."""
        with self.db.transaction():
            self.db.execute(
                "UPDATE india_live_risk_lock SET revision = revision + 1 WHERE singleton = 1")
            yield

    def begin_order_submission(self, approval_id: str) -> tuple[dict[str, Any], bool]:
        """Write the submission intent before any broker call; never replay it on restart."""
        approval = self.get_approval(approval_id)
        if approval["status"] != "APPROVED":
            raise IndiaLiveLedgerError("APPROVAL_NOT_SUBMITTABLE")
        client_order_id = "in-" + __import__("hashlib").sha256(
            approval_id.encode("utf-8")).hexdigest()[:24]
        now = self._now()
        with self.db.transaction():
            rows = self.db.query(
                "SELECT * FROM india_live_orders WHERE approval_id = ?", (approval_id,))
            if rows:
                return rows[0], False
            self.db.execute(
                """INSERT INTO india_live_orders
                   (client_order_id, approval_id, broker_order_id, instrument_id, status,
                    requested_quantity, filled_quantity, average_fill_price, submitted_at,
                    updated_at, error_code)
                   VALUES (?, ?, NULL, ?, 'SUBMITTING', ?, 0, NULL, ?, ?, NULL)""",
                (client_order_id, approval_id, approval["instrument_id"],
                 approval["quantity"], now, now))
            self._event("execution-service", "SUBMISSION_INTENT", approval_id,
                        {"client_order_id": client_order_id})
        return self.db.query(
            "SELECT * FROM india_live_orders WHERE approval_id = ?", (approval_id,))[0], True

    def reconcile_prior_day_zero_fill(self, client_id: str, evidence: Mapping[str, Any]) -> dict[str, Any]:
        """Record a reviewed terminal DAY entry without synthesizing fills or positions."""
        actor = evidence["operator"]
        with self.entry_admission():
            if not self._data_retention_permitted or not self.control()["entries_paused"]:
                raise IndiaLiveLedgerError("PRIOR_DAY_REVIEW_REQUIRES_PAUSE_AND_RETENTION_PERMISSION")
            rows = self.db.query("SELECT * FROM india_live_orders WHERE client_order_id = ?", (client_id,))
            if not rows:
                raise KeyError(client_id)
            row = rows[0]
            exchange = ZoneInfo("Asia/Kolkata")
            session = datetime.fromisoformat(row["submitted_at"]).astimezone(exchange).date()
            broker_id = evidence["broker_order_id"]
            expected = {"broker_tag": "c" + sha256(client_id.encode()).hexdigest()[:19],
                        "instrument_id": row["instrument_id"], "session_date": session.isoformat(),
                        "quantity": row["requested_quantity"], "filled_quantity": 0,
                        "validity": "DAY", "side": "BUY", "product": "CNC"}
            hashes = {value for key, value in evidence.items() if key.endswith("_sha256")}
            if (row["status"] not in {"SUBMITTING", "OUTCOME_UNKNOWN", "ACCEPTED", "CANCEL_PENDING"}
                    or row["filled_quantity"] or session >= self._clock().astimezone(exchange).date()
                    or row["broker_order_id"] not in {None, broker_id}
                    or any(evidence.get(key) != value for key, value in expected.items())
                    or evidence["status"] not in {"CANCELLED", "REJECTED"}
                    or len(hashes) != 4 or "0" * 64 in hashes):
                raise IndiaLiveLedgerError("PRIOR_DAY_EVIDENCE_INSUFFICIENT_OR_CONFLICTING")
            if self.db.query("SELECT 1 FROM india_live_fills WHERE broker_order_id = ?", (broker_id,)) \
                    or self.db.query("SELECT 1 FROM india_live_exit_orders WHERE broker_order_id = ?", (broker_id,)) \
                    or self.db.query("SELECT 1 FROM india_live_orders WHERE broker_order_id = ? AND client_order_id <> ?",
                                     (broker_id, client_id)):
                raise IndiaLiveLedgerError("PRIOR_DAY_BROKER_ID_OR_FILL_CONFLICT")
            result = self.update_live_order(client_id, status=evidence["status"], broker_order_id=broker_id,
                                            filled_quantity=0, error_code="OPERATOR_PRIOR_DAY_REVIEW")
            self._event(actor, "OPERATOR_PRIOR_DAY_ZERO_FILL_RESOLVED", client_id, evidence)
            self.record_reconciliation(status="FAILED", app_state_hash=None, broker_state_hash=None,
                                       detail="Fresh broker reconciliation required after prior-day review")
            return result

    def prior_day_reviews(self, *, limit: int) -> list[dict[str, Any]]:
        reviews = self.db.query(
            """SELECT event_id, created_at, actor, action, entity_id, details FROM india_live_events
               WHERE action IN ('OPERATOR_PRIOR_DAY_ZERO_FILL_RESOLVED', 'OPERATOR_PRIOR_SESSION_EXPOSURE_REVIEWED')
               ORDER BY created_at DESC LIMIT ?""",
            (limit,))
        for review in reviews:
            review["details"] = json.loads(review["details"])
        return reviews

    def review_prior_session_exposure(self, episode_id: str, evidence: Mapping[str, Any]) -> None:
        """Attach reviewed evidence to the managed episode for operator-assisted recovery."""
        action = "OPERATOR_PRIOR_SESSION_EXPOSURE_REVIEWED"
        zone = ZoneInfo("Asia/Kolkata")
        with self.entry_admission():
            if not self._data_retention_permitted or not self.control()["entries_paused"]:
                raise IndiaLiveLedgerError("PRIOR_DAY_REVIEW_REQUIRES_PAUSE_AND_RETENTION_PERMISSION")
            episode = self.episode(episode_id)
            if self.db.query("SELECT 1 FROM india_live_events WHERE action = ? AND entity_id = ? LIMIT 1",
                             (action, episode_id)):
                raise IndiaLiveLedgerError("PRIOR_SESSION_EXPOSURE_ALREADY_REVIEWED")
            orders = self.db.query("SELECT * FROM india_live_orders WHERE approval_id = ?", (episode["approval_id"],))
            order = orders[0] if orders else None
            hashes = {value for key, value in evidence.items() if key.endswith("_sha256")
                      and key != "broker_account_sha256"}
            if (episode["status"] != "OPEN" or not order or order["broker_order_id"] != evidence["broker_order_id"]
                    or evidence["broker_tag"] != "c" + sha256(order["client_order_id"].encode()).hexdigest()[:19]
                    or episode["remaining_quantity"] != evidence["remaining_quantity"]
                    or datetime.fromisoformat(episode["opened_at"]).astimezone(zone).date() >= self._now_dt().astimezone(zone).date()
                    or len(hashes) != 4 or "0" * 64 in hashes):
                raise IndiaLiveLedgerError("PRIOR_SESSION_EXPOSURE_EVIDENCE_CONFLICT")
            entries = self.db.query("SELECT trade_id FROM india_live_episode_entries WHERE episode_id = ?", (episode_id,))
            exits = self.db.query("SELECT trade_id FROM india_live_episode_exits WHERE episode_id = ?", (episode_id,))
            if sorted(evidence["entry_trade_ids"]) != sorted(row["trade_id"] for row in entries) or sorted(
                    evidence["exit_trade_ids"]) != sorted(row["trade_id"] for row in exits):
                raise IndiaLiveLedgerError("PRIOR_SESSION_EXPOSURE_TRADE_EVIDENCE_CONFLICT")
            by_broker_id = {row["broker_order_id"]: row for row in (order, *self.exit_orders(episode_id=episode_id))}
            archived = evidence.get("archived_terminal_orders", ())
            if len({row["broker_order_id"] for row in archived}) != len(archived):
                raise IndiaLiveLedgerError("PRIOR_SESSION_ARCHIVED_ORDER_EVIDENCE_CONFLICT")
            for record in archived:
                known = by_broker_id.get(record["broker_order_id"])
                if (known is None or record["filled_quantity"] != known["filled_quantity"]
                        or record["broker_tag"] != "c" + sha256(known["client_order_id"].encode()).hexdigest()[:19]):
                    raise IndiaLiveLedgerError("PRIOR_SESSION_ARCHIVED_ORDER_EVIDENCE_CONFLICT")
            self._event(evidence["operator"], action, episode_id, evidence)

    def prior_session_exposure_review(self, episode_id: str) -> dict[str, Any] | None:
        rows = self.db.query("SELECT event_id, details FROM india_live_events WHERE action = ? AND entity_id = ?",
                             ("OPERATOR_PRIOR_SESSION_EXPOSURE_REVIEWED", episode_id))
        return {"event_id": rows[0]["event_id"], **json.loads(rows[0]["details"])} if rows else None

    def update_live_order(self, client_order_id: str, *, status: str,
                          broker_order_id: str | None = None,
                          filled_quantity: int | None = None,
                          average_fill_price: float | None = None,
                          error_code: str | None = None) -> dict[str, Any]:
        allowed = {"SUBMITTING", "OUTCOME_UNKNOWN", "ACCEPTED", "PARTIALLY_FILLED",
                   "FILLED", "CANCEL_PENDING", "CANCELLED", "REJECTED", "FAILED"}
        if status not in allowed:
            raise ValueError("unsupported India live order status")
        if filled_quantity is not None and (isinstance(filled_quantity, bool)
                or not isinstance(filled_quantity, int) or filled_quantity < 0):
            raise ValueError("filled_quantity must be a non-negative integer")
        if average_fill_price is not None and (not math.isfinite(average_fill_price)
                or average_fill_price <= 0):
            raise ValueError("average_fill_price must be finite and positive")
        if error_code is not None:
            error_code = self._required_text(error_code, "error_code", 160)
        with self.db.transaction():
            rows = self.db.query(
                "SELECT * FROM india_live_orders WHERE client_order_id = ?", (client_order_id,))
            if not rows:
                raise KeyError(client_order_id)
            old = rows[0]
            next_filled = old["filled_quantity"] if filled_quantity is None else filled_quantity
            if next_filled < old["filled_quantity"] or next_filled > old["requested_quantity"]:
                raise IndiaLiveLedgerError("BROKER_FILL_QUANTITY_REGRESSION")
            effective_id = broker_order_id or old["broker_order_id"]
            self.db.execute(
                """UPDATE india_live_orders SET broker_order_id = ?, status = ?,
                   filled_quantity = ?, average_fill_price = COALESCE(?, average_fill_price),
                   updated_at = ?, error_code = ? WHERE client_order_id = ?""",
                (effective_id, status, next_filled, average_fill_price, self._now(),
                 error_code, client_order_id))
            self._event("execution-service", "ORDER_STATE", client_order_id,
                        {"status": status, "filled_quantity": next_filled,
                         "broker_order_id": effective_id, "error_code": error_code})
        return self.db.query(
            "SELECT * FROM india_live_orders WHERE client_order_id = ?", (client_order_id,))[0]

    def record_live_fill(self, *, trade_id: str, broker_order_id: str,
                         instrument_id: str, quantity: int, price: float,
                         charges: float, filled_at: datetime,
                         charges_status: str = "PENDING") -> bool:
        """Persist normalized fill facts only; provider payloads are never retained."""
        trade_id = self._required_text(trade_id, "trade_id", 100)
        broker_order_id = self._required_text(broker_order_id, "broker_order_id", 100)
        instrument_id = self._required_text(instrument_id, "instrument_id", 200)
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError("fill quantity must be a positive integer")
        for value, name in ((price, "price"), (charges, "charges")):
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value) or (name == "price" and value <= 0) or value < 0:
                raise ValueError(f"fill {name} is invalid")
        if not isinstance(filled_at, datetime) or filled_at.tzinfo is None \
                or filled_at.utcoffset() is None:
            raise ValueError("filled_at must be timezone-aware")
        if charges_status not in {"ACTUAL", "ESTIMATED", "PENDING"}:
            raise ValueError("charges_status must be ACTUAL, ESTIMATED, or PENDING")
        payload = json.dumps({"trade_id": trade_id, "order_id": broker_order_id,
                              "quantity": quantity, "price": float(price),
                              "charges": float(charges), "charges_status": charges_status}, sort_keys=True,
                             separators=(",", ":"))
        with self.db.transaction():
            if self.db.query("SELECT trade_id FROM india_live_fills WHERE trade_id = ?",
                             (trade_id,)):
                return False
            self.db.execute(
                """INSERT INTO india_live_fills
                   (trade_id, broker_order_id, instrument_id, quantity, price, charges,
                    net_pnl, filled_at, payload) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
                (trade_id, broker_order_id, instrument_id, quantity, float(price),
                 float(charges), filled_at.astimezone(timezone.utc).isoformat(), payload))
            self._event("execution-service", "FILL_RECORDED", trade_id,
                        {"broker_order_id": broker_order_id, "quantity": quantity,
                         "price": float(price), "charges": float(charges)})
        return True

    def booked_exit_quantity(self, broker_order_id: str) -> int:
        rows = self.db.query(
            """SELECT COALESCE(SUM(e.quantity), 0) AS quantity
               FROM india_live_episode_exits e
               JOIN india_live_fills f ON f.trade_id = e.trade_id
               WHERE f.broker_order_id = ?""", (broker_order_id,))
        return int(rows[0]["quantity"])

    def resume_entries(self, *, actor: str, note: str) -> dict[str, Any]:
        return self._set_control(actor=actor, action="RESUME_ENTRIES", note=note,
                                 entries_paused=False)

    def confirm_fill_charges(self, *, trade_id: str, broker_order_id: str,
                             charges: float, actor: str, source_reference: str) -> dict[str, Any]:
        """Apply one authorized statement line to its existing managed fill."""
        if not self._data_retention_permitted:
            raise IndiaLiveLedgerError("KITE_DATA_RETENTION_PERMISSION_UNCONFIRMED")
        actor = self._required_text(actor, "actor", 64)
        source_reference = self._required_text(source_reference, "source_reference", 120)
        if isinstance(charges, bool) or not math.isfinite(charges) or charges < 0:
            raise ValueError("confirmed charges must be finite and nonnegative")
        with self.entry_admission():
            fills = self.db.query(
                "SELECT * FROM india_live_fills WHERE trade_id = ? AND broker_order_id = ?",
                (trade_id, broker_order_id))
            if not fills:
                raise KeyError(trade_id)
            fill = fills[0]
            payload = json.loads(fill["payload"])
            if payload.get("charges_status") == "ACTUAL" and float(fill["charges"]) != charges:
                raise IndiaLiveLedgerError("CONFIRMED_CHARGES_CONFLICT")
            entries = self.db.query(
                "SELECT episode_id FROM india_live_episode_entries WHERE trade_id = ?", (trade_id,))
            exits = self.db.query(
                "SELECT episode_id FROM india_live_episode_exits WHERE trade_id = ?", (trade_id,))
            if len(entries) + len(exits) != 1:
                raise IndiaLiveLedgerError("FILL_EPISODE_ATTRIBUTION_UNRESOLVED")
            episode_id = (entries or exits)[0]["episode_id"]
            if payload.get("charges_status") == "ACTUAL":
                return self.episode(episode_id)
            payload.update(charges=charges, charges_status="ACTUAL")
            self.db.execute(
                "UPDATE india_live_fills SET charges = ?, payload = ? WHERE trade_id = ?",
                (charges, json.dumps(payload, sort_keys=True), trade_id))
            if entries:
                self.db.execute(
                    "UPDATE india_live_episode_entries SET charges = ?, charges_status = 'ACTUAL' WHERE trade_id = ?",
                    (charges, trade_id))
            else:
                self.db.execute(
                    "UPDATE india_live_episode_exits SET charges = ?, charges_status = 'ACTUAL' WHERE trade_id = ?",
                    (charges, trade_id))
            entry_costs = self.db.query(
                "SELECT charges, charges_status FROM india_live_episode_entries WHERE episode_id = ?",
                (episode_id,))
            exit_costs = self.db.query(
                "SELECT charges, charges_status FROM india_live_episode_exits WHERE episode_id = ?",
                (episode_id,))
            entry_sources = {row["charges_status"] for row in entry_costs}
            entry_status = "ACTUAL" if entry_sources == {"ACTUAL"} else (
                "PENDING" if "PENDING" in entry_sources else "ESTIMATED")
            entry_total = sum(float(row["charges"]) for row in entry_costs)
            net = None
            episode = self.episode(episode_id)
            if episode["status"] == "CLOSED" and entry_status == "ACTUAL" \
                    and exit_costs and all(row["charges_status"] == "ACTUAL" for row in exit_costs):
                net = (float(episode["realized_gross_pnl"]) - entry_total
                       - sum(float(row["charges"]) for row in exit_costs))
            self.db.execute(
                """UPDATE india_live_episodes SET entry_charges = ?, entry_charges_status = ?,
                   realized_net_pnl = ?, updated_at = ? WHERE episode_id = ?""",
                (entry_total, entry_status, net, self._now(), episode_id))
            self._event(actor, "FILL_CHARGES_CONFIRMED", trade_id,
                        {"source_reference": source_reference, "broker_order_id": broker_order_id,
                         "charges": charges})
            return self.episode(episode_id)

    def pilot_usage(self) -> dict[str, float | int]:
        """Conservative India-only entry, exposure and charge usage from the live ledger."""
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Kolkata")
        today = self._now_dt().astimezone(tz).date()
        orders = self.db.query("SELECT submitted_at, updated_at FROM india_live_orders")
        trades_today = sum(1 for row in orders if datetime.fromisoformat(
            row["submitted_at"] or row["updated_at"]).astimezone(tz).date() == today)
        fills = self.db.query(
            """SELECT trade_id, quantity, price, charges, filled_at, payload
               FROM india_live_fills""")
        daily_charges = sum(float(row["charges"]) for row in fills
            if datetime.fromisoformat(row["filled_at"]).astimezone(tz).date() == today
            and json.loads(row["payload"]).get("charges_status") in {"ACTUAL", "ESTIMATED"})
        charges_pending_today = sum(1 for row in fills
            if datetime.fromisoformat(row["filled_at"]).astimezone(tz).date() == today
            and json.loads(row["payload"]).get("charges_status") == "PENDING")
        charges_pending = sum(1 for row in fills
            if json.loads(row["payload"]).get("charges_status") == "PENDING")
        daily_realized_loss = 0.0
        cumulative_loss = 0.0
        episodes = self.db.query("SELECT * FROM india_live_episodes")
        exits_by_episode: dict[str, list[dict[str, Any]]] = {}
        for row in self.db.query("SELECT episode_id, quantity, price, charges, filled_at FROM india_live_episode_exits"):
            exits_by_episode.setdefault(row["episode_id"], []).append(row)
        for episode in episodes:
            exits = exits_by_episode.get(episode["episode_id"], [])
            realized_gross = sum((float(row["price"]) - float(episode["average_entry_price"]))
                                 * int(row["quantity"]) for row in exits)
            entry_charges = float(episode["entry_charges"])
            exit_charges = sum(float(row["charges"]) for row in exits)
            confirmed_net = episode["realized_net_pnl"]
            risk_net = (float(confirmed_net) if confirmed_net is not None
                        else realized_gross - entry_charges - exit_charges)
            if risk_net < 0:
                cumulative_loss += -risk_net
            for row in exits:
                fill_date = datetime.fromisoformat(row["filled_at"]).astimezone(tz).date()
                if fill_date == today:
                    gross = (float(row["price"]) - float(episode["average_entry_price"])) \
                        * int(row["quantity"])
                    daily_realized_loss += max(0.0, -gross)
        return {"trades_today": trades_today,
                "daily_realized_loss_inr": daily_realized_loss,
                "daily_charges_inr": daily_charges,
                "charges_pending_today": charges_pending_today,
                "charges_pending_fills": charges_pending,
                "cumulative_pilot_loss_inr": cumulative_loss}

    def record_entry_episode_fill(self, *, approval_id: str, trade_id: str,
                                  quantity: int, price: float, charges: float,
                                  charges_status: str, filled_at: datetime) -> dict[str, Any]:
        approval = self.get_approval(approval_id)
        snapshot = approval["risk_snapshot"]
        episode_id = approval_id
        with self.db.transaction():
            rows = self.db.query("SELECT * FROM india_live_episodes WHERE episode_id = ?", (episode_id,))
            if not rows:
                self.db.execute(
                    """INSERT INTO india_live_episodes
                       VALUES (?, ?, ?, ?, 0, 0, 0, ?, ?, 0, 'PENDING', 0, NULL,
                               'OPEN', NULL, ?, ?)""",
                    (episode_id, approval_id, approval["instrument_id"], approval["symbol"],
                     float(snapshot["stop_loss"]), float(snapshot["target"]),
                     filled_at.astimezone(timezone.utc).isoformat(), self._now()))
            self.db.execute(
                """INSERT INTO india_live_episode_entries
                   VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(trade_id) DO NOTHING""",
                (trade_id, episode_id, quantity, float(price), float(charges), charges_status,
                 filled_at.astimezone(timezone.utc).isoformat()))
            entries = self.db.query(
                "SELECT quantity, price, charges, charges_status FROM india_live_episode_entries WHERE episode_id = ?",
                (episode_id,))
            qty = sum(row["quantity"] for row in entries)
            value = sum(row["quantity"] * row["price"] for row in entries)
            total_charges = sum(row["charges"] for row in entries)
            sources = {row["charges_status"] for row in entries}
            entry_charge_status = "ACTUAL" if sources == {"ACTUAL"} else (
                "PENDING" if "PENDING" in sources else "ESTIMATED")
            exits = self.db.query(
                "SELECT quantity, price, charges, charges_status FROM india_live_episode_exits WHERE episode_id = ?",
                (episode_id,))
            exited = sum(row["quantity"] for row in exits)
            remaining = max(0, qty - exited)
            avg = value / qty
            self.db.execute(
                """UPDATE india_live_episodes SET entry_quantity = ?, remaining_quantity = ?,
                   average_entry_price = ?, entry_charges = ?, entry_charges_status = ?,
                   status = ?, updated_at = ? WHERE episode_id = ?""",
                (qty, remaining, avg, total_charges, entry_charge_status,
                 "OPEN" if remaining else "CLOSED", self._now(), episode_id))
        return self.episode(episode_id)

    def record_exit_episode_fill(self, *, episode_id: str, trade_id: str,
                                 quantity: int, price: float, charges: float,
                                 charges_status: str, exit_reason: str,
                                 filled_at: datetime) -> dict[str, Any]:
        with self.db.transaction():
            rows = self.db.query("SELECT * FROM india_live_episodes WHERE episode_id = ?", (episode_id,))
            if not rows:
                raise KeyError(episode_id)
            episode = rows[0]
            if self.db.query("SELECT trade_id FROM india_live_episode_exits WHERE trade_id = ?",
                             (trade_id,)):
                return dict(episode)
            if episode["status"] != "OPEN" or quantity > episode["remaining_quantity"]:
                raise IndiaLiveLedgerError("EXIT_FILL_EXCEEDS_OPEN_EPISODE")
            self.db.execute(
                """INSERT INTO india_live_episode_exits
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(trade_id) DO NOTHING""",
                (trade_id, episode_id, quantity, float(price), float(charges), charges_status,
                 exit_reason, filled_at.astimezone(timezone.utc).isoformat()))
            exits = self.db.query(
                "SELECT quantity, price, charges, charges_status FROM india_live_episode_exits WHERE episode_id = ?",
                (episode_id,))
            exited = sum(row["quantity"] for row in exits)
            remaining = max(0, episode["entry_quantity"] - exited)
            gross = sum((row["price"] - episode["average_entry_price"]) * row["quantity"]
                        for row in exits)
            sources = {episode["entry_charges_status"], *(row["charges_status"] for row in exits)}
            net = None
            if sources == {"ACTUAL"} and exited == episode["entry_quantity"]:
                allocated_entry = episode["entry_charges"] * exited / episode["entry_quantity"]
                net = gross - allocated_entry - sum(row["charges"] for row in exits)
            self.db.execute(
                """UPDATE india_live_episodes SET remaining_quantity = ?, realized_gross_pnl = ?,
                   realized_net_pnl = ?, status = ?, exit_reason = ?, updated_at = ?
                   WHERE episode_id = ?""",
                (remaining, gross, net, "CLOSED" if remaining == 0 else "OPEN",
                 exit_reason if remaining == 0 else None, self._now(), episode_id))
        return self.episode(episode_id)

    def begin_exit_order(self, *, client_order_id: str, episode_id: str, role: str,
                         quantity: int, stop_price: float | None,
                         limit_price: float) -> tuple[dict[str, Any], bool]:
        if role not in {"PROTECTIVE_STOP", "TARGET", "MAX_HOLD", "END_OF_DAY",
                        "TIME_EXIT", "EOD_EXIT", "EMERGENCY", "EMERGENCY_EXIT", "OPERATOR"}:
            raise ValueError("unsupported India exit role")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise ValueError("exit quantity must be a positive integer")
        if isinstance(limit_price, bool) or not isinstance(limit_price, (int, float)) \
                or not math.isfinite(float(limit_price)) or limit_price <= 0:
            raise ValueError("exit limit price must be finite and positive")
        if stop_price is not None and (isinstance(stop_price, bool)
                or not isinstance(stop_price, (int, float))
                or not math.isfinite(float(stop_price)) or stop_price <= 0):
            raise ValueError("exit stop price must be finite and positive")
        with self.db.transaction():
            existing = self.db.query(
                "SELECT * FROM india_live_exit_orders WHERE client_order_id = ?", (client_order_id,))
            if existing:
                return existing[0], False
            episode = self.episode(episode_id)
            if episode["status"] != "OPEN" or not 1 <= quantity <= episode["remaining_quantity"]:
                raise IndiaLiveLedgerError("EXIT_ORDER_EXCEEDS_OPEN_EPISODE")
            live_rows = self.db.query(
                "SELECT role, quantity, filled_quantity, status FROM india_live_exit_orders "
                "WHERE episode_id = ?", (episode_id,))
            active = [row for row in live_rows if row["status"] not in {
                "CLOSED", "CANCELLED", "REJECTED", "FAILED"}]
            coordinated = [row for row in active if row["role"] != "PROTECTIVE_STOP"]
            if role == "PROTECTIVE_STOP":
                if coordinated:
                    raise IndiaLiveLedgerError("COORDINATED_EXIT_ALREADY_OWNS_POSITION")
                committed_stops = sum(max(0, int(row["quantity"]) -
                                          int(row["filled_quantity"])) for row in active)
                if committed_stops + quantity > int(episode["remaining_quantity"]):
                    raise IndiaLiveLedgerError("PROTECTIVE_QUANTITY_EXCEEDS_UNPROTECTED_POSITION")
            else:
                coordination = self.db.query(
                    "SELECT state FROM india_live_exit_coordination WHERE episode_id = ?",
                    (episode_id,))
                if not coordination or coordination[0]["state"] != "SUBMITTING":
                    raise IndiaLiveLedgerError("EXIT_COORDINATION_OWNERSHIP_REQUIRED")
                if coordinated:
                    raise IndiaLiveLedgerError("COMPETING_EXIT_ORDER_ALREADY_COMMITTED")
                committed = sum(max(0, int(row["quantity"]) -
                                    int(row["filled_quantity"])) for row in active)
                if committed + quantity > int(episode["remaining_quantity"]):
                    raise IndiaLiveLedgerError("EXIT_QUANTITY_ALREADY_COMMITTED")
            self.db.execute(
                """INSERT INTO india_live_exit_orders
                   (client_order_id, episode_id, broker_order_id, role, quantity, filled_quantity,
                    status, stop_price, limit_price, updated_at, error_code)
                   VALUES (?, ?, NULL, ?, ?, 0, 'SUBMITTING', ?, ?, ?, NULL)""",
                (client_order_id, episode_id, role, quantity, stop_price, limit_price, self._now()))
        return self.db.query(
            "SELECT * FROM india_live_exit_orders WHERE client_order_id = ?", (client_order_id,))[0], True

    def acquire_exit_coordination(self, *, episode_id: str, owner_token: str,
                                  reason: str, quantity: int,
                                  replace_escalated: bool = False) -> tuple[dict[str, Any], bool]:
        """Atomically reserve one episode for one exit intent across all exit reasons."""
        active = {"PREPARING", "CANCELING_PROTECTION", "VERIFYING_POSITION", "SUBMITTING",
                  "CANCELING_EXIT",
                  "ACTIVE", "PARTIAL", "OUTCOME_UNKNOWN", "ESCALATED"}
        if reason not in {"STOP_LOSS", "TARGET", "MAX_HOLD", "END_OF_DAY",
                          "EMERGENCY", "OPERATOR"}:
            raise ValueError("unsupported exit reason")
        self._required_text(owner_token, "owner_token", 160)
        with self.db.transaction():
            episode = self.episode(episode_id)
            if episode["status"] != "OPEN" or isinstance(quantity, bool) \
                    or not isinstance(quantity, int) or not 1 <= quantity <= episode["remaining_quantity"]:
                raise IndiaLiveLedgerError("EXIT_COORDINATION_POSITION_INVALID")
            rows = self.db.query(
                "SELECT * FROM india_live_exit_coordination WHERE episode_id = ?", (episode_id,))
            if rows and rows[0]["state"] in active and not (
                    replace_escalated and rows[0]["state"] == "ESCALATED"):
                return rows[0], False
            now = self._now()
            self.db.execute(
                """INSERT INTO india_live_exit_coordination
                   (episode_id, owner_token, state, reason, requested_quantity,
                    client_order_id, detail, started_at, updated_at)
                   VALUES (?, ?, 'PREPARING', ?, ?, NULL, '', ?, ?)
                   ON CONFLICT(episode_id) DO UPDATE SET owner_token=excluded.owner_token,
                   state='PREPARING', reason=excluded.reason,
                   requested_quantity=excluded.requested_quantity, client_order_id=NULL,
                   detail='', started_at=excluded.started_at, updated_at=excluded.updated_at""",
                (episode_id, owner_token, reason, quantity, now, now))
            self._event("exit-coordinator", "EXIT_CLAIMED", episode_id,
                        {"owner_token": owner_token, "reason": reason, "quantity": quantity})
        return self.exit_coordination(episode_id), True

    def update_exit_coordination(self, episode_id: str, *, owner_token: str,
                                 state: str, detail: str = "",
                                 client_order_id: str | None = None) -> dict[str, Any]:
        allowed = {"PREPARING", "CANCELING_PROTECTION", "VERIFYING_POSITION", "SUBMITTING",
                   "CANCELING_EXIT",
                   "ACTIVE", "PARTIAL", "OUTCOME_UNKNOWN", "ESCALATED", "COMPLETED",
                   "CLOSED", "CANCELLED"}
        if state not in allowed:
            raise ValueError("unsupported exit coordination state")
        with self.db.transaction():
            rows = self.db.query(
                "SELECT owner_token FROM india_live_exit_coordination WHERE episode_id = ?",
                (episode_id,))
            if not rows or rows[0]["owner_token"] != owner_token:
                raise IndiaLiveLedgerError("EXIT_COORDINATION_OWNERSHIP_LOST")
            self.db.execute(
                """UPDATE india_live_exit_coordination SET state=?, detail=?,
                   client_order_id=COALESCE(?, client_order_id), updated_at=?
                   WHERE episode_id=? AND owner_token=?""",
                (state, detail[:1000], client_order_id, self._now(), episode_id, owner_token))
            self._event("exit-coordinator", state, episode_id, {"detail": detail[:500]})
        return self.exit_coordination(episode_id)

    def exit_coordination(self, episode_id: str) -> dict[str, Any] | None:
        rows = self.db.query(
            "SELECT * FROM india_live_exit_coordination WHERE episode_id = ?", (episode_id,))
        return rows[0] if rows else None

    def exit_coordinations(self, *, limit: int = 200) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("exit coordination limit must be in [1, 1000]")
        return self.db.query(
            "SELECT * FROM india_live_exit_coordination ORDER BY updated_at DESC LIMIT ?",
            (limit,))

    def update_exit_order(self, client_order_id: str, *, status: str,
                          broker_order_id: str | None = None,
                          filled_quantity: int | None = None,
                          error_code: str | None = None) -> dict[str, Any]:
        allowed = {"SUBMITTING", "OUTCOME_UNKNOWN", "ACCEPTED", "PARTIALLY_FILLED",
                   "FILLED", "CANCELLED", "REJECTED", "FAILED", "ACTIVE",
                   "TRIGGERED", "TRIGGERED_UNFILLED", "CANCEL_PENDING", "CLOSED"}
        if status not in allowed:
            raise ValueError("unsupported India exit order status")
        if filled_quantity is not None and (isinstance(filled_quantity, bool)
                or not isinstance(filled_quantity, int) or filled_quantity < 0):
            raise ValueError("filled_quantity must be a non-negative integer")
        with self.db.transaction():
            rows = self.db.query("SELECT * FROM india_live_exit_orders WHERE client_order_id = ?",
                                 (client_order_id,))
            if not rows:
                raise KeyError(client_order_id)
            current = rows[0]
            terminal = {"FILLED", "CLOSED", "CANCELLED", "REJECTED", "FAILED"}
            next_filled = current["filled_quantity"] if filled_quantity is None else filled_quantity
            if (next_filled < current["filled_quantity"]
                    or current["status"] in terminal and status not in terminal
                    or current["status"] == "CLOSED" and status != "CLOSED"
                    or current["status"] == "FILLED" and status not in {"FILLED", "CLOSED"}
                    or current["status"] in {"CANCELLED", "REJECTED", "FAILED"}
                    and status != current["status"] and next_filled == current["filled_quantity"]
                    and status != "CLOSED"
                    or current["status"] == "CANCEL_PENDING" and status in {
                        "ACTIVE", "ACCEPTED", "TRIGGERED", "TRIGGERED_UNFILLED", "PARTIALLY_FILLED"}
                    and next_filled == current["filled_quantity"]):
                return current
            self.db.execute(
                """UPDATE india_live_exit_orders SET broker_order_id = COALESCE(?, broker_order_id),
                   status = ?, filled_quantity = COALESCE(?, filled_quantity), updated_at = ?,
                   error_code = ? WHERE client_order_id = ?""",
                (broker_order_id, status, filled_quantity, self._now(), error_code, client_order_id))
        return self.db.query("SELECT * FROM india_live_exit_orders WHERE client_order_id = ?",
                             (client_order_id,))[0]

    def episode(self, episode_id: str) -> dict[str, Any]:
        rows = self.db.query("SELECT * FROM india_live_episodes WHERE episode_id = ?", (episode_id,))
        if not rows:
            raise KeyError(episode_id)
        return rows[0]

    def closed_proposal_ids(self) -> set[str]:
        rows = self.db.query("""SELECT a.proposal_id FROM india_live_approvals a
            JOIN india_live_orders o ON o.approval_id = a.approval_id
            JOIN india_live_episodes e ON e.approval_id = a.approval_id
            WHERE e.status = 'CLOSED' AND o.status IN ('FILLED', 'CANCELLED', 'REJECTED')
            AND NOT EXISTS (SELECT 1 FROM india_live_exit_orders x WHERE x.episode_id = e.episode_id
                AND x.status NOT IN ('CLOSED', 'FILLED', 'CANCELLED', 'REJECTED'))""")
        return {row["proposal_id"] for row in rows}

    def episodes(self, *, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if status not in {None, "OPEN", "CLOSED"} or not 1 <= limit <= 1000:
            raise ValueError("invalid episode query")
        if status:
            return self.db.query(
                "SELECT * FROM india_live_episodes WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                (status, limit))
        return self.db.query("SELECT * FROM india_live_episodes ORDER BY updated_at DESC LIMIT ?",
                             (limit,))

    def exit_orders(self, *, episode_id: str | None = None) -> list[dict[str, Any]]:
        if episode_id:
            return self.db.query(
                "SELECT * FROM india_live_exit_orders WHERE episode_id = ? ORDER BY updated_at DESC",
                (episode_id,))
        return self.db.query("SELECT * FROM india_live_exit_orders ORDER BY updated_at DESC LIMIT 1000")

    def orders(self, *, limit: int = 200) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be in [1, 1000]")
        return self.db.query(
            """SELECT client_order_id, approval_id, broker_order_id, instrument_id,
                      status, requested_quantity, filled_quantity, average_fill_price,
                      submitted_at, updated_at, error_code
               FROM india_live_orders ORDER BY updated_at DESC LIMIT ?""", (limit,))

    def fills(self, *, limit: int = 500) -> list[dict[str, Any]]:
        """Return normalized execution fields only; never expose stored raw provider payload."""
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be in [1, 1000]")
        rows = self.db.query(
            """SELECT trade_id, broker_order_id, instrument_id, quantity, price,
                      charges, net_pnl, filled_at, payload
               FROM india_live_fills ORDER BY filled_at DESC LIMIT ?""", (limit,))
        for row in rows:
            metadata = json.loads(row.pop("payload"))
            row["charges_status"] = metadata.get("charges_status", "UNVERIFIED")
        return rows

    def execution_summary(self) -> dict[str, Any]:
        orders = self.db.query(
            "SELECT COUNT(*) AS count FROM india_live_orders")[0]["count"]
        fills = self.db.query("SELECT charges, net_pnl, payload FROM india_live_fills")
        actual_charges = estimated_charges = realized = 0.0
        pending_charges = 0
        for fill in fills:
            source = json.loads(fill["payload"]).get("charges_status", "UNVERIFIED")
            if source == "ACTUAL":
                actual_charges += float(fill["charges"])
            elif source == "ESTIMATED":
                estimated_charges += float(fill["charges"])
            else:
                pending_charges += 1
            if fill["net_pnl"] is not None:
                realized += float(fill["net_pnl"])
        closed = self.db.query(
            "SELECT realized_net_pnl FROM india_live_episodes WHERE status = 'CLOSED'")
        closed_net = [float(row["realized_net_pnl"]) for row in closed
                      if row["realized_net_pnl"] is not None]
        return {"orders": int(orders), "fills": len(fills),
                "charges": actual_charges + estimated_charges,
                "actual_charges": actual_charges,
                "estimated_charges": estimated_charges,
                "charges_pending_fills": pending_charges,
                "realized_net_pnl": sum(closed_net),
                "closed_episodes": len(closed),
                "closed_episodes_pending_actual_charges": len(closed) - len(closed_net),
                "pnl_basis": "persisted broker fills; net_pnl populated only for closed outcomes"}

    def _event(self, actor: str, action: str, entity_id: str, details: Mapping[str, Any]) -> None:
        self.db.execute("INSERT INTO india_live_events VALUES (?, ?, ?, ?, ?, ?)",
                        (str(uuid4()), self._now(), actor, action, entity_id,
                         json.dumps(dict(details), sort_keys=True, separators=(",", ":"))))

    @staticmethod
    def _decode_approval(row: dict[str, Any]) -> dict[str, Any]:
        row = dict(row)
        row["risk_snapshot"] = json.loads(row.pop("risk_snapshot"))
        return row

    @staticmethod
    def _required_text(value: str, name: str, limit: int) -> str:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
            raise ValueError(f"{name} must be a non-empty string of at most {limit} characters")
        return value.strip()

    def _now_dt(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("India live ledger clock must be timezone-aware")
        return now.astimezone(timezone.utc)

    def _now(self) -> str:
        return self._now_dt().isoformat()
