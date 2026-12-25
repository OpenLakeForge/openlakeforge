"""TLS to the pod: a local forwarder that checks the pod's certificate in Python, and the connector that uses it."""

from __future__ import annotations

import selectors
import socket
import ssl
import threading

import duckdb

from .claims import Pod
from .execution import Connection, PodConnection, QueryError, iceberg_identity

QUACK_TLS_PORT = 9495
_BUFFER = 1 << 20  # bytes held for a slow peer before its sender is no longer read


def _flush(sock: socket.socket, buffer: bytearray) -> None:
    try:
        sent = sock.send(buffer)
    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
        return
    del buffer[:sent]


def _fill(sock: socket.socket, buffer: bytearray) -> bool:
    """Read what `sock` has into `buffer`; False once it has ended. Drains data an SSL socket already holds."""
    while True:
        try:
            data = sock.recv(65536)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
            return True
        if not data:
            return False
        buffer += data
        if not (isinstance(sock, ssl.SSLSocket) and sock.pending()):
            return True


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
        self._generation = 0  # bumped by reset(): a connection that began earlier must not start relaying
        self.thread = threading.Thread(target=self._accept, name=f"tls-forwarder-{self.port}", daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            # Registered here, not in the thread: a reset between accept and the thread's start must cut it too.
            with self._guard:
                generation = self._generation
                self._sockets.add(client)
            threading.Thread(
                target=self._serve, args=(client, generation), name="tls-forwarder-conn", daemon=True
            ).start()

    def _track(self, generation: int, *sockets: socket.socket) -> bool:
        with self._guard:
            if generation != self._generation:
                return False
            self._sockets.update(sockets)
            return True

    def _serve(self, client: socket.socket, generation: int) -> None:
        upstream: ssl.SSLSocket | None = None
        try:
            raw = socket.create_connection((self._host, self._port), timeout=10)
            # Registered before the handshake, so a reset or close during it cuts it.
            upstream = self._context.wrap_socket(raw, server_hostname=self._host, do_handshake_on_connect=False)
            if not self._track(generation, upstream):
                raise OSError("the forwarder was reset")
            upstream.do_handshake()  # includes the certificate check; an unverified pod gets no bytes at all
            if not self._track(generation):
                raise OSError("the forwarder was reset")
        except OSError:  # includes ssl.SSLError
            self._release(client, upstream)
            return
        self._relay(client, upstream, generation)

    def _release(self, *sockets: socket.socket | None) -> None:
        for sock in sockets:
            if sock is not None:
                sock.close()
                with self._guard:
                    self._sockets.discard(sock)

    def _relay(self, client: socket.socket, upstream: ssl.SSLSocket, generation: int) -> None:
        """Both directions on one thread (an SSL object is not safe to read and write from two threads), both
        sockets nonblocking: a readable SSL socket may hold only session tickets, so recv must never wait."""
        client.setblocking(False)
        upstream.setblocking(False)
        waiting = {client: bytearray(), upstream: bytearray()}  # bytes to write to that socket
        peer: dict[socket.socket, socket.socket] = {client: upstream, upstream: client}
        ended: set[socket.socket] = set()  # sides that reached EOF: no longer read, their buffered bytes still flushed
        half_closed = False
        selector = selectors.DefaultSelector()  # not select(): that fails for descriptors above FD_SETSIZE
        registered: dict[socket.socket, int] = {}
        try:
            while True:
                for sock in peer:
                    mask = 0
                    if sock not in ended and len(waiting[peer[sock]]) < _BUFFER:
                        mask |= selectors.EVENT_READ
                    if waiting[sock]:
                        mask |= selectors.EVENT_WRITE
                    current = registered.get(sock, 0)
                    if mask != current:
                        if not mask:
                            selector.unregister(sock)
                        elif current:
                            selector.modify(sock, mask, sock)
                        else:
                            selector.register(sock, mask, sock)
                        registered[sock] = mask
                if not any(registered.values()):
                    return
                events = selector.select(timeout=0.5)  # bounded: a reset that closed the sockets cannot wake us
                with self._guard:
                    if generation != self._generation:
                        return
                for key, mask in events:
                    sock = key.data
                    if mask & selectors.EVENT_WRITE:
                        _flush(sock, waiting[sock])
                    if mask & selectors.EVENT_READ and not _fill(sock, waiting[peer[sock]]):
                        ended.add(sock)
                if client in ended and not waiting[upstream]:
                    return  # an SSL socket cannot be half-closed: the request is out, end the relay
                if upstream in ended and not waiting[client]:
                    if client in ended:
                        return
                    if not half_closed:
                        client.shutdown(socket.SHUT_WR)  # the reply is complete; the client sees EOF
                        half_closed = True
        except (OSError, ValueError, KeyError):  # a socket closed by reset() under the selector
            pass
        finally:
            selector.close()
            self._release(client, upstream)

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
            self._generation += 1
            sockets, self._sockets = self._sockets, set()
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)  # wakes a pump blocked in recv
            except OSError:
                pass
            sock.close()


def open_client() -> duckdb.DuckDBPyConnection:
    """A DuckDB that can call `quack_query`. The gateway image ships both extensions (`quack` sends its requests with
    `httpfs`): nothing is installed at run time."""
    db = duckdb.connect(config={"autoinstall_known_extensions": False, "autoload_known_extensions": False})
    try:
        db.execute("LOAD httpfs")
        db.execute("LOAD quack")
    except BaseException:
        db.close()
        raise
    return db


class TlsConnector:
    """Opens a `PodConnection` through a certificate-checking forwarder to the pod's Quack TLS port."""

    def __init__(self, ca_file: str, warehouse: str, rest_uri: str) -> None:
        self._ca_file = ca_file
        self._identity = iceberg_identity(warehouse, rest_uri)

    def __call__(self, pod: Pod) -> Connection:
        if not pod.fqdn:
            raise QueryError("the query pod is not ready")
        forwarder = TlsForwarder(pod.fqdn, QUACK_TLS_PORT, self._ca_file)
        try:
            db = open_client()
        except BaseException:
            forwarder.close()
            raise
        address = f"quack:127.0.0.1:{forwarder.port}"
        return PodConnection(db, address, pod.token, self._identity, forwarder.reset, forwarder.close)
