"""Observed SLA compliance read through the pipeline health reads, at a fixed `now`."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest
from openlakeforge_core.quality import (
    PipelineOutcome,
    QualityManifest,
    QualityOutcome,
    QualityResult,
)
from openlakeforge_core.sla import parse_sla
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.dagster import DagsterClient, DagsterJob, DagsterRun, DagsterSchedule

from openlakeforge_platform_api.pipeline_health import DOMAIN_TAG, PRODUCT_TAG, PipelineEvaluation, QualityEvidence
from openlakeforge_platform_api.sla_compliance import (
    SlaDeclarations,
    SlaState,
    StageCompliance,
    _ready_floor,
    _score_of,
    quality_score,
    read_stage_compliance,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
ON_SINCE = datetime(2026, 1, 1, tzinfo=UTC).timestamp()


def _hours_ago(hours: float) -> float:
    return (NOW - timedelta(hours=hours)).timestamp()


def _success(job: str, hours: float) -> DagsterRun:
    end = _hours_ago(hours)
    return DagsterRun(f"{job}-{hours}", job, "SUCCESS", end - 120, end - 119, end)


class FakeDagster(DagsterClient):
    def __init__(
        self,
        runs: dict[str, list[DagsterRun]],
        *,
        stopped: tuple[str, ...] = (),
        broken: bool = False,
        observed_start: bool = True,
        scheduled: bool = True,
    ) -> None:
        super().__init__("http://dagster.invalid/graphql")
        self.runs, self.stopped, self.broken, self.observed_start = runs, stopped, broken, observed_start
        self.scheduled = scheduled

    def list_jobs(self) -> list[DagsterJob]:
        if self.broken:
            raise ServiceClientError("PythonError: storage unavailable")
        return [
            DagsterJob("loc", "repo", job, "", {DOMAIN_TAG: "sales", PRODUCT_TAG: job.removesuffix("_pipeline")})
            for job in self.runs
        ]

    def list_schedules(self) -> list[DagsterSchedule]:
        if not self.scheduled:
            return []
        return [
            DagsterSchedule(
                name=f"{job}_daily",
                job_name=job,
                status="STOPPED" if job in self.stopped else "RUNNING",
                cron_schedule="30 1 * * *",
                timezone="UTC",
                started_at=ON_SINCE if self.observed_start else None,
                last_tick_at=ON_SINCE if self.observed_start else None,
            )
            for job in self.runs
        ]

    def list_runs_by_job(self, job_names: Sequence[str], *, limit: int) -> dict[str, list[DagsterRun]]:
        return {name: self.runs.get(name, [])[:limit] for name in job_names}


SLAS = {
    "sales_core": parse_sla({"tier": "SILVER", "freshness": {"maximumAge": "PT26H"}}, where="p"),
    "order_revenue": parse_sla({"tier": "GOLD", "freshness": {"maximumAge": "PT27H"}}, where="p"),
}
DECLARED = SlaDeclarations(SLAS, {"order_revenue": ("sales_core",)})


def _ran(core_hours: float | None, revenue_hours: float | None, *, stopped: tuple[str, ...] = ()) -> FakeDagster:
    """Dagster with each product's pipeline last succeeding that many hours ago; None for one that never has."""
    jobs = {"sales_core_pipeline": core_hours, "order_revenue_pipeline": revenue_hours}
    runs = {job: [_success(job, hours)] if hours is not None else [] for job, hours in jobs.items()}
    return FakeDagster(runs, stopped=stopped)


def _compliance(client: DagsterClient | None, declarations: SlaDeclarations = DECLARED) -> StageCompliance:
    return read_stage_compliance(client, "dev", NOW, declarations)


def test_products_with_recent_successful_runs_are_compliant() -> None:
    stage = _compliance(_ran(10, 9))

    assert {entry.product: (entry.state, entry.cause) for entry in stage.products} == {
        "order_revenue": (SlaState.COMPLIANT, "within_bounds"),
        "sales_core": (SlaState.COMPLIANT, "within_bounds"),
    }
    assert {entry.stage for entry in stage.products} == {"dev"}
    assert stage.dagster.status == "available"


def test_stands_in_for_the_live_scenario_a_missed_upstream_run_breaches_the_consumer_whose_own_run_succeeded() -> None:
    """The SLA acceptance scenario, which a live run cannot stage (a 26 hour objective does not elapse in an e2e).

    It drives the real evaluator and the real `read_stage_pipelines` over Dagster-shaped runs: `sales_core` last
    succeeded 28 hours ago, `order_revenue`'s own run succeeded an hour ago.
    """
    stage = _compliance(_ran(28, 1))

    upstream = stage.of("sales_core")
    assert upstream is not None
    assert (upstream.state, upstream.cause) == (SlaState.BREACHED, "max_age_exceeded")
    downstream = stage.of("order_revenue")
    assert downstream is not None
    assert (downstream.state, downstream.cause) == (SlaState.BREACHED, "upstream:sales_core")


