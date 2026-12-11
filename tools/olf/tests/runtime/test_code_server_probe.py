"""The code server's readiness probe (#1778) against a gRPC health service like the one `dagster api grpc` serves."""

from __future__ import annotations

import subprocess
import sys
from concurrent import futures

import pytest

from olf.infra.deployment.activation import _CODE_SERVER_PORT, CODE_SERVER_HEALTH_CHECK

pytest.importorskip("dagster")  # grpcio and grpcio-health-checking come with it, as in the project-code image

import grpc  # noqa: E402
from grpc_health.v1 import health, health_pb2, health_pb2_grpc  # noqa: E402


def _probe(port: int) -> int:
    script = CODE_SERVER_HEALTH_CHECK.replace(f"localhost:{_CODE_SERVER_PORT}", f"localhost:{port}")
    return subprocess.run([sys.executable, "-c", script], capture_output=True, check=False).returncode


def test_the_probe_passes_only_while_dagster_api_is_serving() -> None:
    servicer = health.HealthServicer()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    health_pb2_grpc.add_HealthServicer_to_server(servicer, server)
    port = server.add_insecure_port("localhost:0")
    server.start()
    try:
        assert _probe(port) != 0
        servicer.set("DagsterApi", health_pb2.HealthCheckResponse.SERVING)
        assert _probe(port) == 0
        servicer.set("DagsterApi", health_pb2.HealthCheckResponse.NOT_SERVING)
        assert _probe(port) != 0
    finally:
        server.stop(None)


def test_the_probe_imports_no_dagster() -> None:
    assert "import dagster" not in CODE_SERVER_HEALTH_CHECK
    assert "from dagster" not in CODE_SERVER_HEALTH_CHECK
