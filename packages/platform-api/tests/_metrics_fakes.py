"""A loopback Prometheus, the fixtures that serve it and Dagster, and an API with metrics settings."""

from __future__ import annotations

import re
import time
import urllib.parse
from collections.abc import Iterator
from typing import Any

import pytest
from _dagster_fakes import FakeDagster, _Handler, _Server, _settings
from fastapi.testclient import TestClient

from openlakeforge_platform_api.app import create_app
from openlakeforge_platform_api.settings import Settings


class FakePrometheus(_Server):
    """Answers instant and range queries as Prometheus 3 shapes them, recording every query it was sent."""

    def __init__(self) -> None:
        self.up: list[dict[str, Any]] = [{"metric": {"job": "kubelet-resource"}, "value": [0, "1"]}]
        self.matrix: list[dict[str, Any]] = []
        self.fail_status: int | None = None
        self.retry_after: str | None = None
        self.delay = 0.0
        self.truncate = False
        # Instant results by a metric name the query holds, ahead of the `up` answer (the run-usage reads).
        self.instant: dict[str, list[dict[str, Any]]] = {}
        self.queries: list[dict[str, str]] = []
        server = self

        class Handler(_Handler):
            def do_GET(self) -> None:
                parts = urllib.parse.urlsplit(self.path)
                params = dict(urllib.parse.parse_qsl(parts.query))
                server.queries.append({"path": parts.path, **params})
                time.sleep(server.delay)
                if server.truncate:
                    # Declares more than it sends and closes: requests raises ChunkedEncodingError.
                    self.send_response(200)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b'{"status": "succ')
                    return
                if server.retry_after is not None:
                    payload = b'{"status": "error", "error": "too many requests"}'
                    self.send_response(429)
                    self.send_header("Retry-After", server.retry_after)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if server.fail_status:
                    return self.reply(server.fail_status, {"status": "error", "error": "down"})
                if parts.path == "/api/v1/query_range":
                    return self.reply(
                        200, {"status": "success", "data": {"resultType": "matrix", "result": server.matrix}}
                    )
                for needle, items in server.instant.items():
                    if needle in params["query"]:
                        return self.reply(200, {"status": "success", "data": {"resultType": "vector", "result": items}})
                result = [] if params["query"] == "vector(1)" else server.up
                # A target query names the stage it asks about, as Prometheus's label matcher does.
                asked = re.search(r'stage="([^"]*)"', params["query"])
                if asked and params["query"].startswith("max_over_time(up{"):
                    result = [item for item in result if item["metric"].get("stage") == asked.group(1)]
                self.reply(200, {"status": "success", "data": {"resultType": "vector", "result": result}})

        super().__init__(Handler)


@pytest.fixture
def prometheus() -> Iterator[FakePrometheus]:
    fake = FakePrometheus()
    yield fake
    fake.close()


@pytest.fixture
def dagster() -> Iterator[FakeDagster]:
    fake = FakeDagster()
    yield fake
    fake.close()


def _api(settings: Settings, **metrics: Any) -> TestClient:
    return TestClient(create_app(_settings(settings, **metrics)))