def test_an_upstream_with_no_successful_run_makes_the_consumer_unknown_never_compliant() -> None:
    stage = _compliance(_ran(None, 1))

    downstream = stage.of("order_revenue")
    assert downstream is not None
    assert (downstream.state, downstream.cause) == (SlaState.UNKNOWN, "upstream:sales_core")


def test_an_unreadable_dagster_leaves_every_product_unknown() -> None:
    stage = _compliance(FakeDagster({"sales_core_pipeline": []}, broken=True))

    assert stage.dagster.status == "unavailable"
    assert {(entry.state, entry.cause) for entry in stage.products} == {(SlaState.UNKNOWN, "evidence_unavailable")}


def test_a_stage_without_dagster_leaves_every_product_unknown() -> None:
    stage = _compliance(None)

    assert {entry.state for entry in stage.products} == {SlaState.UNKNOWN}


def test_a_product_no_job_reports_is_unknown() -> None:
    stage = _compliance(FakeDagster({"sales_core_pipeline": [_success("sales_core_pipeline", 2)]}))

    unobserved = stage.of("order_revenue")
    assert unobserved is not None
    assert (unobserved.state, unobserved.cause) == (SlaState.UNKNOWN, "evidence_unavailable")


def test_a_stopped_schedule_is_not_applicable_instead_of_a_breach() -> None:
    stage = _compliance(_ran(200, 1, stopped=("sales_core_pipeline",)))

    stopped = stage.of("sales_core")
    assert stopped is not None
    assert (stopped.state, stopped.cause) == (SlaState.NOT_APPLICABLE, "schedule_stopped")


def test_a_product_without_an_sla_still_limits_the_products_that_read_it() -> None:
    declarations = SlaDeclarations({"order_revenue": SLAS["order_revenue"]}, {"order_revenue": ("sales_core",)})
    stage = _compliance(_ran(40, 1), declarations)

    assert [(entry.product, entry.state, entry.cause) for entry in stage.products] == [
        ("order_revenue", SlaState.BREACHED, "upstream:sales_core")
    ]


def test_a_missed_availability_run_breaches_a_product_whose_age_is_within_its_bounds() -> None:
    sla = parse_sla(
        {
            "tier": "GOLD",
            "freshness": {"maximumAge": "PT48H"},
            "availability": {"schedule": "30 1 * * *", "gracePeriod": "PT1H"},
        },
        where="p",
    )
    # The 01:30 run is owed (it is 12:00), and the last success is from the day before.
    client = FakeDagster({"sales_core_pipeline": [_success("sales_core_pipeline", 20)]})

    stage = _compliance(client, SlaDeclarations({"sales_core": sla}, {}))

    assert (stage.products[0].state, stage.products[0].cause) == (SlaState.BREACHED, "run_missed")


def test_ready_by_floor_is_the_deadline_before_the_latest_one() -> None:
    freshness = {"maximumAge": "PT48H", "readyBy": "06:00", "timezone": "Europe/Paris"}
    sla = parse_sla({"tier": "GOLD", "freshness": freshness}, where="p")

    after_deadline = _ready_floor(sla, datetime(2026, 11, 28, 7, 0, tzinfo=UTC))
    before_deadline = _ready_floor(sla, datetime(2026, 11, 28, 4, 0, tzinfo=UTC))

    # 07:00 UTC is 08:00 in Paris, past today's 06:00; 04:00 UTC is 05:00, so yesterday's deadline is the latest.
    assert after_deadline == datetime(2026, 11, 27, 5, 0, tzinfo=UTC)
    assert before_deadline == datetime(2026, 11, 26, 5, 0, tzinfo=UTC)


def _result(outcome: QualityOutcome, check: str) -> QualityResult:
    return QualityResult(
        engine="dbt",
        stage="dev",
        domain="sales",
        product="order_revenue",
        check_id=check,
        engine_severity="error",
        outcome=outcome,
        pipeline_outcome=PipelineOutcome.CONTINUED,
        observed_at=NOW,
        dagster_run_id="run-1",
    )


def _manifest(*outcomes: QualityOutcome, complete: bool = True) -> QualityManifest:
    results = tuple(_result(outcome, f"check_{index}") for index, outcome in enumerate(outcomes))
    return QualityManifest("dev", "sales", "order_revenue", "run-1", results, complete=complete)


def test_the_quality_score_is_the_percent_of_checks_that_passed() -> None:
    passed, failed = QualityOutcome.PASSED, QualityOutcome.ERROR

    assert quality_score(_manifest(passed, passed, passed, failed)) == 75.0
    assert quality_score(_manifest(passed, passed)) == 100.0
    assert quality_score(_manifest(failed)) == 0.0


@pytest.mark.parametrize(
    "manifest",
    [
        None,
        _manifest(),
        _manifest(QualityOutcome.PASSED, complete=False),
        _manifest(QualityOutcome.PASSED, QualityOutcome.NOT_RUN),
        _manifest(QualityOutcome.PASSED, QualityOutcome.UNKNOWN),
    ],
)
def test_a_manifest_that_cannot_say_gives_no_score_instead_of_a_pass(manifest: QualityManifest | None) -> None:
    assert quality_score(manifest) is None


