"""The TLS forwarder against a local TLS server."""

from __future__ import annotations

import os
import resource
import selectors
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import duckdb
import pytest

from openlakeforge_query_gateway import tls
from openlakeforge_query_gateway.claims import Pod
from openlakeforge_query_gateway.tls import TlsConnector, TlsForwarder

pytestmark = pytest.mark.skipif(
    shutil.which("openssl") is None, reason="the openssl command is needed to make certificates"
)


def _connection_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "tls-forwarder-conn"]


@pytest.fixture(autouse=True)
def _no_relay_outlives_its_test() -> Iterator[None]:
    """A relay ends up to 0.5 s after its forwarder closes. The next test would count it as its own."""
    yield
    deadline = time.monotonic() + 5
    while _connection_threads() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _connection_threads() == []


def _certificate(directory: Path, name: str) -> tuple[Path, Path]:
    cert, key = directory / f"{name}.pem", directory / f"{name}.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=pod.test",
         "-addext", "subjectAltName=DNS:localhost", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )  # fmt: skip
    return cert, key


def test_the_forwarder_trusts_only_the_stage_ca(tmp_path: Path) -> None:
    cert, key = _certificate(tmp_path, "pod")
    other, _ = _certificate(tmp_path, "other")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = socket.create_server(("127.0.0.1", 0))

    def echo() -> None:
        while True:
            try:
                raw, _ = server.accept()
                with context.wrap_socket(raw, server_side=True) as tls:
                    tls.sendall(tls.recv(100))
            except OSError:
                if server.fileno() == -1:
                    return

    threading.Thread(target=echo, daemon=True).start()
    port = server.getsockname()[1]

    def roundtrip(ca: Path) -> bytes:
        forwarder = TlsForwarder("localhost", port, str(ca))
        try:
            with socket.create_connection(("127.0.0.1", forwarder.port), timeout=5) as client:
                client.sendall(b"ping")
                try:
                    return client.recv(100)
                except ConnectionResetError:
                    return b""
        finally:
            forwarder.close()

    assert roundtrip(cert) == b"ping"
    assert roundtrip(other) == b""
    server.close()


def test_closing_the_forwarder_ends_its_accept_thread(tmp_path: Path) -> None:
    cert, _ = _certificate(tmp_path, "pod")
    forwarder = TlsForwarder("localhost", 9, str(cert))
    forwarder.close()
    forwarder.thread.join(1.0)
    assert not forwarder.thread.is_alive()


def test_a_request_sent_after_the_pod_sent_session_tickets_is_still_forwarded(tmp_path: Path) -> None:
    cert, key = _certificate(tmp_path, "pod")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3  # sends session tickets right after the handshake
    context.load_cert_chain(cert, key)
    server = socket.create_server(("127.0.0.1", 0))

    def echo() -> None:
        raw, _ = server.accept()
        with context.wrap_socket(raw, server_side=True) as tls_socket:
            tls_socket.sendall(tls_socket.recv(100))

    threading.Thread(target=echo, daemon=True).start()
    forwarder = TlsForwarder("localhost", server.getsockname()[1], str(cert))
    try:
        with socket.create_connection(("127.0.0.1", forwarder.port), timeout=5) as client:
            time.sleep(0.5)  # the tickets reach the forwarder while the client says nothing
            client.sendall(b"ping")
            assert client.recv(100) == b"ping"
    finally:
        forwarder.close()
        server.close()


def test_a_reset_during_a_slow_handshake_leaves_no_relay_running(tmp_path: Path) -> None:
    cert, _ = _certificate(tmp_path, "pod")
    silent = socket.create_server(("127.0.0.1", 0))  # accepts the TCP connection, never answers the handshake
    forwarder = TlsForwarder("localhost", silent.getsockname()[1], str(cert))
    try:
        client = socket.create_connection(("127.0.0.1", forwarder.port), timeout=5)
        deadline = time.monotonic() + 2
        while not _connection_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        forwarder.reset()
        deadline = time.monotonic() + 1
        while _connection_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert _connection_threads() == []
        client.close()
    finally:
        forwarder.close()
        silent.close()


def test_a_connection_accepted_before_a_reset_is_cut_even_if_its_thread_starts_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cert, _ = _certificate(tmp_path, "pod")
    silent = socket.create_server(("127.0.0.1", 0))  # never answers the handshake
    forwarder = TlsForwarder("localhost", silent.getsockname()[1], str(cert))

    started = threading.Event()

    class ResetBeforeStarting(threading.Thread):
        def start(self) -> None:
            forwarder.reset()  # the connection was accepted; its relay thread has not started yet
            super().start()
            started.set()

    monkeypatch.setattr(tls.threading, "Thread", ResetBeforeStarting)
    client = None
    try:
        client = socket.create_connection(("127.0.0.1", forwarder.port), timeout=5)
        assert started.wait(5), "the forwarder never started a relay"
        deadline = time.monotonic() + 1
        while _connection_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _connection_threads(), "a relay outlived the reset"
    finally:
        if client is not None:
            client.close()
        forwarder.close()
        silent.close()


