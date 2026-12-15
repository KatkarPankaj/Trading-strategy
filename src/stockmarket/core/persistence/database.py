"""Relational database abstraction: SQLite for local development, PostgreSQL for production."""

from __future__ import annotations

import sqlite3
import logging
import math
import time
from collections import deque
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import RLock, current_thread
from typing import Any, Iterator, Sequence
from urllib.parse import urlparse
from ..paper_worker import PaperWorkerLease

_LOG = logging.getLogger(__name__)


class DatabaseError(Exception):
    pass


class Database(ABC):
    """SQL uses `?` placeholders in every backend; values are always parameterized."""

    dialect: str

    @abstractmethod
    def execute(self, sql: str, params: Sequence[Any] = ()) -> None: ...

    def execute_many(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        for row in rows:
            self.execute(sql, row)

    @abstractmethod
    def query(self, sql: str, params: Sequence[Any] = (
    )) -> list[dict[str, Any]]: ...

    @abstractmethod
    def transaction(self) -> Iterator[None]:
        """Context manager; re-entrant, the outermost block commits or rolls back."""

    @abstractmethod
    def close(self) -> None: ...

    def healthy(self) -> bool:
        try:
            return self.query("SELECT 1 AS ok")[0]["ok"] == 1
        except Exception:
            return False

    def history_revision(self) -> tuple[int, int]:
        raise DatabaseError("validated history replay requires a supported snapshot revision")


class SQLiteDatabase(Database):
    dialect = "sqlite"

    def healthy(self) -> bool:
        if self._closed:
            return False
        if self._path == ":memory:":
            return super().healthy()
        # The live writer and dashboard checks need independent WAL connections.
        # Retry only transient SQLite contention from the read-only probe.
        for attempt in range(2):
            try:
                with self.read_snapshot():
                    return self.query("SELECT count(*) AS ok FROM sqlite_master")[0]["ok"] >= 0
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or attempt:
                    return False
                time.sleep(0.025)
            except (DatabaseError, sqlite3.DatabaseError, OSError):
                return False
        return False

    @property
    def path(self) -> str:
        return self._path

    def claim_paper_worker(self, *, machine_wide: bool = False) -> PaperWorkerLease:
        with self._access("paper worker ownership"):
            lease = PaperWorkerLease(self._path, machine_wide=machine_wide)
            self._paper_worker_lease = lease
            return lease

    def require_durable_worker_storage(self) -> None:
        """Require the local production durability settings on this connection."""
        if self._path == ":memory:":
            raise DatabaseError("durable worker storage requires a file")
        self.execute("PRAGMA synchronous = FULL")
        if (self.query("PRAGMA journal_mode")[0]["journal_mode"] != "wal"
                or self.query("PRAGMA synchronous")[0]["synchronous"] < 2
                or self.query("PRAGMA foreign_keys")[0]["foreign_keys"] != 1):
            raise DatabaseError("durable worker storage requires WAL, FULL sync and foreign keys")

    def __init__(self, path: str = ":memory:", *, lock_timeout: float = 1.0,
                 busy_timeout: float = 1.0, statement_timeout: float = 1.0) -> None:
        for value in (lock_timeout, busy_timeout, statement_timeout):
            if isinstance(value, bool) or not math.isfinite(value) or not 0 < value <= 300:
                raise ValueError("database timeouts must be finite and in (0, 300]")
        self._path = path
        self._closed = False
        self._paper_worker_lease: PaperWorkerLease | None = None
        self._conn = sqlite3.connect(
            path, isolation_level=None, check_same_thread=False, timeout=busy_timeout)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._lock = RLock()
        self._lock_owner: tuple[str, str, float] | None = None
        self._depth = 0
        self._snapshot_connection: ContextVar[sqlite3.Connection | None] = ContextVar("sqlite_snapshot", default=None)
        self.lock_timeout = lock_timeout
        self.statement_timeout = statement_timeout
        self.timings: deque[dict[str, Any]] = deque(maxlen=100)

    @contextmanager
    def _access(self, operation: str) -> Iterator[None]:
        started = time.perf_counter()
        acquired = self._lock.acquire(timeout=self.lock_timeout)
        entered = time.perf_counter()
        outer = acquired and self._lock_owner is None
        if outer:
            self._lock_owner = (operation, current_thread().name, entered)
        try:
            if not acquired:
                owner = self._lock_owner
                if owner is not None:
                    _LOG.warning("SQLite worker lock timeout: waiting=%s owner_operation=%s "
                                 "owner_thread=%s held_seconds=%.3f",
                                 operation, owner[0], owner[1], entered - owner[2])
                raise DatabaseError("DATABASE_LOCK_TIMEOUT")
            yield
        finally:
            self.timings.append({"operation": operation, "acquired": acquired,
                                 "wait_seconds": entered - started,
                                 "duration_seconds": time.perf_counter() - entered})
            if acquired:
                if outer:
                    self._lock_owner = None
                self._lock.release()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        if self._snapshot_connection.get() is not None:
            raise DatabaseError("SQLITE_READ_SNAPSHOT_IS_READ_ONLY")
        with self._access("execute"):
            with self._statement():
                self._conn.execute(sql, tuple(params))

    def execute_many(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        if self._snapshot_connection.get() is not None:
            raise DatabaseError("SQLITE_READ_SNAPSHOT_IS_READ_ONLY")
        with self._access("execute_many"):
            with self._statement():
                self._conn.executemany(sql, rows)

    def history_revision(self) -> tuple[int, int]:
        """A transactional, history-only revision shared by every SQLite connection."""
        with self._access("history_revision"):
            with self._statement():
                try:
                    row = self._conn.execute(
                        "SELECT revision FROM execution_history_revision WHERE singleton = 1").fetchone()
                except sqlite3.OperationalError as exc:
                    raise DatabaseError(
                        "HISTORY_REVISION_UNAVAILABLE: migration 26 is required") from exc
                expected = {
                    f"execution_history_{table}_{event}"
                    for table in ("orders", "order_events", "fills", "paper_feedback_fills")
                    for event in ("insert", "update", "delete")
                }
                installed = {r[0] for r in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
                if row is None or not expected.issubset(installed):
                    raise DatabaseError("HISTORY_REVISION_UNAVAILABLE: history counter is incomplete")
                return (row[0], 0)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        snapshot = self._snapshot_connection.get()
        if snapshot is not None:
            return [dict(row) for row in snapshot.execute(sql, tuple(params)).fetchall()]
        with self._access("query"):
            with self._statement():
                return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Use a short WAL snapshot without taking the worker connection lock."""
        if self._path == ":memory:":
            with self.transaction():
                yield
            return
        if self._snapshot_connection.get() is not None:
            yield
            return
        uri = Path(self._path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=self.lock_timeout)
        conn.row_factory = sqlite3.Row
        deadline = time.perf_counter() + self.statement_timeout
        conn.set_progress_handler(lambda: int(time.perf_counter() >= deadline), 1000)
        token = self._snapshot_connection.set(conn)
        try:
            conn.execute("BEGIN")
            yield
        finally:
            self._snapshot_connection.reset(token)
            conn.close()

    @contextmanager
    def _statement(self) -> Iterator[None]:
        deadline = time.perf_counter() + self.statement_timeout
        self._conn.set_progress_handler(lambda: int(time.perf_counter() >= deadline), 1000)
        try:
            yield
        except sqlite3.OperationalError as exc:
            if str(exc) == "interrupted":
                raise DatabaseError("DATABASE_STATEMENT_TIMEOUT") from exc
            raise
        finally:
            self._conn.set_progress_handler(None, 0)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        if self._snapshot_connection.get() is not None:
            raise DatabaseError("SQLITE_READ_SNAPSHOT_IS_READ_ONLY")
        with self._access("transaction"):
            outer = self._depth == 0
            if outer:
                self._conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outer and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    try:
                        self._conn.execute("COMMIT")
                    except BaseException:
                        if self._conn.in_transaction:
                            self._conn.execute("ROLLBACK")
                        raise

    def close(self) -> None:
        with self._access("close"):
            self._conn.close()
            self._closed = True
            if self._paper_worker_lease is not None:
                self._paper_worker_lease.close()


class PostgresDatabase(Database):
    """Requires the optional `psycopg` package; the DSN comes from the environment, never from source."""

    dialect = "postgresql"

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise DatabaseError(
                "PostgreSQL support requires the 'psycopg' package") from exc
        self._conn = psycopg.connect(
            dsn, autocommit=True, row_factory=dict_row)
        self._lock = RLock()
        self._depth = 0

    def __repr__(self) -> str:
        return "PostgresDatabase(<dsn redacted>)"

    @staticmethod
    def _convert(sql: str) -> str:
        return sql.replace("?", "%s")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        with self._lock:
            self._conn.execute(self._convert(sql), tuple(params))

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._conn.execute(self._convert(sql), tuple(params)).fetchall())

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            outer = self._depth == 0
            if outer:
                self._conn.execute("BEGIN")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outer:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    self._conn.execute("COMMIT")

    def close(self) -> None:
        self._conn.close()


def open_database(url: str) -> Database:
    """`sqlite:///relative.db`, `sqlite:////abs/path.db`, `sqlite://:memory:` or `postgresql://...`."""
    parsed = urlparse(url)
    if parsed.scheme == "sqlite":
        path = url[len("sqlite:///")
                       :] if url.startswith("sqlite:///") else ":memory:"
        return SQLiteDatabase(path or ":memory:")
    if parsed.scheme in ("postgresql", "postgres"):
        return PostgresDatabase(url)
    raise DatabaseError(f"unsupported database URL scheme: {parsed.scheme!r}")
