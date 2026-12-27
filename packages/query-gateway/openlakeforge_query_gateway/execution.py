"""Run one person's SQL on their DuckDB pod over Quack, one statement at a time."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import decimal
import logging
import math
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from typing import Any, Protocol

import duckdb

from .claims import ClaimError, Pod, subject_hash

POD_GONE = "the query was too large or was stopped; run it again"
CANCELLED = "the statement was cancelled"
SIGN_IN_FAILED = "could not sign you in to the catalog on your query pod"

Column = tuple[str, str]  # (name, DuckDB type)

log = logging.getLogger(__name__)


class QueryError(Exception):
    """A failure whose message is safe to show to the person who ran the statement."""


class KilledError(QueryError):
    """The statement was cancelled or its pod went away."""


class TimeLimitError(QueryError):
    """The statement ran past the time limit and was stopped."""


class UnavailableError(QueryError):
    """The person's pod could not be had."""


class CatalogDeniedError(QueryError):
    """The pod could not sign the person in to the catalog; not a fault in their SQL."""


class BusyError(QueryError):
    """The person's previous statement is still running."""


class NotFoundError(QueryError):
    """No such statement for this person."""


class Claims(Protocol):
    def ensure(self, subject: str) -> Pod: ...
    def wait_ready(self, pod: Pod, timeout: float) -> Pod: ...
    def extend(self, pod: Pod) -> None: ...
    def expire(self, pod: Pod) -> None: ...


class Connection(Protocol):
    """One person's link to their pod: one statement and one open result at a time."""

    def identify(self, token: str) -> None: ...
    def execute(self, sql: str) -> list[Column]: ...
    def fetchmany(self, size: int) -> list[Sequence[Any]]: ...
    def close_result(self) -> None: ...
    def interrupt(self) -> None: ...
    def abort(self) -> None: ...
    def alive(self) -> bool: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class Page:
    columns: list[Column]
    rows: list[list[Any]]
    more: bool
    pending: bool = False  # the statement is still running; ask again


def literal(value: str) -> str:
    """A SQL string literal; the only quoting the gateway needs, as every value is sent as SQL text."""
    return "'" + value.replace("'", "''") + "'"


def iceberg_identity(warehouse: str, rest_uri: str) -> Callable[[str], list[str]]:
    """The statements that make the pod's `lake` catalog act as the person holding `token`."""

    def statements(token: str) -> list[str]:
        return [
            "DETACH DATABASE IF EXISTS lake",
            f"CREATE OR REPLACE SECRET person (TYPE iceberg, TOKEN {literal(token)})",
            f"ATTACH {literal(warehouse)} AS lake (TYPE iceberg, ENDPOINT {literal(rest_uri)}, SECRET person, "
            "ACCESS_DELEGATION_MODE 'vended_credentials')",
        ]

    return statements