def test_a_connector_that_cannot_load_quack_closes_its_forwarder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cert, _ = _certificate(tmp_path, "pod")
    made: list[TlsForwarder] = []
    closed: list[bool] = []

    class Recorded(TlsForwarder):
        def __init__(self, host: str, port: int, ca_file: str) -> None:
            super().__init__(host, port, ca_file)
            made.append(self)

    class Broken:
        def execute(self, sql: str) -> None:
            raise duckdb.IOException("no quack")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(tls, "TlsForwarder", Recorded)
    monkeypatch.setattr(tls.duckdb, "connect", lambda **kwargs: Broken())
    with pytest.raises(duckdb.Error):
        TlsConnector(str(cert), "warehouse", "http://polaris/api/catalog")(Pod("claim", "token", "localhost"))
    made[0].thread.join(1.0)
    assert not made[0].thread.is_alive()
    assert closed == [True]


def test_every_byte_the_pod_sent_before_closing_reaches_a_slow_client(tmp_path: Path) -> None:
    cert, key = _certificate(tmp_path, "pod")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = socket.create_server(("127.0.0.1", 0))
    size = 4 * 1024 * 1024

    def send_and_close() -> None:
        raw, _ = server.accept()
        with context.wrap_socket(raw, server_side=True) as tls_socket:
            tls_socket.recv(100)
            tls_socket.sendall(b"x" * size)

    threading.Thread(target=send_and_close, daemon=True).start()
    forwarder = TlsForwarder("localhost", server.getsockname()[1], str(cert))
    try:
        with socket.create_connection(("127.0.0.1", forwarder.port), timeout=10) as client:
            client.sendall(b"go")
            received = 0
            while chunk := client.recv(256 * 1024):
                received += len(chunk)
                time.sleep(0.01)  # a reader slower than the sender, so the forwarder must buffer
            assert received == size
    finally:
        forwarder.close()
        server.close()


def test_the_relay_works_with_descriptors_beyond_the_select_limit(tmp_path: Path) -> None:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1300:
        pytest.skip("the descriptor limit cannot be raised past 1024")
    cert, key = _certificate(tmp_path, "pod")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = socket.create_server(("127.0.0.1", 0))

    def echo() -> None:
        raw, _ = server.accept()
        with context.wrap_socket(raw, server_side=True) as tls_socket:
            tls_socket.sendall(tls_socket.recv(100))

    threading.Thread(target=echo, daemon=True).start()
    held: list[int] = []
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1300), hard))
    try:
        while (fd := os.dup(0)) <= 1030:
            held.append(fd)
        held.append(fd)
        forwarder = TlsForwarder("localhost", server.getsockname()[1], str(cert))
        try:
            with socket.create_connection(("127.0.0.1", forwarder.port), timeout=5) as client:
                client.sendall(b"ping")
                assert client.recv(100) == b"ping"
        finally:
            forwarder.close()
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        server.close()


def test_a_reset_just_before_the_relay_waits_still_ends_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cert, key = _certificate(tmp_path, "pod")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = socket.create_server(("127.0.0.1", 0))
    entered, resume = threading.Event(), threading.Event()

    class PausedBeforeWaiting(selectors.DefaultSelector):
        def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
            if not entered.is_set():
                entered.set()
                resume.wait(5)
            return super().select(timeout)

    def accept() -> None:
        raw, _ = server.accept()
        with context.wrap_socket(raw, server_side=True) as tls_socket:
            tls_socket.recv(100)

    threading.Thread(target=accept, daemon=True).start()
    monkeypatch.setattr(tls.selectors, "DefaultSelector", PausedBeforeWaiting)
    forwarder = TlsForwarder("localhost", server.getsockname()[1], str(cert))
    try:
        client = socket.create_connection(("127.0.0.1", forwarder.port), timeout=5)
        assert entered.wait(3)  # the relay has registered its sockets and is about to wait
        forwarder.reset()  # closes them now, so nothing will ever wake the wait
        resume.set()
        deadline = time.monotonic() + 2
        while _connection_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert _connection_threads() == []
        client.close()
    finally:
        forwarder.close()
        server.close()
