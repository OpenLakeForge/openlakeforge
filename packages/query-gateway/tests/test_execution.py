"""Sessions against a fake pod connection; the forwarder against a local TLS server."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

import duckdb
import pytest

from openlakeforge_query_gateway.claims import Pod
from openlakeforge_query_gateway.execution import (
    POD_GONE,
    BusyError,
    CatalogDeniedError,
    Column,
    NotFoundError,
    PodConnection,
    QueryError,
    Sessions,
    TimeLimitError,
    iceberg_identity,
    jsonable,
)


class FakeConnection:
    def __init__(self, pod: Pod, rows: int = 5) -> None:
        self.pod = pod
        self.rows = rows
        self.identified: list[str] = []
        self.block = threading.Event()  # set: execute returns
        self.hold = False
        self.hold_fetch = False
        self.delay = 0.0  # how long a statement takes to start
        self.interrupted_while_active = 0  # interrupts that hit an executing statement
        self.active = self.peak = 0  # statements executing now, and at most at once
        self.pause_fetch = False  # fetchmany waits for `proceed` before returning
        self.fetched = threading.Event()
        self.proceed = threading.Event()
        self.deaf = False  # ignores interrupt(), like a pod computing before its first row
        self.stuck = False  # ignores abort() too, like a call wedged inside DuckDB
        self.fail: str | None = None
        self.is_alive = True
        self.closed = False
        self.interrupts = 0
        self.results_closed = 0
        self._left: list[Sequence[Any]] = []
        self._interrupted = threading.Event()

    def identify(self, token: str) -> None:
        self.identified.append(token)

    def execute(self, sql: str) -> list[Column]:
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            return self._execute(sql)
        finally:
            self.active -= 1

    def _execute(self, sql: str) -> list[Column]:
        if self.hold:
            self._interrupted.clear()
            while not self.block.wait(0.01):
                if self._interrupted.is_set():
                    raise duckdb.InterruptException("INTERRUPT Error: Interrupted!")
        if self.fail:
            raise duckdb.Error(self.fail)
        time.sleep(self.delay)
        self._left = [(i, f"row {i}") for i in range(self.rows)]
        return [("n", "BIGINT"), ("s", "VARCHAR")]

    def fetchmany(self, size: int) -> list[Sequence[Any]]:
        if self.pause_fetch:
            self.fetched.set()
            self.proceed.wait(5)
        if self.hold_fetch:
            self._interrupted.clear()
            while not self.block.wait(0.01):
                if self._interrupted.is_set():
                    raise duckdb.InterruptException("INTERRUPT Error: Interrupted!")
        taken, self._left = self._left[:size], self._left[size:]
        return taken

    def close_result(self) -> None:
        self.results_closed += 1
        self._left = []

    def interrupt(self) -> None:
        self.interrupts += 1
        self.interrupted_while_active += self.active
        if not self.deaf:
            self._interrupted.set()

    def abort(self) -> None:
        if not self.stuck:
            self._interrupted.set()

    def alive(self) -> bool:
        return self.is_alive

    def close(self) -> None:
        self.closed = True


class FakeClaims:
    def __init__(self) -> None:
        self.expired: list[str] = []
        self.expire_entered = threading.Event()
        self.expire_gate = threading.Event()
        self.expire_gate.set()
        self._generation: dict[str, int] = {}
        self._owner: dict[str, str] = {}
        self.extended: list[str] = []

    def ensure(self, subject: str) -> Pod:
        generation = self._generation.get(subject, 0)
        name = f"claim-{subject}" + (f"-{generation}" if generation else "")
        self._owner[name] = subject
        return Pod(name, "quack-token", f"{subject}.pods")

    def expire(self, pod: Pod) -> None:
        self.expire_entered.set()
        self.expire_gate.wait(5)  # a slow API call, when a test clears the gate
        self.expired.append(pod.name)
        subject = self._owner[pod.name]
        self._generation[subject] = self._generation.get(subject, 0) + 1

    def extend(self, pod: Pod) -> None:
        self.extended.append(pod.name)

    def wait_ready(self, pod: Pod, timeout: float) -> Pod:
        return pod


class FakeTimer:
    def __init__(self, function: Callable[..., None], args: tuple[Any, ...]) -> None:
        self.function, self.args, self.daemon, self.cancelled = function, args, False, False

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        self.function(*self.args)


class FakeTimers:
    def __init__(self) -> None:
        self.timers: list[FakeTimer] = []

    def __call__(self, interval: float, function: Callable[..., None], args: tuple[Any, ...]) -> FakeTimer:
        self.timers.append(FakeTimer(function, args))
        return self.timers[-1]

    def fire_last(self) -> None:
        self.timers[-1].fire()


def sessions(
    claims: FakeClaims | None = None, delay: float = 0.0, **options: Any
) -> tuple[Sessions, dict[str, FakeConnection]]:
    connections: dict[str, FakeConnection] = {}

    def connect(pod: Pod) -> FakeConnection:
        connections[pod.name] = FakeConnection(pod)
        connections[pod.name].delay = delay
        return connections[pod.name]

    return Sessions(claims or FakeClaims(), connect, **options), connections


def test_paging_reports_more_until_the_last_row() -> None:
    s, _ = sessions()
    statement = s.submit("ann", "tok", "select")
    first = s.page("ann", statement, 3)
    assert (first.rows, first.more) == ([[0, "row 0"], [1, "row 1"], [2, "row 2"]], True)
    assert first.columns == [("n", "BIGINT"), ("s", "VARCHAR")]
    last = s.page("ann", statement, 3)
    assert (len(last.rows), last.more) == (2, False)


def test_two_subjects_share_no_connection_and_no_statement() -> None:
    s, connections = sessions()
    ann = s.submit("ann", "tok-a", "select")
    bob = s.submit("bob", "tok-b", "select")
    assert ann != bob
    assert connections["claim-ann"] is not connections["claim-bob"]
    assert connections["claim-ann"].identified == ["tok-a"]
    with pytest.raises(NotFoundError):
        s.page("bob", ann, 10)
    with pytest.raises(NotFoundError):
        s.cancel("bob", ann)
    assert s.page("ann", ann, 10).rows


def test_a_new_statement_replaces_the_previous_result_on_the_same_connection() -> None:
    s, connections = sessions()
    first = s.submit("ann", "tok", "select")
    second = s.submit("ann", "tok", "select")
    assert len(connections) == 1
    with pytest.raises(NotFoundError):
        s.page("ann", first, 10)
    assert s.page("ann", second, 10).rows


def test_busy_then_cancel_frees_the_lock_at_once() -> None:
    s, connections = sessions(busy_wait=0.1, first_page_wait=0.05)
    s.submit("ann", "tok", "select")
    connections["claim-ann"].hold = True
    running = s.submit("ann", "tok", "select")
    assert s.page("ann", running, 10).pending
    with pytest.raises(BusyError):
        s.submit("ann", "tok", "select")
    s.cancel("ann", running)
    connections["claim-ann"].hold = False
    assert s.page("ann", s.submit("ann", "tok", "select"), 10).rows


def test_cancel_drops_the_link_when_the_pod_ignores_the_interrupt() -> None:
    s, connections = sessions(first_page_wait=0.05, cancel_wait=0.1)
    s.submit("ann", "tok", "select")
    connections["claim-ann"].hold = connections["claim-ann"].deaf = True
    running = s.submit("ann", "tok", "select")
    s.cancel("ann", running)
    connections["claim-ann"].hold = connections["claim-ann"].deaf = False
    assert s.page("ann", s.submit("ann", "tok", "select"), 10).rows


def test_a_wedged_call_is_abandoned_and_its_pod_expired_so_the_next_statement_gets_a_new_one() -> None:
    claims = FakeClaims()
    s, connections = sessions(claims, first_page_wait=0.05, cancel_wait=0.1)
    s.submit("ann", "tok", "select")
    wedged = connections["claim-ann"]
    wedged.hold = wedged.deaf = wedged.stuck = True
    running = s.submit("ann", "tok", "select")
    s.cancel("ann", running)
    assert wedged.closed
    assert s.page("ann", s.submit("ann", "tok", "select"), 10).rows
    assert claims.expired == ["claim-ann"]
    assert connections["claim-ann-1"] is not wedged
    wedged.block.set()  # let the stuck thread end


def test_a_statement_that_fails_quickly_raises_from_submit_without_the_token() -> None:
    s, connections = sessions()
    s.submit("ann", "tok", "select")
    connections["claim-ann"].fail = "Binder Error: secret-token is not a column"
    with pytest.raises(QueryError) as error:
        s.submit("ann", "secret-token", "select")
    assert "secret-token" not in str(error.value)
    assert error.value.__cause__ is None


def test_a_vanished_pod_gives_the_run_it_again_error() -> None:
    s, connections = sessions()
    s.submit("ann", "tok", "select")
    connections["claim-ann"].fail = "connection reset"
    connections["claim-ann"].is_alive = False
    with pytest.raises(QueryError, match=POD_GONE):
        s.submit("ann", "tok", "select")


def test_the_log_says_why_a_pod_does_not_answer_without_a_token_or_the_statement(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with duckdb.connect() as db:  # no quack here: the call fails as it does when an extension is missing
        db.execute("SET autoinstall_known_extensions = false")
        db.execute("SET autoload_known_extensions = false")
        assert not PodConnection(db, "quack:127.0.0.1:1", "quack-secret", lambda token: []).alive()
    assert "the query pod does not answer: Catalog Error" in caplog.text
    assert "quack-secret" not in caplog.text and "SELECT" not in caplog.text


def test_the_log_says_why_the_catalog_sign_in_failed_without_the_token(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: FakeConnection, token: str) -> None:
        raise duckdb.IOException(f"401 for {token}\nLINE 1: CREATE SECRET")

    monkeypatch.setattr(FakeConnection, "identify", refuse)
    s, _ = sessions()
    with pytest.raises(CatalogDeniedError):
        s.submit("ann", "secret-token", "select")
    assert "the catalog sign-in on a query pod failed: 401 for ***" in caplog.text
    assert "secret-token" not in caplog.text and "LINE 1" not in caplog.text


def test_an_unfetched_result_is_closed_and_its_idle_connection_released_after_the_abandon_time() -> None:
    timers = FakeTimers()
    s, connections = sessions(timer=timers)
    statement = s.submit("ann", "tok", "select")
    first = connections["claim-ann"]
    timers.fire_last()
    assert first.closed
    with pytest.raises(NotFoundError):
        s.page("ann", statement, 10)
    assert s.page("ann", s.submit("ann", "tok", "select"), 10).rows
    assert connections["claim-ann"] is not first


def test_values_become_json_ready() -> None:
    import datetime as dt
    import decimal
    import uuid

    value = {"d": dt.date(2026, 1, 2), "n": decimal.Decimal("1.50"), "b": b"\x00\xff", "l": [uuid.UUID(int=1)]}
    assert jsonable(value) == {
        "d": "2026-01-02",
        "n": "1.50",
        "b": "AP8=",
        "l": ["00000000-0000-0000-0000-000000000001"],
    }
    assert jsonable(float("nan")) == "nan"


def test_the_token_is_quoted_as_a_sql_literal() -> None:
    drop, secret, attach = iceberg_identity("lakehouse_dev", "http://polaris:8181/api/catalog")("a'b")
    assert "TOKEN 'a''b'" in secret
    assert drop == "DETACH DATABASE IF EXISTS lake"
    assert "ATTACH 'lakehouse_dev' AS lake (TYPE iceberg, ENDPOINT 'http://polaris:8181/api/catalog'" in attach
    assert "ACCESS_DELEGATION_MODE 'vended_credentials'" in attach


def test_an_expiry_for_a_replaced_statement_leaves_the_new_one_alone() -> None:
    timers = FakeTimers()
    s, _ = sessions(timer=timers)
    old = s.submit("ann", "tok", "select")
    stale = timers.timers[-1]
    new = s.submit("ann", "tok", "select")
    stale.fire()  # a timer that was already running when the statement was replaced
    assert old != new
    assert len(s.page("ann", new, 10).rows) == 5


def test_cancelling_a_replaced_statement_leaves_the_new_one_alone() -> None:
    s, connections = sessions()
    old = s.submit("ann", "tok", "select")
    new = s.submit("ann", "tok", "select")
    with pytest.raises(NotFoundError):
        s.cancel("ann", old)
    assert connections["claim-ann"].interrupts == 0  # the idle connection was free: nothing to interrupt
    assert len(s.page("ann", new, 10).rows) == 5


def test_a_long_statement_extends_its_claim_at_most_once_a_minute() -> None:
    now = [0.0]
    claims = FakeClaims()
    s, _ = sessions(claims, clock=lambda: now[0])
    statement = s.submit("ann", "tok", "select")
    for moment in (10.0, 59.0):
        now[0] = moment
        s.page("ann", statement, 1)
    assert claims.extended == []
    for moment in (61.0, 90.0, 121.0):
        now[0] = moment
        s.page("ann", statement, 1)
    assert claims.extended == ["claim-ann", "claim-ann"]


def test_a_statement_still_computing_extends_its_claim_while_it_is_polled() -> None:
    now = [0.0]
    claims = FakeClaims()
    s, connections = sessions(claims, clock=lambda: now[0], first_page_wait=0.02)
    s.submit("ann", "tok", "select")
    connections["claim-ann"].hold = True
    statement = s.submit("ann", "tok", "select")
    now[0] = 61.0
    assert s.page("ann", statement, 1).pending
    connections["claim-ann"].block.set()
    assert claims.extended == ["claim-ann"]


@pytest.mark.parametrize("wedged", [False, True])
def test_a_statement_computing_past_the_time_limit_is_stopped_and_says_so(wedged: bool) -> None:
    claims = FakeClaims()
    s, connections = sessions(claims, first_page_wait=0.02, cancel_wait=0.1, time_limit=0.3)
    s.submit("ann", "tok", "select")
    conn = connections["claim-ann"]
    conn.hold, conn.deaf, conn.stuck = True, wedged, wedged
    statement = s.submit("ann", "tok", "select")
    deadline = time.monotonic() + 5
    with pytest.raises(TimeLimitError, match="it ran longer than 0.005 minutes"):
        while time.monotonic() < deadline:
            s.page("ann", statement, 10)
    conn.hold = False
    assert s.page("ann", s.submit("ann", "tok", "select"), 10).rows
    assert claims.expired == (["claim-ann"] if wedged else [])  # only a pod that is still computing is replaced
    conn.block.set()  # let a stuck thread end


def test_a_fetch_blocked_at_the_time_limit_is_stopped_and_says_so() -> None:
    s, connections = sessions(cancel_wait=0.1, time_limit=0.2)
    statement = s.submit("ann", "tok", "select")
    conn = connections["claim-ann"]
    conn.hold_fetch = True
    threading.Timer(3, conn.block.set).start()  # without the limit the fetch ends here and the test fails
    with pytest.raises(TimeLimitError):
        s.page("ann", statement, 1)


def test_a_time_limit_for_a_replaced_statement_leaves_the_new_one_alone() -> None:
    timers = FakeTimers()
    s, connections = sessions(timer=timers)
    s.submit("ann", "tok", "select")
    limit = timers.timers[0]
    new = s.submit("ann", "tok", "select")
    assert limit.cancelled
    limit.fire()  # it was already running when the statement was replaced
    assert connections["claim-ann"].interrupts == 0
    assert len(s.page("ann", new, 10).rows) == 5


def test_a_timed_out_statement_is_forgotten_after_the_abandon_time() -> None:
    timers = FakeTimers()
    s, connections = sessions(timer=timers)
    statement = s.submit("ann", "tok", "select")
    timers.timers[0].fire()
    assert connections["claim-ann"].results_closed == 1
    with pytest.raises(TimeLimitError):
        s.page("ann", statement, 1)
    timers.fire_last()
    with pytest.raises(NotFoundError):
        s.page("ann", statement, 1)


def test_abandoned_calls_do_not_exhaust_other_subjects() -> None:
    s, connections = sessions(first_page_wait=0.02, cancel_wait=0.05)
    wedged = []
    for n in range(10):  # more than any small shared pool
        subject = f"wedged-{n}"
        s.submit(subject, "tok", "select")
        conn = connections[f"claim-{subject}"]
        conn.hold = conn.deaf = conn.stuck = True
        wedged.append(conn)
        s.cancel(subject, s.submit(subject, "tok", "select"))
    assert s.page("bob", s.submit("bob", "tok", "select"), 10).rows
    for conn in wedged:
        conn.block.set()


def test_cancel_ends_a_fetch_the_pod_never_answers_and_the_next_statement_runs() -> None:
    s, connections = sessions(first_page_wait=0.05, cancel_wait=0.1)
    statement = s.submit("ann", "tok", "select")
    conn = connections["claim-ann"]
    conn.hold_fetch = conn.deaf = True
    errors: list[Exception] = []

    def fetch() -> None:
        try:
            s.page("ann", statement, 1)
        except QueryError as exc:
            errors.append(exc)

    paging = threading.Thread(target=fetch, daemon=True)
    paging.start()
    time.sleep(0.2)  # the fetch is now blocked on the pod

    started = time.monotonic()
    s.cancel("ann", statement)
    assert time.monotonic() - started < 2.0
    paging.join(2.0)
    assert not paging.is_alive() and errors

    conn.hold_fetch = conn.deaf = False
    assert s.page("ann", s.submit("ann", "tok", "select"), 10).rows


def test_a_page_finishing_after_its_statement_was_replaced_does_not_close_the_successor() -> None:
    s, connections = sessions()
    old = s.submit("ann", "tok", "select")
    conn = connections["claim-ann"]
    conn.pause_fetch = True
    paging = threading.Thread(target=lambda: s.page("ann", old, 100), daemon=True)
    paging.start()
    assert conn.fetched.wait(2)  # the old page has its rows and has not yet closed the result
    new: list[str] = []
    submitting = threading.Thread(target=lambda: new.append(s.submit("ann", "tok", "select")), daemon=True)
    submitting.start()
    time.sleep(0.05)
    conn.proceed.set()  # the old page now finishes while the replacement waits for it to be quiet
    submitting.join(5)
    paging.join(5)
    assert len(s.page("ann", new[0], 10).rows) == 5


def test_a_cancel_during_a_blocked_fetch_then_a_new_statement_never_shares_the_connection() -> None:
    s, connections = sessions(first_page_wait=0.05, cancel_wait=0.1)
    old = s.submit("ann", "tok", "select")
    conn = connections["claim-ann"]
    conn.hold_fetch = conn.deaf = True

    def fetch_old() -> None:
        with contextlib.suppress(QueryError):
            s.page("ann", old, 1)

    paging = threading.Thread(target=fetch_old, daemon=True)
    paging.start()
    time.sleep(0.2)  # the old page is blocked in its fetch
    new: list[str] = []
    cancelling = threading.Thread(target=lambda: s.cancel("ann", old), daemon=True)
    cancelling.start()
    time.sleep(0.02)
    conn.hold_fetch = conn.deaf = False  # the next statement's fetch must not be eaten by the old one
    new.append(s.submit("ann", "tok", "select"))
    cancelling.join(5)
    paging.join(5)
    assert len(s.page("ann", new[0], 10).rows) == 5


def test_an_expiry_during_a_long_fetch_leaves_the_statement_usable() -> None:
    timers = FakeTimers()
    s, connections = sessions(timer=timers)
    statement = s.submit("ann", "tok", "select")
    conn = connections["claim-ann"]
    conn.pause_fetch = True
    paging = threading.Thread(target=lambda: s.page("ann", statement, 1), daemon=True)
    paging.start()
    assert conn.fetched.wait(2)  # the page is inside fetchmany, holding the connection
    timers.fire_last()  # the abandon time passes while it is still fetching
    conn.proceed.set()
    paging.join(5)
    assert len(s.page("ann", statement, 10).rows) == 4


def test_a_submit_waiting_while_the_connection_is_abandoned_never_runs_beside_its_successor() -> None:
    s, connections = sessions(delay=0.1, first_page_wait=0.05, cancel_wait=0.1, busy_wait=5)
    s.submit("ann", "tok", "select")
    wedged = connections["claim-ann"]
    wedged.hold = wedged.deaf = wedged.stuck = True
    stuck = s.submit("ann", "tok", "select")

    def waiting_submit() -> None:
        with contextlib.suppress(QueryError):
            s.submit("ann", "tok", "select")

    waiting = threading.Thread(target=waiting_submit, daemon=True)
    waiting.start()
    time.sleep(0.05)
    s.cancel("ann", stuck)  # abandons the wedged connection, with a submit waiting for its lock
    s.submit("ann", "tok", "select")  # runs on the replacement connection
    wedged.block.set()  # the wedged call returns and releases the old lock
    waiting.join(5)
    assert not waiting.is_alive()
    assert connections["claim-ann-1"].peak == 1


def test_a_submit_during_an_abandon_never_gets_the_pod_being_expired() -> None:
    claims = FakeClaims()
    s, connections = sessions(claims, first_page_wait=0.05, cancel_wait=0.1)
    s.submit("ann", "tok", "select")
    wedged = connections["claim-ann"]
    wedged.hold = wedged.deaf = wedged.stuck = True
    stuck = s.submit("ann", "tok", "select")
    claims.expire_gate.clear()
    cancelling = threading.Thread(target=lambda: s.cancel("ann", stuck), daemon=True)
    cancelling.start()
    assert claims.expire_entered.wait(3)  # the old pod's expiry is in flight
    new: list[str] = []
    submitting = threading.Thread(target=lambda: new.append(s.submit("ann", "tok", "select")), daemon=True)
    submitting.start()
    time.sleep(0.2)
    claims.expire_gate.set()
    cancelling.join(5)
    submitting.join(5)
    wedged.block.set()
    assert claims.expired == ["claim-ann"]
    assert connections["claim-ann"] is wedged  # no new connection was made on the expired claim
    assert len(s.page("ann", new[0], 10).rows) == 5
    assert "claim-ann-1" in connections


def test_two_submits_over_a_stale_fetch_do_not_interrupt_the_one_that_started() -> None:
    s, connections = sessions(delay=0.3)
    first = s.submit("ann", "tok", "select")
    conn = connections["claim-ann"]
    conn.pause_fetch = True
    paging = threading.Thread(target=lambda: s.page("ann", first, 1), daemon=True)
    paging.start()
    assert conn.fetched.wait(2)
    submits = [threading.Thread(target=lambda: s.submit("ann", "tok", "select"), daemon=True) for _ in range(2)]
    for thread in submits:
        thread.start()
    time.sleep(0.1)
    conn.proceed.set()  # the stale fetch ends: one submit takes the connection and starts
    for thread in [paging, *submits]:
        thread.join(10)
    assert conn.interrupted_while_active == 0
    assert conn.peak == 1


def test_a_statement_id_with_non_ascii_characters_is_simply_not_found() -> None:
    s, _ = sessions()
    s.submit("ann", "tok", "select")

    with pytest.raises(NotFoundError):
        s.page("ann", "caf\u00e9", 10)
