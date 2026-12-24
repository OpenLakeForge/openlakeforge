"""The run-usage route (ADR 0024, decision 4): peaks per part against requests and limits, never a zero for a gap."""

# ruff: noqa: F811 - the imported fixtures are used by name as test arguments
from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from _dagster_fakes import UNREACHABLE, FakeDagster, _as
from _metrics_fakes import FakePrometheus, _api, dagster, prometheus  # noqa: F401 - the fixtures
from conftest import Mint
from fastapi.testclient import TestClient
from openlakeforge_core.run_usage import DBT_OP_SUFFIX

from openlakeforge_platform_api import metrics_routes
from openlakeforge_platform_api.settings import Settings

RUN_ID = "6c1f3a5e-0000-4000-8000-000000000002"
PATH = f"/api/v1/stages/dev/runs/{RUN_ID}/usage"


def _run(started: float, ended: float | None) -> dict[str, Any]:
    return {
        "runId": RUN_ID,
        "jobName": "orders_job",
        "status": "SUCCESS",
        "creationTime": started - 5,
        "startTime": started,
        "endTime": ended,
        "tags": [],
    }


def _container(value: float, pod: str, container: str, op: str = "", **extra: str) -> dict[str, Any]:
    labels = {"pod": pod, "container": container, "label_dagster_op": op, **extra}
    return {"metric": labels, "value": [0, str(value)]}


GI = 1024**3
DBT_OP = f"orders{DBT_OP_SUFFIX}"


@pytest.fixture
def usage(prometheus: FakePrometheus) -> FakePrometheus:
    """Three parts: the run pod, two Floe pods (the second is larger) and the dbt step's pod."""
    prometheus.up = []  # a query this fake does not answer finds nothing
    prometheus.instant = {
        "container_memory_working_set_bytes": [
            _container(1.0 * GI, "dagster-run-1", "dagster"),
            _container(2.0 * GI, "floe-a", "floe-runner"),
            _container(3.5 * GI, "floe-b", "floe-runner"),
            _container(4.0 * GI, "dbt-pod", "dbt", DBT_OP),
        ],
        "container_cpu_usage_seconds_total": [
            _container(0.25, "dagster-run-1", "dagster"),
            _container(0.5, "floe-a", "floe-runner"),
            _container(0.0, "floe-b", "floe-runner"),
            _container(1.5, "dbt-pod", "dbt", DBT_OP),
        ],
        "kube_pod_container_resource_requests": [
            _container(0.5 * GI, "dagster-run-1", "dagster", resource="memory"),
            _container(1 * GI, "floe-b", "floe-runner", resource="memory"),
            _container(0.1, "floe-b", "floe-runner", resource="cpu"),
            _container(2 * GI, "dbt-pod", "dbt", DBT_OP, resource="memory"),
        ],
        "kube_pod_container_resource_limits": [
            _container(2 * GI, "dagster-run-1", "dagster", resource="memory"),
            _container(4 * GI, "floe-b", "floe-runner", resource="memory"),
            _container(2.0, "floe-b", "floe-runner", resource="cpu"),
            _container(4 * GI, "dbt-pod", "dbt", DBT_OP, resource="memory"),
        ],
    }
    return prometheus


@pytest.fixture
def api(settings: Settings, prometheus: FakePrometheus, dagster: FakeDagster) -> Iterator[TestClient]:
    prometheus.up = []
    now = time.time()
    dagster.runs = [_run(now - 600, now - 60)]
    yield _api(
        settings,
        metrics_enabled=True,
        metrics_url=prometheus.url,
        metrics_retention_days=7,
        dagster_graphql_urls={"dev": f"{dagster.url}/graphql"},
    )


def test_each_part_has_its_peaks_beside_its_request_and_limit(
    api: TestClient, mint: Mint, usage: FakePrometheus
) -> None:
    body = api.get(PATH, headers=_as(mint, "data-engineer")).json()

    assert (body["state"], body["stage"], body["run_id"], body["job"]) == ("available", "dev", RUN_ID, "orders_job")
    assert body["parts"] == {
        # No CPU request or limit is set on the run pod: null, not 0.
        "run": {
            "memory_peak_bytes": 1.0 * GI,
            "memory_request_bytes": 0.5 * GI,
            "memory_limit_bytes": 2 * GI,
            "cpu_peak_cores": 0.25,
            "cpu_request_cores": None,
            "cpu_limit_cores": None,
        },
        # Memory is floe-b's, the larger, with floe-b's sizes; CPU is floe-a's, which sets none.
        "floe": {
            "memory_peak_bytes": 3.5 * GI,
            "memory_request_bytes": 1 * GI,
            "memory_limit_bytes": 4 * GI,
            "cpu_peak_cores": 0.5,
            "cpu_request_cores": None,
            "cpu_limit_cores": None,
        },
        "dbt": {
            "memory_peak_bytes": 4.0 * GI,
            "memory_request_bytes": 2 * GI,
            "memory_limit_bytes": 4 * GI,
            "cpu_peak_cores": 1.5,
            "cpu_request_cores": None,
            "cpu_limit_cores": None,
        },
    }


