"""TLS in front of Quack: 0.0.0.0:9495 with TLS to 127.0.0.1:9494 (#888).

Quack bound to anything but loopback switches to HTTPS on its own, so it stays
on 127.0.0.1 and this sidecar serves the pod port. It waits for Quack only at
start: 9495 stays open if the server container restarts later, so readiness is an
exec probe on the server container (see README.md), not a probe on 9495.
"""

from __future__ import annotations

import asyncio
import os
import signal
import ssl

BACKEND = ("127.0.0.1", 9494)
LISTEN_PORT = 9495


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, ssl.SSLError):
        pass
    finally:
        writer.close()


async def handle(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    try:
        backend_reader, backend_writer = await asyncio.open_connection(*BACKEND)
    except OSError:
        client_writer.close()
        return
    await asyncio.gather(
        pipe(client_reader, backend_writer),
        pipe(backend_reader, client_writer),
    )


async def wait_for_backend() -> None:
    while True:
        try:
            _, writer = await asyncio.open_connection(*BACKEND)
        except OSError:
            await asyncio.sleep(0.5)
            continue
        writer.close()
        return


async def main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(os.environ["TLS_CERT_FILE"], os.environ["TLS_KEY_FILE"])
    waiter = asyncio.ensure_future(wait_for_backend())
    stopper = asyncio.ensure_future(stop.wait())
    await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
    if stop.is_set():
        return
    server = await asyncio.start_server(handle, "0.0.0.0", LISTEN_PORT, ssl=context)
    print("listening", flush=True)
    await stop.wait()
    server.close()


if __name__ == "__main__":
    asyncio.run(main())
