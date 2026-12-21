"""Run one person's SQL on their DuckDB pod over Quack, one statement at a time."""

from __future__ import annotations

import base64
import datetime as dt
import decimal
import math
import secrets
import select
import socket
import ssl
import threading
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Protocol

import duckdb

from .claims import ClaimError, Pod

QUACK_TLS_PORT = 9495
POD_GONE = "the query was too large or was stopped; run it again"
CANCELLED = "the statement was cancelled"
SIGN_IN_FAILED = "could not sign you in to the catalog on your query pod"

Column = tuple[str, str]  # (name, DuckDB type)


class QueryError(Exception):
    """A failure whose message is safe to show to the person who ran the statement."""


class BusyError(QueryError):
    """The person's previous statement is still running."""


class NotFoundError(QueryError):
    """No such statement for this person."""


class Claims(Protocol):
    def ensure(self, subject: str) -> Pod: ...
    def wait_ready(self, pod: Pod, timeout: float) -> Pod: ...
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
        except duckdb.Error:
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


class TlsForwarder:
    """A 127.0.0.1 port that carries plain bytes to the pod's TLS port, checking its certificate in Python."""

    def __init__(self, host: str, port: int, ca_file: str) -> None:
        self._host = host
        self._port = port
        self._context = ssl.create_default_context(cafile=ca_file)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self._sockets: set[socket.socket] = set()
        self._guard = threading.Lock()
        threading.Thread(target=self._accept, name=f"tls-forwarder-{self.port}", daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), name="tls-forwarder-conn", daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        try:
            upstream = self._context.wrap_socket(
                socket.create_connection((self._host, self._port), timeout=10), server_hostname=self._host
            )
            upstream.settimeout(None)
        except OSError:  # includes ssl.SSLError: an unverified pod gets no bytes at all
            client.close()
            return
        with self._guard:
            self._sockets |= {client, upstream}
        self._relay(client, upstream)

    def _relay(self, client: socket.socket, upstream: ssl.SSLSocket) -> None:
        """Both directions on one thread: an SSL object is not safe to read and write from two threads."""
        peer: dict[socket.socket, socket.socket] = {client: upstream, upstream: client}
        try:
            while True:
                for source in select.select([client, upstream], [], [])[0]:
                    while True:
                        data = source.recv(65536)
                        if not data:
                            return
                        peer[source].sendall(data)
                        if source is not upstream or not upstream.pending():
                            break
        except (OSError, ValueError):  # ValueError: a socket closed by reset() under select
            pass
        finally:
            for sock in (client, upstream):
                sock.close()
                with self._guard:
                    self._sockets.discard(sock)

    def close(self) -> None:
        self._listener.close()
        self.reset()

    def reset(self) -> None:
        """Cut every open stream; new ones are still accepted."""
        with self._guard:
            sockets, self._sockets = self._sockets, set()
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)  # wakes a pump blocked in recv
            except OSError:
                pass
            sock.close()


class TlsConnector:
    """Opens a `PodConnection` through a certificate-checking forwarder to the pod's Quack TLS port."""

    def __init__(self, ca_file: str, warehouse: str, rest_uri: str) -> None:
        self._ca_file = ca_file
        self._identity = iceberg_identity(warehouse, rest_uri)

    def __call__(self, pod: Pod) -> Connection:
        if not pod.fqdn:
            raise QueryError("the query pod is not ready")
        forwarder = TlsForwarder(pod.fqdn, QUACK_TLS_PORT, self._ca_file)
        # The gateway image must ship the `quack` extension: nothing is installed at run time.
        db = duckdb.connect(config={"autoinstall_known_extensions": False, "autoload_known_extensions": False})
        db.execute("LOAD quack")
        address = f"quack:127.0.0.1:{forwarder.port}"
        return PodConnection(db, address, pod.token, self._identity, forwarder.reset, forwarder.close)


@dataclass
class _Statement:
    conn: Connection
    id: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    future: Future[list[Column]] = field(default_factory=Future)
    io: threading.Lock = field(default_factory=threading.Lock)  # guards the open result
    carry: list[Sequence[Any]] = field(default_factory=list)  # the row read ahead to know whether more remain
    cancelled: bool = False
    closed: bool = False
    timer: threading.Timer | None = None


@dataclass
class _Subject:
    lock: threading.Lock = field(default_factory=threading.Lock)  # held while a statement is starting
    conn: Connection | None = None
    pod: Pod | None = None
    statement: _Statement | None = None


