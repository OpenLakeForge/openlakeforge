from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from openlakeforge_platform_api.deadline import _Deadline, within


class _WorkerFirst(ThreadPoolExecutor):
    """Its worker is done with a read before the caller starts to wait for it."""

    def submit(self, fn, /, *args, **kwargs) -> Future:
        answer = super().submit(fn, *args, **kwargs)
        answer.exception()
        return answer


def test_a_read_answers_fails_or_runs_late() -> None:
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert within(pool, time.monotonic() + 5, lambda: "answer") == "answer"
        with pytest.raises(ValueError):
            within(pool, time.monotonic() + 5, lambda: int("x"))
        with pytest.raises(_Deadline) as late:
            within(pool, time.monotonic() + 0.1, release.wait)
        release.set()
    assert not late.value.dropped


def test_a_read_past_its_deadline_is_dropped_unrun() -> None:
    ran: list[str] = []
    with _WorkerFirst(max_workers=1) as pool, pytest.raises(_Deadline) as dropped:
        within(pool, time.monotonic(), lambda: ran.append("ran"))
    assert dropped.value.dropped
    assert ran == []
