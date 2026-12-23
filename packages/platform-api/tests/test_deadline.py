from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from openlakeforge_platform_api.deadline import _Deadline, within


def test_a_read_answers_fails_runs_late_or_is_dropped() -> None:
    release = threading.Event()
    ran: list[str] = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert within(pool, time.monotonic() + 5, lambda: "answer") == "answer"
        with pytest.raises(KeyError):
            within(pool, time.monotonic() + 5, lambda: {}["absent"])
        with pytest.raises(_Deadline) as late:
            within(pool, time.monotonic() + 0.1, release.wait)
        assert not late.value.dropped
        release.set()
        with pytest.raises(_Deadline) as dropped:
            within(pool, time.monotonic(), lambda: ran.append("ran"))
        assert dropped.value.dropped
    assert ran == []
