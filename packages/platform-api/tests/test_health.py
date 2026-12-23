"""The stage and pipeline health routes against a loopback Dagster that also answers the Schedules query."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, get_args

import pytest
from conftest import Mint
from fastapi.testclient import TestClient
from openlakeforge_core import Signal
from openlakeforge_core.metrics import RANGES
from test_reads import MAPPED, MAPPED_JOBS, UNREACHABLE, FakeDagster, _as, _settings

from openlakeforge_platform_api.app import create_app
from openlakeforge_platform_api.models import MetricRangeName
from openlakeforge_platform_api.pipeline_health import RUN_CAP, RUN_WINDOW
from openlakeforge_platform_api.service_probes import StageTargets
from openlakeforge_platform_api.settings import Settings, SettingsError

NOW = time.time()
HOUR = 3600


def _run(run_id: str, status: str, age: float, job: str = "orders_job") -> dict[str, Any]:
    created = NOW - age
    return {
        "runId": run_id,
        "jobName": job,
        "status": status,
        "creationTime": created,
        "startTime": created + 1,
        "endTime": None if status == "STARTED" else created + 60,
        "tags": [{"key": "secret/tag", "value": "do-not-expose"}],
    }


class ScheduledDagster(FakeDagster):
    def __init__(self) -> None:
        super().__init__()
        self.schedules: list[dict[str, Any]] = []
        self.fail_runs_created_after = False

    def answer(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if "query Schedules" in query:
            repository = {"schedules": self.schedules}
            return {"repositoriesOrError": {"__typename": "RepositoryConnection", "nodes": [repository]}}
        created_after = variables.get("filter", {}).get("createdAfter")
        if "query Runs" in query and created_after is not None and self.fail_runs_created_after:
            return {"runsOrError": {"__typename": "PythonError", "message": "Traceback: the run storage is down"}}
        if "query Runs" in query and created_after is not None:
            runs = [run for run in self.runs if run["creationTime"] > created_after][: variables["limit"]]
            return {"runsOrError": {"__typename": "Runs", "results": runs}}
        return super().answer(query, variables)


def _schedule(
    status: str,
    due_age: float,
    *,
    tick_age: float | None = None,
    started_age: float | None = None,
    declared: str = "STOPPED",
) -> dict[str, Any]:
    """A daily schedule whose latest due time was `due_age` seconds ago, whatever its ticks say."""
    due = datetime.fromtimestamp(NOW - due_age, UTC)
    ticks = [] if tick_age is None else [{"timestamp": NOW - tick_age}]
    started = None if started_age is None else NOW - started_age
    return {
        "name": "orders_daily",
        "pipelineName": "orders_job",
        "cronSchedule": f"{due.minute} {due.hour} * * *",
        "executionTimezone": "UTC",
        "defaultStatus": declared,
        "scheduleState": {
            "status": status,
            "typeSpecificData": {"__typename": "ScheduleData", "startTimestamp": started},
            "ticks": ticks,
        },
    }


def _signal_of(api: TestClient, mint: Mint, kind: str) -> dict[str, Any]:
    (pipeline,) = api.get(PIPELINES, headers=_as(mint, "data-engineer")).json()["pipelines"]
    return next(signal for signal in pipeline["signals"] if signal["kind"] == kind)


def _expected_run(api: TestClient, mint: Mint) -> dict[str, Any]:
    return _signal_of(api, mint, "expected_run")


def _freshness(api: TestClient, mint: Mint) -> dict[str, Any]:
    return _signal_of(api, mint, "freshness")


@pytest.fixture
def dagster() -> Iterator[ScheduledDagster]:
    fake = ScheduledDagster()
    yield fake
    fake.close()


@pytest.fixture
def api(settings: Settings, dagster: ScheduledDagster) -> TestClient:
    # prod is enabled but has no Dagster, as in test_reads.
    return TestClient(create_app(_settings(settings, dagster_graphql_urls={"dev": f"{dagster.url}/graphql"})))


STAGE = "/api/v1/stages/dev/health"
PIPELINES = "/api/v1/stages/dev/health/pipelines"


@pytest.mark.parametrize("path", [STAGE, PIPELINES])
@pytest.mark.parametrize(
    ("role", "status"), [("platform-admin", 200), ("data-engineer", 200), ("analyst", 403), ("viewer", 403)]
)
def test_health_admits_data_engineer_and_above(api: TestClient, mint: Mint, path: str, role: str, status: int) -> None:
    assert api.get(path, headers=_as(mint, role)).status_code == status


@pytest.mark.parametrize("path", [STAGE, PIPELINES])
def test_a_direct_request_without_a_token_is_denied(api: TestClient, path: str) -> None:
    response = api.get(path)

    assert response.status_code == 401
    assert "orders_job" not in response.text


@pytest.mark.parametrize("jobs", [1, 10])
def test_reading_a_stage_makes_the_same_requests_whatever_its_number_of_jobs(
    api: TestClient, dagster: ScheduledDagster, mint: Mint, jobs: int
) -> None:
    dagster.jobs = [{"name": f"job_{index}", "description": ""} for index in range(jobs)]

    response = api.get(PIPELINES, headers=_as(mint, "data-engineer"))

    assert len(response.json()["pipelines"]) == jobs
    # The jobs, the schedules and every job's runs.
    assert len(dagster.variables) == 3


@pytest.mark.parametrize("path", [STAGE, PIPELINES])
def test_a_stage_that_is_not_enabled_is_refused(api: TestClient, mint: Mint, path: str) -> None:
    assert api.get(path.replace("/dev/", "/staging/"), headers=_as(mint, "platform-admin")).status_code == 404


def test_the_last_success_is_the_run_that_completed_last_wherever_it_is_reported(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    # A is created first and finishes last; B starts and finishes inside A's run.
    slow = {**_run("a", "SUCCESS", 3 * HOUR), "endTime": NOW - HOUR}
    quick = {**_run("b", "SUCCESS", 2.5 * HOUR), "endTime": NOW - 2.25 * HOUR}
    dagster.runs = [quick, slow]

    (pipeline,) = api.get(PIPELINES, headers=_as(mint, "data-engineer")).json()["pipelines"]

    assert pipeline["last_success"]["run_id"] == "a"
    assert datetime.fromisoformat(pipeline["freshness"]["last_success_at"]).timestamp() == pytest.approx(NOW - HOUR)
    assert next(s for s in pipeline["signals"] if s["kind"] == "latest_success")["run"] == "a"


def test_a_healthy_scheduled_pipeline_reports_its_runs_and_freshness(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r2", "SUCCESS", HOUR), _run("r1", "FAILURE", 5 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, tick_age=2 * HOUR)]

    body = api.get(PIPELINES, headers=_as(mint, "data-engineer")).json()

    (pipeline,) = body["pipelines"]
    assert pipeline["state"] == "healthy"
    assert pipeline["latest_run"]["run_id"] == "r2"
    assert pipeline["last_success"]["run_id"] == "r2"
    assert pipeline["failed_runs"] == 1
    assert pipeline["schedule"]["status"] == "running"
    assert 0 < pipeline["freshness"]["age_seconds"] < 2 * HOUR
    assert "do-not-expose" not in str(body)
    assert body["thresholds"]["schedule_grace_seconds"] > 0


def test_a_failed_latest_run_is_critical_and_rolls_up_to_the_stage(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r2", "FAILURE", HOUR), _run("r1", "SUCCESS", 5 * HOUR)]

    stage = api.get(STAGE, headers=_as(mint, "data-engineer")).json()

    assert stage["state"] == "critical"
    assert stage["pipelines"] == [
        {"job": "orders_job", "domain": None, "product": None, "state": "critical", "failed_runs": 1}
    ]


def test_a_stopped_scheduler_after_yesterdays_run_is_critical_once_todays_run_is_overdue(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    # The daemon stopped after yesterday's run: its last tick is yesterday's, and the webserver still answers.
    dagster.runs = [_run("r1", "SUCCESS", 22 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, tick_age=22 * HOUR)]

    assert _expected_run(api, mint)["state"] == "critical"
    stage = api.get(STAGE, headers=_as(mint, "data-engineer")).json()
    assert stage["state"] == "critical"
    assert stage["pipelines"] == [
        {"job": "orders_job", "domain": None, "product": None, "state": "critical", "failed_runs": 0}
    ]


def test_a_schedule_within_its_grace_period_is_not_yet_critical(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 24 * HOUR + 60)]
    dagster.schedules = [_schedule("RUNNING", 60, tick_age=24 * HOUR)]

    assert _expected_run(api, mint)["state"] == "healthy"


def test_a_running_schedule_that_never_ticked_is_unknown_not_healthy(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    # No tick and no start time: nothing shows the schedule was on when its run came due.
    dagster.runs = [_run("r1", "SUCCESS", 30 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR)]

    assert _expected_run(api, mint)["state"] == "unknown"
    assert api.get(STAGE, headers=_as(mint, "data-engineer")).json()["state"] != "healthy"


def test_a_schedule_known_to_be_on_that_never_ticked_is_critical(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 30 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, started_age=3 * 24 * HOUR)]

    assert _expected_run(api, mint)["state"] == "critical"


def test_a_run_before_the_schedule_was_switched_on_is_not_expected(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 30 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, started_age=HOUR)]

    assert _expected_run(api, mint)["state"] == "healthy"


def test_a_run_started_after_the_latest_due_time_is_healthy(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r2", "SUCCESS", HOUR), _run("r1", "SUCCESS", 25 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, tick_age=2 * HOUR)]

    assert _expected_run(api, mint)["state"] == "healthy"


def test_a_stopped_schedule_is_disabled_whatever_its_cron_says(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 30 * HOUR)]
    dagster.schedules = [_schedule("STOPPED", 2 * HOUR)]

    assert _expected_run(api, mint)["state"] == "disabled"


def test_a_cron_that_cannot_be_read_is_unknown_not_healthy(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", HOUR)]
    dagster.schedules = [{**_schedule("RUNNING", 2 * HOUR), "cronSchedule": "['0 1 * * *', '0 2 * * *']"}]

    assert _expected_run(api, mint)["state"] == "unknown"


def test_a_missed_runs_expected_run_signal_carries_the_cron_occurrence_and_no_other_kind_has_a_due(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 22 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, tick_age=22 * HOUR)]
    # The cron names the due minute, so the occurrence is that minute's start.
    occurrence = datetime.fromtimestamp(NOW - 2 * HOUR, UTC).replace(second=0, microsecond=0)

    (pipeline,) = api.get(PIPELINES, headers=_as(mint, "data-engineer")).json()["pipelines"]
    states = {signal["kind"]: signal["state"] for signal in pipeline["signals"]}
    dues = {signal["kind"]: signal["due"] for signal in pipeline["signals"]}

    assert states["expected_run"] == "critical"
    assert datetime.fromisoformat(dues.pop("expected_run")) == occurrence
    assert dues == dict.fromkeys(["execution", "latest_success", "freshness"])


def test_a_schedule_switched_on_after_its_occurrence_gives_no_due_while_the_schedule_keeps_its_last_expected_at(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 30 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, started_age=HOUR)]

    (pipeline,) = api.get(PIPELINES, headers=_as(mint, "data-engineer")).json()["pipelines"]

    assert next(signal for signal in pipeline["signals"] if signal["kind"] == "expected_run")["due"] is None
    assert pipeline["schedule"]["last_expected_at"] is not None


@pytest.mark.parametrize(
    ("schedules", "state"),
    [
        # Running, but no tick and no start time: nothing shows the schedule was on when its run came due.
        ([_schedule("RUNNING", 2 * HOUR)], "unknown"),
        ([_schedule("STOPPED", 2 * HOUR)], "disabled"),
        ([], "disabled"),
    ],
    ids=["unknown", "stopped", "absent"],
)
def test_an_expected_run_that_judged_no_occurrence_has_no_due(
    api: TestClient, mint: Mint, dagster: ScheduledDagster, schedules: list[dict[str, Any]], state: str
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 30 * HOUR)]
    dagster.schedules = schedules

    expected_run = _expected_run(api, mint)

    assert (expected_run["state"], expected_run["due"]) == (state, None)


def test_a_daily_pipeline_with_a_success_since_the_previous_due_time_is_fresh(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, tick_age=2 * HOUR)]

    assert _freshness(api, mint)["state"] == "healthy"


def test_a_daily_pipeline_whose_latest_run_is_overdue_is_stale(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 22 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, tick_age=22 * HOUR)]

    assert _freshness(api, mint)["state"] == "critical"


def test_a_due_run_still_inside_its_grace_does_not_hide_the_one_before_it(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    # The latest due time was a minute ago (within grace), but yesterday's due run never succeeded either.
    dagster.runs = [_run("r1", "SUCCESS", 49 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 60, tick_age=49 * HOUR)]

    assert _freshness(api, mint)["state"] == "critical"


def test_a_due_run_inside_its_grace_is_not_yet_stale(api: TestClient, mint: Mint, dagster: ScheduledDagster) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 24 * HOUR + 60)]
    dagster.schedules = [_schedule("RUNNING", 60, tick_age=24 * HOUR)]

    assert _freshness(api, mint)["state"] == "healthy"


@pytest.mark.parametrize("status", ["STOPPED", None])
def test_a_stopped_or_manual_pipeline_is_disabled_never_stale(
    api: TestClient, mint: Mint, dagster: ScheduledDagster, status: str | None
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 30 * 24 * HOUR)]
    dagster.schedules = [] if status is None else [_schedule(status, 2 * HOUR)]

    assert _freshness(api, mint)["state"] == "disabled"


def test_a_schedule_not_shown_to_be_on_gives_unknown_freshness(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 30 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR)]

    assert _freshness(api, mint)["state"] == "unknown"


def test_a_success_older_than_one_cadence_stops_being_evidence(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    # Six days old is inside the old seven-day bound, but a daily pipeline's own bound is one day plus the grace.
    dagster.runs = [_run("r1", "SUCCESS", 6 * 24 * HOUR)]
    dagster.schedules = [_schedule("RUNNING", 2 * HOUR, started_age=30 * 24 * HOUR)]

    (pipeline,) = api.get(PIPELINES, headers=_as(mint, "data-engineer")).json()["pipelines"]
    states = {signal["kind"]: signal["state"] for signal in pipeline["signals"]}
    assert states["latest_success"] == "unknown"
    assert states["freshness"] == "critical"


def test_slim_with_no_metrics_still_answers_and_never_calls_absent_integrations_healthy(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [_run("r1", "SUCCESS", HOUR)]
    dagster.schedules = [_schedule("STOPPED", 2 * HOUR)]

    stage = api.get(STAGE, headers=_as(mint, "data-engineer")).json()

    assert stage["state"] == "healthy"
    integrations = {item["name"]: item["status"] for item in stage["integrations"]}
    assert integrations == {
        "dagster": "available",
        "services": "disabled",
        "quality": "not_provided",
        "quality-sync": "not_provided",
        "metrics": "disabled",
    }


SUMMARY = "s3://ops/activations/dev/quality-sync/summary.json"


class RecordingProber:
    def __init__(self) -> None:
        self.targets: list[StageTargets] = []

    def probe(self, targets: StageTargets) -> list[Signal]:
        self.targets.append(targets)
        return []


def test_a_governed_stage_has_its_publication_read_from_its_own_summary(
    settings: Settings, dagster: ScheduledDagster, mint: Mint
) -> None:
    prober = RecordingProber()
    configured = _settings(
        settings,
        dagster_graphql_urls={"dev": f"{dagster.url}/graphql"},
        stage_namespaces={"dev": "olf-dev"},
        quality_sync_summaries={"dev": SUMMARY},
    )
    api = TestClient(create_app(configured, service_probes=prober))

    stage = api.get(STAGE, headers=_as(mint, "data-engineer")).json()

    assert {item["name"]: item["status"] for item in stage["integrations"]}["quality-sync"] == "available"
    assert [targets.quality_sync_summary_uri for targets in prober.targets] == [SUMMARY]


@pytest.mark.parametrize(
    "summaries",
    [{"staging": SUMMARY}, {"dev": "s3://ops/activations/dev/quality-sync/"}, {"dev": "https://ops/summary.json"}],
)
def test_a_summary_setting_outside_the_stages_or_not_one_s3_object_is_refused(
    settings: Settings, summaries: dict[str, str]
) -> None:
    with pytest.raises(SettingsError, match="quality_sync_summaries"):
        _settings(settings, quality_sync_summaries=summaries)


def test_a_pipeline_that_never_ran_is_unknown_not_healthy(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = []

    stage = api.get(STAGE, headers=_as(mint, "data-engineer")).json()

    assert stage["state"] == "unknown"


def test_each_pipeline_names_its_domain_and_product_whether_or_not_it_has_run(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.jobs = MAPPED_JOBS
    dagster.runs = [_run("r1", "FAILURE", HOUR, job="order_revenue_pipeline")]

    stage = api.get(STAGE, headers=_as(mint, "data-engineer")).json()
    pipelines = api.get(PIPELINES, headers=_as(mint, "data-engineer")).json()["pipelines"]

    assert {p["job"]: (p["domain"], p["product"]) for p in stage["pipelines"]} == MAPPED
    assert {p["job"]: (p["domain"], p["product"]) for p in pipelines} == MAPPED
    # A tag that is not a plain name reads null and the job is still listed and evaluated.
    assert next(p for p in pipelines if p["job"] == "odd_pipeline")["state"] == "unknown"


def test_a_stale_latest_run_is_unknown_not_healthy(api: TestClient, mint: Mint, dagster: ScheduledDagster) -> None:
    dagster.runs = [_run("r1", "SUCCESS", 30 * 24 * HOUR)]

    assert api.get(STAGE, headers=_as(mint, "data-engineer")).json()["state"] == "unknown"


def test_an_unreachable_dagster_is_unknown_and_unavailable_with_no_error_text(settings: Settings, mint: Mint) -> None:
    api = TestClient(create_app(_settings(settings, dagster_graphql_urls={"dev": UNREACHABLE})))

    stage = api.get(STAGE, headers=_as(mint, "data-engineer"))

    assert stage.status_code == 200
    assert stage.json()["state"] == "unknown"
    assert stage.json()["integrations"][0] == {
        "name": "dagster",
        "status": "unavailable",
        "reason": "Dagster could not be read",
    }
    assert stage.json()["failed_runs"] is None
    pipelines = api.get(PIPELINES, headers=_as(mint, "data-engineer")).json()
    assert pipelines["pipelines"] == []
    assert pipelines["failed_runs"] is None


def test_a_stage_with_no_dagster_is_disabled_for_stage_health_and_absent_for_pipelines(
    api: TestClient, mint: Mint
) -> None:
    headers = _as(mint, "data-engineer")

    stage = api.get("/api/v1/stages/prod/health", headers=headers).json()

    assert stage["state"] == "unknown"
    assert stage["integrations"][0]["status"] == "disabled"
    assert stage["failed_runs"] is None
    assert api.get("/api/v1/stages/prod/health/pipelines", headers=headers).status_code == 404


@pytest.mark.parametrize(
    ("status", "declared", "expected"),
    [("STOPPED", "RUNNING", "warning"), ("STOPPED", "STOPPED", "disabled")],
)
def test_a_stopped_schedule_is_a_mismatch_only_when_the_cadence_declares_it_running(
    api: TestClient, mint: Mint, dagster: ScheduledDagster, status: str, declared: str, expected: str
) -> None:
    dagster.schedules = [_schedule(status, 2 * HOUR, declared=declared)]

    assert _expected_run(api, mint)["state"] == expected


def _window_of(api: TestClient, mint: Mint, path: str, range_name: str) -> dict[str, Any]:
    response = api.get(f"{path}?range={range_name}", headers=_as(mint, "data-engineer"))
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def test_the_range_scopes_the_failed_run_counts_and_never_the_state(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    dagster.runs = [
        _run("r4", "SUCCESS", 600),
        _run("r3", "FAILURE", 1800),
        _run("r2", "FAILURE", 3 * HOUR),
        _run("r1", "FAILURE", 2 * 24 * HOUR),
    ]
    expected = {"1h": 1, "6h": 2, "24h": 2, "7d": 3}
    signals: list[list[tuple[str, str]]] = []

    for range_name, failed in expected.items():
        stage = _window_of(api, mint, STAGE, range_name)
        pipelines = _window_of(api, mint, PIPELINES, range_name)
        (pipeline,) = pipelines["pipelines"]
        assert stage["state"] == "healthy"
        assert stage["pipelines"][0]["state"] == pipeline["state"] == "healthy"
        signals.append([(signal["kind"], signal["state"]) for signal in pipeline["signals"]])
        assert stage["failed_runs"] == stage["pipelines"][0]["failed_runs"] == failed
        assert pipelines["failed_runs"] == pipeline["failed_runs"] == failed
        assert pipeline["covered_from"] is None
        for body in (stage, pipelines):
            window = body["window"]
            assert window["range"] == range_name
            assert window["covered_from"] is None
            assert window["to"] == body["evaluated_at"]
            span = datetime.fromisoformat(window["to"]) - datetime.fromisoformat(window["from"])
            assert span == RANGES[range_name].duration
    assert all(each == signals[0] for each in signals)


def test_the_default_range_is_24h(api: TestClient, mint: Mint, dagster: ScheduledDagster) -> None:
    dagster.runs = [_run("r2", "SUCCESS", 600), _run("r1", "FAILURE", 2 * 24 * HOUR)]

    stage = api.get(STAGE, headers=_as(mint, "data-engineer")).json()

    assert stage["window"]["range"] == "24h"
    assert stage["failed_runs"] == 0


def test_a_window_holding_more_runs_than_a_jobs_own_read_is_counted_whole(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    failures = [_run(f"f{index}", "FAILURE", 2 * HOUR + index) for index in range(RUN_WINDOW + 5)]
    dagster.runs = [_run("latest", "SUCCESS", 600), *failures]

    body = _window_of(api, mint, PIPELINES, "24h")

    (pipeline,) = body["pipelines"]
    assert pipeline["failed_runs"] == RUN_WINDOW + 5
    assert pipeline["covered_from"] is None
    assert body["window"]["covered_from"] is None


def test_a_job_with_more_runs_than_the_read_bound_reports_where_its_count_starts(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    # RUN_CAP failures in the last hours, and one more failure and an older one still in the 24 h window.
    recent = [_run(f"f{index}", "FAILURE", 60 + index) for index in range(RUN_CAP)]
    dagster.runs = [*recent, _run("hidden", "FAILURE", 10 * HOUR), _run("old", "SUCCESS", 20 * HOUR)]
    oldest_read = datetime.fromtimestamp(NOW - 60 - (RUN_CAP - 1), UTC)

    stage = _window_of(api, mint, STAGE, "24h")
    body = _window_of(api, mint, PIPELINES, "24h")

    (pipeline,) = body["pipelines"]
    assert pipeline["failed_runs"] == RUN_CAP
    assert datetime.fromisoformat(pipeline["covered_from"]) == oldest_read
    assert datetime.fromisoformat(body["window"]["covered_from"]) == oldest_read
    assert datetime.fromisoformat(stage["window"]["covered_from"]) == oldest_read
    assert stage["failed_runs"] == RUN_CAP


@pytest.mark.parametrize("path", [STAGE, PIPELINES])
@pytest.mark.parametrize("range_name", ["30d", "2h", "", "24H"])
def test_a_range_outside_the_vocabulary_is_a_400(
    api: TestClient, mint: Mint, dagster: ScheduledDagster, path: str, range_name: str
) -> None:
    response = api.get(f"{path}?range={range_name}", headers=_as(mint, "data-engineer"))

    assert response.status_code == 400
    assert response.json()["detail"] == "range must be one of 1h, 6h, 24h, 7d"


def test_the_health_window_takes_the_metrics_routes_range_vocabulary() -> None:
    assert get_args(MetricRangeName) == tuple(RANGES)


def test_the_stage_count_covers_the_span_every_jobs_count_is_complete_over(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    # orders_job fills the read cap within minutes; billing_job failed once two hours ago, before that span starts.
    dagster.jobs = [{"name": "orders_job", "description": None}, {"name": "billing_job", "description": None}]
    recent = [_run(f"f{index}", "FAILURE", 60 + index) for index in range(RUN_CAP)]
    dagster.runs = [*recent, _run("b1", "FAILURE", 2 * HOUR, job="billing_job")]
    covered_from = datetime.fromtimestamp(NOW - 60 - (RUN_CAP - 1), UTC)

    stage = _window_of(api, mint, STAGE, "24h")
    body = _window_of(api, mint, PIPELINES, "24h")

    counts = {pipeline["job"]: pipeline["failed_runs"] for pipeline in body["pipelines"]}
    assert counts == {"orders_job": RUN_CAP, "billing_job": 1}
    assert {pipeline["job"]: pipeline["failed_runs"] for pipeline in stage["pipelines"]} == counts
    for answer in (stage, body):
        assert datetime.fromisoformat(answer["window"]["covered_from"]) == covered_from
        assert answer["failed_runs"] == RUN_CAP


def test_a_failed_count_read_leaves_the_state_and_signals_and_gives_no_count(
    api: TestClient, mint: Mint, dagster: ScheduledDagster
) -> None:
    # More failures in the last hour than a job's own read holds, so every range needs the stage-wide count read.
    dagster.runs = [_run(f"f{index}", "FAILURE", 60 + index) for index in range(RUN_WINDOW + 5)]
    dagster.fail_runs_created_after = True
    answers = []

    for range_name in ("1h", "7d"):
        stage = _window_of(api, mint, STAGE, range_name)
        body = _window_of(api, mint, PIPELINES, range_name)
        (pipeline,) = body["pipelines"]
        assert stage["state"] == pipeline["state"] == "critical"
        assert stage["integrations"][0]["status"] == body["integrations"][0]["status"] == "available"
        assert stage["failed_runs"] is body["failed_runs"] is None
        assert stage["pipelines"][0]["failed_runs"] is pipeline["failed_runs"] is None
        assert "Traceback" not in str(body) + str(stage)
        answers.append((stage["state"], [(signal["kind"], signal["state"]) for signal in pipeline["signals"]]))

    assert answers[0] == answers[1]
