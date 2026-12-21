"""The TLS forwarder against a local TLS server."""

from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import threading
from pathlib import Path

import pytest

from openlakeforge_query_gateway.tls import TlsForwarder

pytestmark = pytest.mark.skipif(
    shutil.which("openssl") is None, reason="the openssl command is needed to make certificates"
)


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
