"""A read on a caller's own thread pool, held to that caller's deadline."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

DROPPED = "the read was dropped: its caller had stopped waiting"


# The name is in run_failure's log lines, which print the exception with %r.
class _Deadline(Exception):
    def __init__(self, *, dropped: bool = False) -> None:
        super().__init__()
        self.dropped = dropped


def within[T](pool: ThreadPoolExecutor, expires: float, read: Callable[[], T]) -> T:
    """`read()`'s answer from `pool` before `expires`, a monotonic time; `_Deadline` past it."""

    def run() -> T:
        # cancel() below cannot stop a read a worker picked up in the same instant; this check can.
        if time.monotonic() >= expires:
            raise _Deadline(dropped=True)
        return read()

    answer = pool.submit(run)
    try:
        return answer.result(timeout=max(expires - time.monotonic(), 0))
    except FutureTimeout as exc:
        # A read still queued behind stalled ones is dropped, not run after its caller has given up on it.
        answer.cancel()
        raise _Deadline from exc
