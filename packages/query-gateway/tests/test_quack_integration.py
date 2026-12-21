"""Sessions against a real local Quack server (DuckDB 2.0.1); `quack` is installed here, so this needs network."""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
from collections.abc import Iterator

import duckdb
import pytest

from openlakeforge_query_gateway.claims import Pod
from openlakeforge_query_gateway.execution import BusyError, PodConnection, QueryError, Sessions

TOKEN = "integration-quack-token"
SERVER = """
import sys, time, duckdb
db = duckdb.connect()
db.execute("INSTALL quack"); db.execute("LOAD quack")
db.execute("CALL quack_serve('quack:127.0.0.1:' || ?, token => ?)", [sys.argv[1], sys.argv[2]])
print("ready", flush=True)
time.sleep(600)
"""


def _client() -> duckdb.DuckDBPyConnection:
    db = duckdb.connect()
    try:
        db.execute("INSTALL quack")
    except duckdb.Error as exc:
        pytest.skip(f"the quack extension cannot be fetched here: {str(exc)[:80]}")
    db.execute("LOAD quack")
    return db


@pytest.fixture
def port() -> Iterator[int]:
    _client().close()  # skips the test, before any server starts, when quack cannot be installed
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free: int = probe.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-c", SERVER, str(free), TOKEN], stdout=subprocess.PIPE, text=True)
    assert server.stdout is not None
    assert server.stdout.readline().strip() == "ready"
    yield free
    server.kill()
    server.wait()


class Proxy:
    """A plain TCP hop to the server, so a statement stuck on the pod can be cut as the TLS forwarder cuts it."""

    def __init__(self, target: int) -> None:
        self.target = target
        self.sockets: list[socket.socket] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(("127.0.0.1", self.target))
            except OSError:
                return
            self.sockets += [client, upstream]
            for source, sink in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass

    def close(self) -> None:
        self.listener.close()
        self.reset()

    def reset(self) -> None:
        for sock in self.sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.sockets = []


class OnePod:
    def ensure(self, subject: str) -> Pod:
        return Pod("local", TOKEN, "127.0.0.1")

    def wait_ready(self, pod: Pod, timeout: float) -> Pod:
        return pod

    def expire(self, pod: Pod) -> None:
        pass

    def extend(self, pod: Pod) -> None:
        pass


def test_submit_page_cancel_and_busy_on_a_real_quack_server(port: int) -> None:
    identified: list[str] = []

    def identity(token: str) -> list[str]:
        identified.append(token)
        return ["SELECT 1"]

    def connect(pod: Pod) -> PodConnection:
        proxy = Proxy(port)
        return PodConnection(_client(), f"quack:127.0.0.1:{proxy.port}", pod.token, identity, proxy.reset, proxy.close)

    sessions = Sessions(OnePod(), connect, busy_wait=0.5, cancel_wait=1.0)
    try:
        statement = sessions.submit("ann", "person-token", "SELECT i AS n, i::DECIMAL(9,2) AS d FROM range(5) t(i)")
        page = sessions.page("ann", statement, 3)
        assert page.columns == [("n", "BIGINT"), ("d", "DECIMAL(9,2)")]
        assert page.rows[:2] == [[0, "0.00"], [1, "1.00"]] and page.more
        assert (len(sessions.page("ann", statement, 3).rows), identified) == (2, ["person-token"])

        streaming = sessions.submit("ann", "person-token", "SELECT * FROM range(50000000)")
        page = sessions.page("ann", streaming, 10)
        for _ in range(20):  # the first rows of a huge result may take a few seconds
            if not page.pending:
                break
            page = sessions.page("ann", streaming, 10)
        assert len(page.rows) == 10
        sessions.cancel("ann", streaming)

        # No row until the pod finishes: Quack ignores interrupt(), so cancel must cut the link.
        started = sessions.submit("ann", "person-token", "SELECT count(*) FROM range(1000000000000)")
        assert sessions.page("ann", started, 10).pending
        with pytest.raises(BusyError):
            sessions.submit("ann", "person-token", "SELECT 1")
        sessions.cancel("ann", started)
        assert sessions.page("ann", sessions.submit("ann", "person-token", "SELECT 42"), 10).rows == [[42]]

        with pytest.raises(QueryError, match="does_not_exist"):
            sessions.submit("ann", "person-token", "SELECT * FROM does_not_exist")
    finally:
        sessions.close()