class Sessions:
    """Per subject: one pod connection, one lock, one live statement. Subjects share nothing."""

    def __init__(
        self,
        claims: Claims,
        connect: Callable[[Pod], Connection],
        busy_wait: float = 30.0,
        first_page_wait: float = 1.0,
        abandon_after: float = 120.0,
        ready_timeout: float = 60.0,
        cancel_wait: float = 1.6,
        workers: int = 8,
    ) -> None:
        self._claims = claims
        self._connect = connect
        self._busy_wait = busy_wait
        self._first_page_wait = first_page_wait
        self._abandon_after = abandon_after
        self._ready_timeout = ready_timeout
        self._cancel_wait = cancel_wait
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="query-gateway")
        self._subjects: dict[str, _Subject] = {}
        self._guard = threading.Lock()

    def submit(self, subject: str, token: str, sql: str) -> str:
        """Start `sql` as `subject`; the statement id, once the first page is ready or `first_page_wait` passed."""
        entry = self._entry(subject)
        lock = entry.lock
        if not lock.acquire(timeout=self._busy_wait):
            raise BusyError("your previous statement is still running; try again shortly")
        try:
            self._close_statement(entry)
            statement = _Statement(self._connection(entry, subject))
            entry.statement = statement
            # From here the worker owns the lock and releases it as soon as the statement has started.
            self._pool.submit(self._run, lock, statement, token, sql)
        except BaseException:
            lock.release()
            raise
        self._arm(entry, statement)
        wait([statement.future], timeout=self._first_page_wait)
        if statement.future.done():
            statement.future.result()
        return statement.id

    def page(self, subject: str, statement_id: str, size: int) -> Page:
        """The next `size` rows, and whether more remain."""
        entry, statement = self._find(subject, statement_id)
        if not wait([statement.future], timeout=self._first_page_wait).done:
            return Page([], [], more=True, pending=True)
        columns = statement.future.result()
        with statement.io:
            if statement.closed:
                raise NotFoundError("statement not found")
            self._arm(entry, statement)
            try:
                rows = statement.carry + statement.conn.fetchmany(size + 1 - len(statement.carry))
            except (duckdb.Error, OSError) as exc:
                raise self._failure(statement, str(exc), "") from None
            statement.carry = rows[size:]
            if not statement.carry:
                statement.conn.close_result()
            return Page(columns, [[jsonable(v) for v in row] for row in rows[:size]], more=bool(statement.carry))

    def cancel(self, subject: str, statement_id: str) -> None:
        """Interrupt the statement; the person's lock is free again when this returns."""
        entry, statement = self._find(subject, statement_id)
        statement.cancelled = True
        for _ in range(8):  # repeated: an interrupt between two remote statements is lost
            statement.conn.interrupt()
            if wait([statement.future], timeout=self._cancel_wait / 8).done:
                break
        else:  # Quack only notices an interrupt while rows stream; otherwise drop the link to the pod
            statement.conn.abort()
            if not wait([statement.future], timeout=self._cancel_wait).done:
                self._abandon(entry)
        self._close_statement(entry, statement)

    def _abandon(self, entry: _Subject) -> None:
        """A call stuck inside DuckDB ends once its link closes; the person gets a fresh lock, link and pod."""
        entry.lock = threading.Lock()
        conn, pod, entry.conn, entry.pod = entry.conn, entry.pod, None, None
        if pod is not None:  # the pod is still computing the abandoned statement and would be shared with the next
            try:
                self._claims.expire(pod)
            except ClaimError:
                pass  # best effort: the idle TTL ends it
        if conn is not None:
            conn.close()

    def close(self) -> None:
        with self._guard:
            entries = list(self._subjects.values())
        for entry in entries:
            self._close_statement(entry)
            if entry.conn is not None:
                entry.conn.close()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _entry(self, subject: str) -> _Subject:
        with self._guard:
            return self._subjects.setdefault(subject, _Subject())

    def _find(self, subject: str, statement_id: str) -> tuple[_Subject, _Statement]:
        with self._guard:
            entry = self._subjects.get(subject)
        statement = entry.statement if entry else None
        if entry is None or statement is None or not secrets.compare_digest(statement.id, statement_id):
            raise NotFoundError("statement not found")
        return entry, statement

    def _connection(self, entry: _Subject, subject: str) -> Connection:
        try:
            pod = self._claims.ensure(subject)
            if not pod.fqdn:
                pod = self._claims.wait_ready(pod, self._ready_timeout)
        except ClaimError as exc:
            raise QueryError(f"your query pod is not available: {exc}") from None
        if entry.conn is None or entry.pod is None or entry.pod.name != pod.name:
            if entry.conn is not None:
                entry.conn.close()
            entry.conn, entry.pod = self._connect(pod), pod
        return entry.conn

    def _run(self, lock: threading.Lock, statement: _Statement, token: str, sql: str) -> None:
        conn = statement.conn
        try:
            try:
                conn.identify(token)
            except (duckdb.Error, OSError) as exc:
                raise self._failure(statement, str(exc), SIGN_IN_FAILED) from None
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
            return QueryError(CANCELLED)
        if not statement.conn.alive():
            return QueryError(POD_GONE)
        return QueryError(fallback or message)

    def _close_statement(self, entry: _Subject, statement: _Statement | None = None) -> None:
        statement = statement or entry.statement
        if statement is None:
            return
        statement.conn.interrupt()  # a result being paged must not hold up its successor
        with statement.io:
            statement.closed = True
            if statement.timer is not None:
                statement.timer.cancel()
            statement.conn.close_result()
        if entry.statement is statement:
            entry.statement = None

    def _arm(self, entry: _Subject, statement: _Statement) -> None:
        if statement.timer is not None:
            statement.timer.cancel()
        statement.timer = threading.Timer(self._abandon_after, self._expire, (entry, statement))
        statement.timer.daemon = True
        statement.timer.start()

    def _expire(self, entry: _Subject, statement: _Statement) -> None:
        if statement.future.done():
            self._close_statement(entry, statement)
        else:
            self._arm(entry, statement)