def jsonable(value: Any) -> Any:
    """A JSON-ready value: temporal values ISO 8601, decimals and UUIDs as text, bytes as base64."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, decimal.Decimal | uuid.UUID | dt.timedelta):
        return str(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, list | tuple):
        return [jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    return str(value)


def _reason(exc: Exception, secret: str) -> str:
    """What went wrong, for the log: the first line only, as DuckDB quotes the statement below it."""
    return str(exc).replace(secret, "***").partition("\n")[0]


class PodConnection:
    """A local DuckDB with `quack` loaded; every statement goes through `quack_query`, never ATTACH."""

    def __init__(
        self,
        db: duckdb.DuckDBPyConnection,
        address: str,
        quack_token: str,
        identity: Callable[[str], list[str]],
        abort: Callable[[], None] = lambda: None,
        on_close: Callable[[], None] = lambda: None,
    ) -> None:
        self._db = db
        self._address = address
        self._quack_token = quack_token
        self._identity = identity
        self._abort = abort
        self._on_close = on_close
        self._cursor: duckdb.DuckDBPyConnection | None = None

    def _remote(self, sql: str) -> duckdb.DuckDBPyConnection:
        cursor = self._db.cursor()
        self._cursor = cursor
        return cursor.execute(
            f"SELECT * FROM quack_query({literal(self._address)}, {literal(sql)}, disable_ssl => true, "
            f"token => {literal(self._quack_token)})"
        )

    def identify(self, token: str) -> None:
        self.close_result()
        for sql in self._identity(token):
            self._remote(sql).fetchall()
        self.close_result()

    def execute(self, sql: str) -> list[Column]:
        self.close_result()
        result = self._remote(sql)
        return [(str(name), str(kind)) for name, kind, *_ in result.description]

    def fetchmany(self, size: int) -> list[Sequence[Any]]:
        return list(self._cursor.fetchmany(size)) if self._cursor else []

    def close_result(self) -> None:
        cursor, self._cursor = self._cursor, None
        if cursor is not None:
            try:
                cursor.close()
            except duckdb.Error:
                pass  # still unwinding after an abort; the pod drops an unread result after its own TTL

    def interrupt(self) -> None:
        cursor = self._cursor
        if cursor is not None:
            cursor.interrupt()

    def abort(self) -> None:
        """Drop the link to the pod: a call blocked on a result that never comes fails at once."""
        self._abort()

    def alive(self) -> bool:
        try:
            self._db.cursor().execute(
                f"SELECT * FROM quack_query({literal(self._address)}, 'SELECT 1', disable_ssl => true, "
                f"token => {literal(self._quack_token)})"
            ).fetchall()
        except duckdb.Error as exc:
            log.warning("the query pod does not answer: %s", _reason(exc, self._quack_token))
            return False
        return True

    def close(self) -> None:
        self._abort()
        try:
            self.close_result()
            self._db.close()
        except duckdb.Error:
            pass  # a call still unwinding after abort; the connection is garbage once it returns
        self._on_close()


@dataclass
class _Statement:
    conn: Connection
    id: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    future: Future[list[Column]] = field(default_factory=Future)
    carry: list[Sequence[Any]] = field(default_factory=list)  # the row read ahead to know whether more remain
    cancelled: bool = False
    timed_out: bool = False  # stopped at the time limit; it stays the person's statement so they can be told
    closed: bool = False
    timer: threading.Timer | None = None
    limit: threading.Timer | None = None


@dataclass
class _Subject:
    """`conn_lock` is held for every use of `conn` (execute, fetch, close_result); only interrupt() and abort()
    are called without it. `guard` protects the other fields and is never held while waiting for `conn_lock`."""

    conn_lock: threading.Lock = field(default_factory=threading.Lock)
    guard: threading.Lock = field(default_factory=threading.Lock)
    conn: Connection | None = None
    pod: Pod | None = None
    statement: _Statement | None = None
    starting: bool = False  # a submit holds the connection and has not yet published its statement
    evicted: bool = False  # dropped from `_subjects`; a submit that still holds it must look the subject up again
    extended: float = float("-inf")  # when the pod's claim was last extended


class Sessions:
    """Per subject: one pod connection, one connection lock, one live statement. Subjects share nothing."""

    def __init__(
        self,
        claims: Claims,
        connect: Callable[[Pod], Connection],
        busy_wait: float = 30.0,
        first_page_wait: float = 1.0,
        abandon_after: float = 120.0,
        ready_timeout: float = 60.0,
        cancel_wait: float = 1.6,
        extend_every: float = 60.0,
        time_limit: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
        timer: Callable[..., Any] = threading.Timer,
        release: Callable[[str, str], None] = lambda subject, statement_id: None,
    ) -> None:
        self._claims = claims
        self._connect = connect
        self._busy_wait = busy_wait
        self._first_page_wait = first_page_wait
        self._abandon_after = abandon_after
        self._ready_timeout = ready_timeout
        self._cancel_wait = cancel_wait
        self._extend_every = extend_every
        self._time_limit = time_limit
        self._clock = clock
        self._timer = timer
        self._release = release  # told (subject, statement id) whenever a statement is dropped; must not block
        self._subjects: dict[str, _Subject] = {}
        self._guard = threading.Lock()

    def submit(self, subject: str, token: str, sql: str) -> str:
        """Start `sql` as `subject`; the statement id, once the first page is ready or `first_page_wait` passed."""
        while True:
            entry = self._entry(subject)
            lock = self._acquire(entry)
            if not entry.evicted:
                break
            lock.release()  # the idle entry was evicted while we waited; start again with a fresh one
        try:
            if entry.statement is not None:
                self._drop(entry, subject, entry.statement)
            statement = _Statement(self._connection(entry, subject))
            with entry.guard:
                entry.statement, entry.starting = statement, False
            # From here the worker owns the connection lock and releases it as soon as the statement has started.
            # It gets its own thread: an abandoned call may never return and must not take a shared worker with it.
            name = f"query-gateway-{subject_hash(subject)[:8]}"
            threading.Thread(target=self._run, args=(lock, statement, token, sql), name=name, daemon=True).start()
        except BaseException:
            with entry.guard:
                entry.starting = False
            lock.release()
            raise
        statement.limit = self._timer(self._time_limit, self._time_out, (subject, entry, statement))
        statement.limit.daemon = True
        statement.limit.start()
        self._arm(subject, entry, statement)
        wait([statement.future], timeout=self._first_page_wait)
        if statement.future.done():
            statement.future.result()
        return statement.id

    def page(self, subject: str, statement_id: str, size: int) -> Page:
        """The next `size` rows, and whether more remain."""
        entry, statement = self._find(subject, statement_id)
        pending = Page([], [], more=True, pending=True)
        done = wait([statement.future], timeout=self._first_page_wait).done
        self._refuse_timed_out(statement)  # first: a call wedged in DuckDB never ends its future
        self._keep_alive(entry)
        if not done:
            return pending
        columns = statement.future.result()
        if (lock := self._lock(entry, self._first_page_wait)) is None:
            return pending  # another use of the connection is finishing
        try:
            self._refuse_timed_out(statement)
            with entry.guard:  # re-checked now that nothing else can use the connection
                if entry.statement is not statement or statement.closed:
                    raise NotFoundError("statement not found")
            self._arm(subject, entry, statement)
            try:
                rows = statement.carry + statement.conn.fetchmany(size + 1 - len(statement.carry))
            except (duckdb.Error, OSError) as exc:
                raise self._failure(statement, str(exc), "") from None
            statement.carry = rows[size:]
            if not statement.carry:
                statement.conn.close_result()
            return Page(columns, [[jsonable(v) for v in row] for row in rows[:size]], more=bool(statement.carry))
        finally:
            lock.release()

    def cancel(self, subject: str, statement_id: str) -> None:
        """Stop the statement; the connection is free again when this returns."""
        entry, statement = self._find(subject, statement_id)
        with entry.guard:
            statement.cancelled = statement.closed = True
        if (lock := self._take(entry, statement)) is None:
            return  # a successor started meanwhile; this statement is already gone
        try:
            self._drop(entry, subject, statement)
        finally:
            lock.release()

    def current(self, subject: str) -> str | None:
        """The id of the subject's live statement, if any."""
        with self._guard:
            entry = self._subjects.get(subject)
        if entry is None:
            return None
        with entry.guard:
            statement = entry.statement
            return None if statement is None or statement.closed else statement.id

    def close(self) -> None:
        with self._guard:
            entries = list(self._subjects.items())
        for subject, entry in entries:
            if entry.conn is not None:
                entry.conn.close()
            statement = entry.statement
            if statement is not None:
                self._release(subject, statement.id)

    def _entry(self, subject: str) -> _Subject:
        with self._guard:
            return self._subjects.setdefault(subject, _Subject())

    def _find(self, subject: str, statement_id: str) -> tuple[_Subject, _Statement]:
        with self._guard:
            entry = self._subjects.get(subject)
        statement: _Statement | None = None
        if entry is not None:
            with entry.guard:
                statement = entry.statement
        if (
            entry is None
            or statement is None
            or not secrets.compare_digest(statement.id.encode(), statement_id.encode(errors="replace"))
        ):
            raise NotFoundError("statement not found")
        return entry, statement

    def _acquire(self, entry: _Subject) -> threading.Lock:
        """The lock for a new statement: wait if one is starting or executing, else take it from a stale fetch."""
        with entry.guard:
            current = entry.statement
            running = entry.starting or (current is not None and not current.future.done())
        lock = self._lock(entry, self._busy_wait) if running else self._take(entry, current)
        if lock is None:
            raise BusyError("your previous statement is still running; try again shortly")
        with entry.guard:
            entry.starting = True
        return lock

    def _lock(self, entry: _Subject, timeout: float) -> threading.Lock | None:
        """The subject's current connection lock, or None after `timeout`. Every acquisition goes through here: a
        lock replaced by an abandon while we waited is released and the new one tried, so no waiter ever runs on
        the replacement connection holding the old lock."""
        deadline = time.monotonic() + timeout
        while True:
            with entry.guard:
                lock = entry.conn_lock
            if lock.acquire(timeout=max(0.0, min(0.1, deadline - time.monotonic()))):
                with entry.guard:
                    if entry.conn_lock is lock:
                        return lock
                lock.release()
            if time.monotonic() >= deadline:
                return None

    def _owned(self, entry: _Subject, target: _Statement | None) -> bool:
        """Still the same holder this caller set out to stop (no other submit has started since)."""
        with entry.guard:
            return entry.statement is target and not entry.starting

    def _signal(self, entry: _Subject, target: _Statement | None, signal: Callable[[Connection], None]) -> bool:
        """Send `signal` to the connection only while `target` is still its holder: the check and the call are one
        step under the guard, so a successor's statement is never interrupted. Both signals are non-blocking."""
        with entry.guard:
            if entry.statement is not target or entry.starting:
                return False
            if entry.conn is not None:
                signal(entry.conn)
            return True

    def _take(self, entry: _Subject, target: _Statement | None) -> threading.Lock | None:
        """Get the connection lock from the holder `target` that may be blocked: interrupt it, abort its link, then
        abandon it. If another statement has started meanwhile, stop escalating and wait for it like any submit."""
        while True:
            for _ in range(8):  # repeated: an interrupt between two remote statements is lost
                if lock := self._lock(entry, self._cancel_wait / 8):
                    return lock
                # Quack only notices an interrupt while rows stream
                if not self._signal(entry, target, lambda conn: conn.interrupt()):
                    return self._lock(entry, self._busy_wait)
            if not self._signal(entry, target, lambda conn: conn.abort()):
                return self._lock(entry, self._busy_wait)
            if lock := self._lock(entry, self._cancel_wait):
                return lock
            if not self._owned(entry, target):
                return self._lock(entry, self._busy_wait)
            with entry.guard:
                stuck = entry.conn_lock
            self._abandon(entry, stuck)

    def _abandon(self, entry: _Subject, lock: threading.Lock) -> None:
        """A call stuck inside DuckDB ends once its link closes; the person gets a fresh lock, link and pod."""
        with entry.guard:
            if entry.conn_lock is not lock:
                return  # someone else already did
            entry.conn_lock = fresh = threading.Lock()
            fresh.acquire()  # held until the old pod is expired: a submit must not ensure() it meanwhile
            conn, pod, entry.conn, entry.pod = entry.conn, entry.pod, None, None
        try:
            if pod is not None:  # the pod is still computing the abandoned statement
                with contextlib.suppress(ClaimError):  # best effort: the idle TTL ends it
                    self._claims.expire(pod)
            if conn is not None:
                conn.close()
        finally:
            fresh.release()

    def _time_out(self, subject: str, entry: _Subject, statement: _Statement) -> None:
        """Stop a statement that reached the time limit the way a cancel does, but keep it so its next page says why."""
        with entry.guard:
            if entry.statement is not statement or statement.closed:
                return
            statement.timed_out = True
        if (lock := self._take(entry, statement)) is None:
            return  # a successor started meanwhile
        try:
            with entry.guard:
                if entry.statement is not statement or statement.closed:
                    return
            if entry.conn is statement.conn:  # and the connection was not abandoned
                statement.conn.close_result()
            self._arm(subject, entry, statement)
        finally:
            lock.release()

    def _refuse_timed_out(self, statement: _Statement) -> None:
        if statement.timed_out:
            raise TimeLimitError(self._time_limit_message)

    @property
    def _time_limit_message(self) -> str:
        return f"the query was stopped: it ran longer than {self._time_limit / 60:g} minutes"

    def _drop(self, entry: _Subject, subject: str, statement: _Statement) -> None:
        """With the connection lock held: forget `statement` and close its result, unless a successor replaced it."""
        with entry.guard:
            statement.closed = True
            for timer in (statement.timer, statement.limit):
                if timer is not None:
                    timer.cancel()
            current = entry.statement is statement
            if current:
                entry.statement = None
        if current:
            self._release(subject, statement.id)
        if current and entry.conn is statement.conn:  # and the connection was not abandoned
            statement.conn.close_result()

    def _connection(self, entry: _Subject, subject: str) -> Connection:
        try:
            pod = self._claims.ensure(subject)
            if not pod.fqdn:
                pod = self._claims.wait_ready(pod, self._ready_timeout)
        except ClaimError as exc:
            raise UnavailableError(f"your query pod is not available: {exc}") from None
        if entry.conn is None or entry.pod is None or entry.pod.name != pod.name:
            if entry.conn is not None:
                entry.conn.close()
            entry.conn, entry.pod = self._connect(pod), pod
        entry.extended = self._clock()  # ensure() extended the claim
        return entry.conn

    def _keep_alive(self, entry: _Subject) -> None:
        """A statement longer than the claim's idle TTL must not lose its pod: extend, at most once a minute."""
        pod = entry.pod
        if pod is None or self._clock() - entry.extended < self._extend_every:
            return
        entry.extended = self._clock()
        with contextlib.suppress(ClaimError):
            self._claims.extend(pod)

    def _run(self, lock: threading.Lock, statement: _Statement, token: str, sql: str) -> None:
        conn = statement.conn
        try:
            try:
                conn.identify(token)
            except (duckdb.Error, OSError) as exc:
                failure = self._failure(statement, "", SIGN_IN_FAILED)
                if isinstance(failure, CatalogDeniedError):
                    log.warning("the catalog sign-in on a query pod failed: %s", _reason(exc, token))
                raise failure from None
            try:
                statement.future.set_result(conn.execute(sql))
            except (duckdb.Error, OSError) as exc:
                raise self._failure(statement, str(exc).replace(token, "***"), "") from None
        except QueryError as exc:
            statement.future.set_exception(exc)
        finally:
            lock.release()

    def _failure(self, statement: _Statement, message: str, fallback: str) -> QueryError:
        if statement.cancelled:
            return KilledError(CANCELLED)
        if statement.timed_out:
            return TimeLimitError(self._time_limit_message)
        if not statement.conn.alive():
            return KilledError(POD_GONE)
        return CatalogDeniedError(fallback) if fallback else QueryError(message)

    def _arm(self, subject: str, entry: _Subject, statement: _Statement) -> None:
        if statement.timer is not None:
            statement.timer.cancel()
        statement.timer = self._timer(self._abandon_after, self._expire, (subject, entry, statement))
        statement.timer.daemon = True
        statement.timer.start()

    def _expire(self, subject: str, entry: _Subject, statement: _Statement) -> None:
        """Close an unfetched result and release the idle subject's connection. Never waits: in use means not idle."""
        if not statement.future.done() and not statement.timed_out:
            self._arm(subject, entry, statement)
            return
        with entry.guard:
            if entry.statement is not statement or statement.closed:
                return  # stale: replaced or cancelled since this timer was set
        if (lock := self._lock(entry, 0)) is None:
            self._arm(subject, entry, statement)  # a fetch is running: the statement is in use, try again later
            return
        try:
            with entry.guard:
                if entry.statement is not statement or statement.closed or entry.conn_lock is not lock:
                    return
                statement.closed, entry.statement, entry.evicted = True, None, True
                if statement.limit is not None:
                    statement.limit.cancel()
                conn, entry.conn, entry.pod = entry.conn, None, None
            with self._guard:
                if self._subjects.get(subject) is entry:
                    del self._subjects[subject]
            if conn is not None:
                conn.close()  # also drops the result
            self._release(subject, statement.id)
        finally:
            lock.release()
