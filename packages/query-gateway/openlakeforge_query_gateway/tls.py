"""TLS to the pod: a local forwarder that checks the pod's certificate in Python, and the connector that uses it."""

from __future__ import annotations

import select
import socket
import ssl
import threading

import duckdb

from .claims import Pod
from .execution import Connection, PodConnection, QueryError, iceberg_identity

QUACK_TLS_PORT = 9495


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
        self.thread = threading.Thread(target=self._accept, name=f"tls-forwarder-{self.port}", daemon=True)
        self.thread.start()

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
        try:
            self._listener.shutdown(socket.SHUT_RDWR)  # on Linux close() alone leaves accept() blocked
        except OSError:
            pass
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

