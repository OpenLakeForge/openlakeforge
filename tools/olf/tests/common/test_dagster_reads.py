from collections.abc import Mapping
from typing import Any

import pytest
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.dagster import (
    DagsterClient,
    DagsterError,
    DagsterFailure,
    DagsterJob,
    DagsterRun,
    DagsterSchedule,
    DagsterTransientError,
)


def _client(response: Mapping[str, Any], sent: list[Mapping[str, Any] | None] | None = None) -> DagsterClient:
    def request_json(_query: str, variables: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        if sent is not None:
            sent.append(variables)
        return {"data": response}

    return DagsterClient("http://dagster/graphql", request_json=request_json)


_RUN = {
    "runId": "run-1",
    "jobName": "sales_order_revenue_pipeline",
    "status": "STARTED",
    "creationTime": 1700000000.5,
    "startTime": 1700000001.0,
    "endTime": None,
    "tags": [{"key": "dagster/schedule_name", "value": "daily"}],
}


def test_list_jobs_names_each_jobs_location_and_leaves_out_dagsters_own() -> None:
    client = _client(
        {
            "repositoriesOrError": {
                "__typename": "RepositoryConnection",
                "nodes": [
                    {
                        "name": "__repository__",
                        "location": {"name": "sales-dagster"},
                        "jobs": [
                            {"name": "__ASSET_JOB", "description": None},
                            {"name": "sales_order_revenue_pipeline", "description": "Order revenue."},
                        ],
                    }
                ],
            }
        }
    )

    assert client.list_jobs() == [
        DagsterJob("sales-dagster", "__repository__", "sales_order_revenue_pipeline", "Order revenue.")
    ]


def test_list_jobs_reads_each_jobs_definition_tags() -> None:
    tags = [{"key": "openlakeforge/silver-domain", "value": "sales"}, {"key": "openlakeforge/product", "value": "x"}]
    client = _client(
        {
            "repositoriesOrError": {
                "__typename": "RepositoryConnection",
                "nodes": [
                    {
                        "name": "__repository__",
                        "location": {"name": "sales-dagster"},
                        "jobs": [
                            {"name": "x_pipeline", "description": None, "tags": tags},
                            {"name": "iceberg_maintenance", "description": None, "tags": []},
                        ],
                    }
                ],
            }
        }
    )

    assert [job.tags for job in client.list_jobs()] == [
        {"openlakeforge/silver-domain": "sales", "openlakeforge/product": "x"},
        {},
    ]


def test_list_schedules_reads_state_cron_timezone_start_and_the_latest_run_requesting_tick() -> None:
    schedule = {
        "name": "sales_daily",
        "pipelineName": "sales_pipeline",
        "cronSchedule": "0 6 * * *",
        "executionTimezone": "Europe/Berlin",
        "defaultStatus": "RUNNING",
    }
    running = {
        "status": "RUNNING",
        "typeSpecificData": {"__typename": "ScheduleData", "startTimestamp": 1699000000.0},
        "ticks": [{"timestamp": 1700000000.0}],
    }
    # A schedule that is on by default in code carries no start time.
    stopped = {
        "status": "STOPPED",
        "typeSpecificData": {"__typename": "ScheduleData", "startTimestamp": None},
        "ticks": [],
    }
    client = _client(
        {
            "repositoriesOrError": {
                "__typename": "RepositoryConnection",
                "nodes": [
                    {
                        "schedules": [
                            {**schedule, "scheduleState": running},
                            {
                                **schedule,
                                "name": "new",
                                "executionTimezone": None,
                                "defaultStatus": "STOPPED",
                                "scheduleState": stopped,
                            },
                        ]
                    }
                ],
            }
        }
    )

    assert client.list_schedules() == [
        DagsterSchedule(
            "sales_daily",
            "sales_pipeline",
            "RUNNING",
            "0 6 * * *",
            "Europe/Berlin",
            1699000000.0,
            1700000000.0,
            "RUNNING",
        ),
        DagsterSchedule("new", "sales_pipeline", "STOPPED", "0 6 * * *", "UTC", None, None, "STOPPED"),
    ]


def test_list_schedules_reports_dagsters_own_error() -> None:
    client = _client({"repositoriesOrError": {"__typename": "PythonError", "message": "boom"}})

    with pytest.raises(ServiceClientError, match="boom"):
        client.list_schedules()


def test_list_runs_filters_by_job_and_reads_each_run() -> None:
    sent: list[Mapping[str, Any] | None] = []
    client = _client({"runsOrError": {"__typename": "Runs", "results": [_RUN]}}, sent)

    runs = client.list_runs(job_name="sales_order_revenue_pipeline", limit=5)

    assert sent == [{"filter": {"pipelineName": "sales_order_revenue_pipeline"}, "limit": 5}]
    assert runs == [
        DagsterRun(
            run_id="run-1",
            job_name="sales_order_revenue_pipeline",
            status="STARTED",
            created_at=1700000000.5,
            started_at=1700000001.0,
            ended_at=None,
            tags={"dagster/schedule_name": "daily"},
        )
    ]


def test_list_runs_without_a_job_sends_no_filter() -> None:
    sent: list[Mapping[str, Any] | None] = []
    _client({"runsOrError": {"__typename": "Runs", "results": []}}, sent).list_runs()

    assert sent == [{"filter": {}, "limit": 20}]


def test_list_runs_created_after_filters_every_job_by_creation_time() -> None:
    sent: list[Mapping[str, Any] | None] = []
    client = _client({"runsOrError": {"__typename": "Runs", "results": [_RUN]}}, sent)

    runs = client.list_runs_created_after(1699990000.0, limit=500)

    assert sent == [{"filter": {"createdAfter": 1699990000.0}, "limit": 500}]
    assert [run.run_id for run in runs] == ["run-1"]


def test_list_runs_reports_dagsters_own_error() -> None:
    client = _client({"runsOrError": {"__typename": "PythonError", "message": "storage unavailable"}})

    with pytest.raises(ServiceClientError, match="storage unavailable"):
        client.list_runs()


def test_list_runs_by_job_reads_every_jobs_runs_in_one_request() -> None:
    queries: list[str] = []
    sent: list[Mapping[str, Any] | None] = []
    newer, older = {**_RUN, "runId": "run-2"}, {**_RUN, "runId": "run-1"}

    def request_json(query: str, variables: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        queries.append(query)
        sent.append(variables)
        return {
            "data": {
                "job0": {"__typename": "Runs", "results": [newer, older]},
                "job1": {"__typename": "Runs", "results": []},
            }
        }

    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    runs = client.list_runs_by_job(["sales_pipeline", 'say "hi"'], limit=5)

    assert {name: [run.run_id for run in of] for name, of in runs.items()} == {
        "sales_pipeline": ["run-2", "run-1"],
        'say "hi"': [],
    }
    assert sent == [{"job0": {"pipelineName": "sales_pipeline"}, "job1": {"pipelineName": 'say "hi"'}, "limit": 5}]
    assert len(queries) == 1 and "say" not in queries[0]


def test_list_runs_by_job_without_a_job_makes_no_request() -> None:
    sent: list[Mapping[str, Any] | None] = []

    assert _client({}, sent).list_runs_by_job([], limit=5) == {}
    assert sent == []


def test_list_runs_by_job_reports_dagsters_own_error() -> None:
    client = _client(
        {
            "job0": {"__typename": "Runs", "results": []},
            "job1": {"__typename": "PythonError", "message": "storage unavailable"},
        }
    )

    with pytest.raises(ServiceClientError, match="could not list runs: storage unavailable"):
        client.list_runs_by_job(["a", "b"], limit=5)


def test_get_run_returns_none_for_an_unknown_run() -> None:
    client = _client({"runOrError": {"__typename": "RunNotFoundError", "message": "Run x not found"}})

    assert client.get_run("x") is None


def test_get_run_reads_the_run() -> None:
    run = _client({"runOrError": {"__typename": "Run", **_RUN}}).get_run("run-1")

    assert run is not None and run.status == "STARTED" and run.ended_at is None


def test_a_launch_with_its_repository_and_key_queries_no_workspace_and_tags_the_run_with_the_key() -> None:
    queries: list[str] = []
    sent: list[Mapping[str, Any] | None] = []

    def request_json(query: str, variables: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        queries.append(query)
        sent.append(variables)
        launched = {"__typename": "LaunchRunSuccess", "run": {"runId": "run-9", "status": "QUEUED"}}
        return {"data": {"launchRun": launched}}

    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    run_id = client.launch(
        "sales_order_revenue_pipeline",
        tags={"openlakeforge/launched-by": "ada@example.com"},
        repository=("sales-dagster", "__repository__"),
        launch_key="req-1",
        key_tag="openlakeforge/launch-key",
    )

    assert run_id == "run-9"
    assert len(queries) == 1 and "launchRun" in queries[0]
    params = sent[0]["executionParams"]  # type: ignore[index]
    assert params["selector"]["repositoryLocationName"] == "sales-dagster"
    assert params["executionMetadata"]["tags"] == [
        {"key": "openlakeforge/launched-by", "value": "ada@example.com"},
        {"key": "openlakeforge/launch-key", "value": "req-1"},
    ]


def test_a_lost_launch_response_is_found_by_the_callers_own_key_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    from openlakeforge_services import dagster as dagster_module
    from openlakeforge_services.dagster import DagsterTransientError

    lookups: list[Mapping[str, Any] | None] = []

    def request_json(query: str, variables: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        if "ExistingRun" in query:
            lookups.append(variables)
            return {"data": {"runsOrError": {"__typename": "Runs", "results": [{"runId": "run-7"}]}}}
        raise DagsterTransientError("connection reset")

    monkeypatch.setattr(dagster_module, "LAUNCH_RETRY_DELAY_SECONDS", 0)
    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    run_id = client.launch("job", repository=("loc", "repo"), launch_key="req-1", key_tag="openlakeforge/launch-key")

    assert run_id == "run-7"
    assert lookups == [{"tag": "openlakeforge/launch-key", "key": "req-1"}]


@pytest.mark.parametrize(
    "lookup",
    [
        pytest.param(DagsterTransientError("connection reset"), id="lookup-unreachable"),
        pytest.param({"data": {"runsOrError": {"__typename": "PythonError", "message": "boom"}}}, id="lookup-error"),
        pytest.param({"data": {"runsOrError": {"__typename": "Runs"}}}, id="lookup-without-results"),
        pytest.param({"data": {"runsOrError": {"__typename": "Runs", "results": None}}}, id="lookup-null-results"),
        pytest.param({"data": {"runsOrError": {"__typename": "Runs", "results": [{"runId": None}]}}}, id="null-run-id"),
        pytest.param({"data": {"runsOrError": {"__typename": "Runs", "results": [{"runId": ""}]}}}, id="empty-run-id"),
        pytest.param({"data": {"runsOrError": {"__typename": "Runs", "results": [{}]}}}, id="missing-run-id"),
    ],
)
def test_a_lost_launch_reply_whose_run_cannot_be_looked_up_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch, lookup: Exception | Mapping[str, Any]
) -> None:
    from openlakeforge_services import dagster as dagster_module

    launches: list[Mapping[str, Any] | None] = []

    def request_json(query: str, variables: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        if "ExistingRun" in query:
            if isinstance(lookup, Exception):
                raise lookup
            return lookup
        launches.append(variables)
        # Accepted, but the reply is not Dagster's: a proxy answered for the restarting webserver.
        return {}

    monkeypatch.setattr(dagster_module, "LAUNCH_RETRY_DELAY_SECONDS", 0)
    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    with pytest.raises(ServiceClientError, match="is unconfirmed") as raised:
        client.launch("job", repository=("loc", "repo"), launch_key="req-1", key_tag="openlakeforge/launch-key")

    assert not isinstance(raised.value, DagsterTransientError)
    assert len(launches) == 1


def _reload_entry(image: str | None, *, load_error: str | None = None) -> dict[str, Any]:
    metadata = [{"key": "host", "value": "openlakeforge-dagster"}]
    if image is not None:
        metadata.append({"key": "image", "value": image})
    loaded: dict[str, Any] = {"__typename": "RepositoryLocation"}
    if load_error:
        loaded = {"__typename": "PythonError", "message": load_error}
    return {
        "reloadRepositoryLocation": {
            "__typename": "WorkspaceLocationEntry",
            "displayMetadata": metadata,
            "locationOrLoadError": loaded,
        }
    }


def test_reloading_a_location_returns_the_image_its_code_server_reports() -> None:
    sent: list[Mapping[str, Any] | None] = []
    client = _client(_reload_entry("repo/project-code@sha256:abc"), sent)

    assert client.reload_location_image("openlakeforge-dagster") == "repo/project-code@sha256:abc"
    assert sent == [{"repositoryLocationName": "openlakeforge-dagster"}]


def test_a_location_that_reports_no_image_reloads_to_none() -> None:
    assert _client(_reload_entry(None)).reload_location_image("openlakeforge-dagster") is None


def test_a_location_that_fails_to_load_after_the_reload_is_an_error() -> None:
    client = _client(_reload_entry("repo/project-code@sha256:abc", load_error="ModuleNotFoundError: lakehouse_code"))

    with pytest.raises(ServiceClientError, match="failed to load: ModuleNotFoundError"):
        client.reload_location_image("openlakeforge-dagster")


def test_reloading_a_location_the_webserver_does_not_know_is_an_error() -> None:
    client = _client(
        {"reloadRepositoryLocation": {"__typename": "RepositoryLocationNotFound", "message": "no such location"}}
    )

    with pytest.raises(ServiceClientError, match="could not reload code location sales-dagster: no such location"):
        client.reload_location_image("sales-dagster")


def test_run_failures_reads_failed_steps_with_their_cause_chain_and_the_runs_own_failure_in_order() -> None:
    step = {
        "stepKey": "silver_sales",
        "error": {
            "message": 'Error occurred while executing op "silver_sales":',
            "className": "DagsterExecutionStepExecutionError",
            "cause": {"message": "orders.amount expected decimal", "className": "FloeSchemaMismatch", "cause": None},
        },
    }
    events = [{"message": "Run worker pod terminated: OOMKilled"}, {}, step]
    client = _client({"logsForRun": {"__typename": "EventConnection", "events": events}})

    assert client.run_failures("run-1") == [
        DagsterFailure(None, (DagsterError("Run worker pod terminated: OOMKilled", None),)),
        DagsterFailure(
            "silver_sales",
            (
                DagsterError('Error occurred while executing op "silver_sales":', "DagsterExecutionStepExecutionError"),
                DagsterError("orders.amount expected decimal", "FloeSchemaMismatch"),
            ),
        ),
    ]


def test_run_failures_reports_an_event_log_dagster_could_not_read() -> None:
    client = _client({"logsForRun": {"__typename": "RunNotFoundError", "message": "run run-1 not found"}})

    with pytest.raises(ServiceClientError, match="event log of run run-1: run run-1 not found"):
        client.run_failures("run-1")


@pytest.mark.parametrize("reply", [{}, {"data": None}, {"data": {}}], ids=["empty-object", "null-data", "empty-data"])
def test_a_reply_that_is_not_a_graphql_response_is_transient(reply: Mapping[str, Any]) -> None:
    client = DagsterClient("http://dagster/graphql", request_json=lambda _query, _variables=None: reply)

    with pytest.raises(DagsterTransientError, match="not a GraphQL response"):
        client.list_jobs()