def test_the_floe_size_comes_from_the_pod_with_the_largest_cpu_peak_too(
    api: TestClient, mint: Mint, usage: FakePrometheus
) -> None:
    body = api.get(PATH, headers=_as(mint, "data-engineer")).json()

    # floe-a's 0.5 cores beat floe-b's 0; floe-b's request and limit belong to floe-b, so they are not floe-a's.
    assert body["parts"]["floe"]["cpu_peak_cores"] == 0.5
    assert body["parts"]["floe"]["cpu_limit_cores"] is None


def test_the_queries_hold_only_the_stage_and_the_run_dagster_returned(
    api: TestClient, mint: Mint, usage: FakePrometheus
) -> None:
    api.get(PATH + "?query=up&start=0", headers=_as(mint, "data-engineer"))

    assert len(usage.queries) == 4
    for sent in usage.queries:
        assert sent["path"] == "/api/v1/query"
        assert f'label_dagster_run_id="{RUN_ID}"' in sent["query"]
        assert 'stage="dev"' in sent["query"]
        assert "start" not in sent and "step" not in sent
    # The run ended a minute ago, so the instant is its end plus the margin, over a window of its length plus two.
    ends = {float(sent["time"]) for sent in usage.queries}
    assert len(ends) == 1 and max(ends) <= time.time()


def test_a_run_of_another_stage_is_not_found_and_asks_prometheus_nothing(
    settings: Settings, mint: Mint, usage: FakePrometheus, dagster: FakeDagster
) -> None:
    now = time.time()
    dagster.runs = [_run(now - 600, now - 60)]
    other = FakeDagster()
    other.runs = []
    try:
        api = _api(
            settings,
            metrics_enabled=True,
            metrics_url=usage.url,
            dagster_graphql_urls={"dev": f"{dagster.url}/graphql", "prod": f"{other.url}/graphql"},
        )

        answer = api.get(f"/api/v1/stages/prod/runs/{RUN_ID}/usage", headers=_as(mint, "data-engineer"))
    finally:
        other.close()

    assert answer.status_code == 404
    assert usage.queries == []


@pytest.mark.parametrize(("metrics", "state"), [({}, "disabled"), ({"metrics_enabled": True}, "not_provided")])
def test_no_backend_answers_disabled_or_not_provided(
    settings: Settings, mint: Mint, dagster: FakeDagster, metrics: dict[str, Any], state: str
) -> None:
    now = time.time()
    dagster.runs = [_run(now - 600, now - 60)]
    api = _api(settings, dagster_graphql_urls={"dev": f"{dagster.url}/graphql"}, **metrics)

    body = api.get(PATH, headers=_as(mint, "data-engineer")).json()

    assert (body["state"], body["parts"]) == (state, {})


def test_prometheus_down_is_unavailable(api: TestClient, mint: Mint, usage: FakePrometheus) -> None:
    usage.fail_status = 503

    body = api.get(PATH, headers=_as(mint, "data-engineer")).json()

    assert (body["state"], body["reason"], body["parts"]) == (
        "unavailable",
        "the metrics backend did not answer",
        {},
    )


def test_no_query_starts_after_the_read_deadline(
    api: TestClient, mint: Mint, usage: FakePrometheus, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metrics_routes, "READ_DEADLINE_SECONDS", 0.3)
    usage.delay = 0.2

    body = api.get(PATH, headers=_as(mint, "data-engineer")).json()
    time.sleep(0.8)  # time for all four queries, had the abandoned read gone on

    assert (body["state"], body["reason"]) == ("unavailable", "the metrics backend did not answer within 0.3 s")
    assert len(usage.queries) < 4


def test_prometheus_unreachable_is_unavailable(settings: Settings, mint: Mint, dagster: FakeDagster) -> None:
    now = time.time()
    dagster.runs = [_run(now - 600, now - 60)]
    api = _api(
        settings, metrics_enabled=True, metrics_url=UNREACHABLE, dagster_graphql_urls={"dev": f"{dagster.url}/graphql"}
    )

    assert api.get(PATH, headers=_as(mint, "data-engineer")).json()["state"] == "unavailable"