def test_the_quality_score_keeps_its_precision_so_a_score_just_under_the_minimum_is_not_rounded_up() -> None:
    passed, failed = QualityOutcome.PASSED, QualityOutcome.ERROR

    score = quality_score(_manifest(passed, passed, failed))

    assert score is not None
    assert score < 66.67
    assert score == pytest.approx(200 / 3)


def test_a_schedule_nothing_shows_was_on_at_the_due_time_leaves_the_availability_unknown_not_missed() -> None:
    sla = parse_sla(
        {"tier": "GOLD", "freshness": {"maximumAge": "PT48H"}, "availability": {"schedule": "30 1 * * *"}}, where="p"
    )
    # No start time and no tick: the schedule may have been deployed after today's 01:30, so no run was owed yet.
    client = FakeDagster({"sales_core_pipeline": [_success("sales_core_pipeline", 20)]}, observed_start=False)

    stage = _compliance(client, SlaDeclarations({"sales_core": sla}, {}))

    assert (stage.products[0].state, stage.products[0].cause) == (SlaState.UNKNOWN, "schedule_unobserved")


def test_a_product_with_no_schedule_is_judged_by_its_bounds_as_it_is_run_by_hand() -> None:
    client = FakeDagster({"sales_core_pipeline": [_success("sales_core_pipeline", 2)]}, scheduled=False)

    stage = _compliance(client, SlaDeclarations({"sales_core": SLAS["sales_core"]}, {}))

    assert (stage.products[0].state, stage.products[0].cause) == (SlaState.COMPLIANT, "within_bounds")


def _scored(manifest_run: str, *, latest_run: str) -> float | None:
    manifest = _manifest(QualityOutcome.PASSED, QualityOutcome.ERROR)
    evidence = QualityEvidence(None, manifest_run, manifest)
    runs = [replace_run(_success("sales_core_pipeline", 2), latest_run)]
    pipeline = PipelineEvaluation("sales_core_pipeline", runs, None, None, [], evidence)
    return _score_of(pipeline, runs[0])


def replace_run(run: DagsterRun, run_id: str) -> DagsterRun:
    return DagsterRun(run_id, run.job_name, run.status, run.created_at, run.started_at, run.ended_at)


def test_a_quality_score_counts_only_when_it_is_the_run_that_supplies_the_freshness() -> None:
    # Overlapping runs can finish out of creation order, so the manifest's run may not be the latest completion.
    assert _scored("run-b", latest_run="run-b") == 50.0
    assert _scored("run-a", latest_run="run-b") is None


@pytest.mark.parametrize("hour", range(24))
def test_the_demo_order_revenue_sla_is_compliant_at_any_hour_for_a_run_made_ninety_minutes_before(hour: int) -> None:
    """The e2e runs the product by hand and reads its SLA a while later, whatever the hour the workflow starts."""
    now = datetime(2026, 11, 28, hour, 10, tzinfo=UTC)
    sla = parse_sla(
        {
            "tier": "GOLD",
            "freshness": {"maximumAge": "PT27H", "readyBy": "06:00", "timezone": "Europe/Paris"},
            "availability": {"schedule": "0 2 * * *", "gracePeriod": "PT3H"},
        },
        where="p",
    )
    ended = (now - timedelta(minutes=90)).timestamp()
    run = DagsterRun("order_revenue-run", "order_revenue_pipeline", "SUCCESS", ended - 120, ended - 119, ended)
    client = FakeDagster({"order_revenue_pipeline": [run]}, scheduled=False)

    stage = read_stage_compliance(client, "dev", now, SlaDeclarations({"order_revenue": sla}, {}))

    assert (stage.products[0].state, stage.products[0].cause) == (SlaState.COMPLIANT, "within_bounds")


def test_a_success_with_no_end_time_is_not_evidence() -> None:
    unended = DagsterRun("open", "sales_core_pipeline", "SUCCESS", _hours_ago(1), _hours_ago(1), None)
    client = FakeDagster({"sales_core_pipeline": [unended, _success("sales_core_pipeline", 30)]})

    stage = _compliance(client, SlaDeclarations({"sales_core": SLAS["sales_core"]}, {}))

    assert (stage.products[0].state, stage.products[0].cause) == (SlaState.BREACHED, "max_age_exceeded")


def test_overlapping_runs_are_dated_by_the_one_that_completed_last() -> None:
    # Created later and finished first: the data is as fresh as the older run, which finished after it.
    slow = DagsterRun("slow", "sales_core_pipeline", "SUCCESS", _hours_ago(40), _hours_ago(40), _hours_ago(2))
    quick = DagsterRun("quick", "sales_core_pipeline", "SUCCESS", _hours_ago(35), _hours_ago(35), _hours_ago(30))
    client = FakeDagster({"sales_core_pipeline": [quick, slow]})

    stage = _compliance(client, SlaDeclarations({"sales_core": SLAS["sales_core"]}, {}))

    assert (stage.products[0].state, stage.products[0].age) == (SlaState.COMPLIANT, timedelta(hours=2))