def test_no_samples_is_unavailable_with_no_parts_never_zero(
    api: TestClient,
    mint: Mint,
    prometheus: FakePrometheus,
) -> None:
    body = api.get(PATH, headers=_as(mint, "data-engineer")).json()

    assert (body["state"], body["parts"]) == ("unavailable", {})
    assert "no samples" in body["reason"]


def test_a_part_with_no_request_or_limit_has_nulls_not_zeros(
    api: TestClient,
    mint: Mint,
    prometheus: FakePrometheus,
) -> None:
    # kube-state-metrics not yet exposing the sizes: the peaks stand alone.
    prometheus.instant = {"container_memory_working_set_bytes": [_container(GI, "dagster-run-1", "dagster")]}

    body = api.get(PATH, headers=_as(mint, "data-engineer")).json()

    assert body["parts"] == {
        "run": {
            "memory_peak_bytes": GI,
            "memory_request_bytes": None,
            "memory_limit_bytes": None,
            "cpu_peak_cores": None,
            "cpu_request_cores": None,
            "cpu_limit_cores": None,
        }
    }


def test_a_run_older_than_the_retention_is_unavailable_and_asks_prometheus_nothing(
    settings: Settings, mint: Mint, usage: FakePrometheus, dagster: FakeDagster
) -> None:
    old = time.time() - 8 * 86400
    dagster.runs = [_run(old, old + 60)]
    api = _api(
        settings,
        metrics_enabled=True,
        metrics_url=usage.url,
        metrics_retention_days=7,
        dagster_graphql_urls={"dev": f"{dagster.url}/graphql"},
    )

    body = api.get(PATH, headers=_as(mint, "data-engineer")).json()

    assert (body["state"], body["parts"]) == ("unavailable", {})
    assert "retention of 7 days" in body["reason"]
    assert usage.queries == []


def test_a_running_run_is_read_up_to_now(
    settings: Settings, mint: Mint, usage: FakePrometheus, dagster: FakeDagster
) -> None:
    dagster.runs = [_run(time.time() - 120, None)]
    api = _api(
        settings,
        metrics_enabled=True,
        metrics_url=usage.url,
        metrics_retention_days=7,
        dagster_graphql_urls={"dev": f"{dagster.url}/graphql"},
    )

    api.get(PATH, headers=_as(mint, "data-engineer"))

    assert abs(float(usage.queries[0]["time"]) - time.time()) < 5


def test_an_analyst_reads_no_run_usage(api: TestClient, mint: Mint, usage: FakePrometheus) -> None:
    assert api.get(PATH, headers=_as(mint, "analyst")).status_code == 403
    assert usage.queries == []


def test_a_step_pod_takes_the_run_size_and_only_the_dbt_gold_step_takes_the_dbt_size(
    api: TestClient,
    mint: Mint,
    prometheus: FakePrometheus,
) -> None:
    # Off Trino every step has its own pod labelled `dagster/op`: the Bronze step is not the dbt step.
    prometheus.up = []
    prometheus.instant = {
        "container_memory_working_set_bytes": [
            _container(1.0 * GI, "dagster-run-1", "dagster"),
            _container(6.0 * GI, "bronze-pod", "dagster", "orders_dlt_bronze"),
            _container(4.0 * GI, "dbt-pod", "dbt", DBT_OP),
        ]
    }

    parts = api.get(PATH, headers=_as(mint, "data-engineer")).json()["parts"]

    assert parts["run"]["memory_peak_bytes"] == 6.0 * GI
    assert parts["dbt"]["memory_peak_bytes"] == 4.0 * GI


def test_a_part_with_no_cpu_peak_still_reports_its_cpu_request_and_limit(
    api: TestClient, mint: Mint, prometheus: FakePrometheus
) -> None:
    # A pod sampled once has a memory peak but no CPU rate.
    prometheus.up = []
    prometheus.instant = {
        "container_memory_working_set_bytes": [_container(GI, "dagster-run-1", "dagster")],
        "kube_pod_container_resource_requests": [_container(0.25, "dagster-run-1", "dagster", resource="cpu")],
        "kube_pod_container_resource_limits": [_container(1.0, "dagster-run-1", "dagster", resource="cpu")],
    }

    run = api.get(PATH, headers=_as(mint, "data-engineer")).json()["parts"]["run"]

    assert (run["cpu_peak_cores"], run["cpu_request_cores"], run["cpu_limit_cores"]) == (None, 0.25, 1.0)
