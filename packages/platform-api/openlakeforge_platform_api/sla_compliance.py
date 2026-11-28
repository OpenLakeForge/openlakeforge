"""Observed SLA compliance of a stage's products, from the same Dagster and quality reads the pipeline health uses.

`openlakeforge_core.sla_compliance` judges; this module reads. It takes `read_stage_pipelines`, so the missed-schedule
and quality evidence of #23 is the evidence an SLA is judged by, and nothing is collected a second time. Takes a Dagster
client rather than a request so the alert evaluator and #922's reads can call it as the health routes do.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from openlakeforge_core.health import ScheduleState
from openlakeforge_core.quality import QualityManifest, QualityOutcome
from openlakeforge_core.sla import ProductSla, parse_duration
from openlakeforge_core.sla_compliance import (
    ProductEvidence,
    SlaCompliance,
    SlaState,
    SuccessfulRun,
    evaluate_compliance,
)
from openlakeforge_services.dagster import DagsterClient, DagsterRun

from openlakeforge_platform_api.declared_source import DeclaredProject
from openlakeforge_platform_api.models import IntegrationStatus
from openlakeforge_platform_api.pipeline_health import PipelineEvaluation, at, read_stage_pipelines
from openlakeforge_platform_api.quality_health import QualityReader
from openlakeforge_platform_api.schedules import latest_due

# Evidence of a successful run, as `pipeline_health` reads it: the newest runs of each job, not its whole history.
_UTC = "UTC"


@dataclass(frozen=True)
class SlaDeclarations:
    """What a stage's activated revision declares: each product's SLA and which products it reads."""

    slas: Mapping[str, ProductSla]
    producers: Mapping[str, tuple[str, ...]]


def declarations_of(project: DeclaredProject) -> SlaDeclarations:
    """The SLAs a stage's activated revision declares, and the products each product reads."""
    return SlaDeclarations(
        slas={product.id: product.sla for product in project.inventory.products if product.sla},
        producers=project.dependencies.producers_by_consumer,
    )


@dataclass(frozen=True)
class StageCompliance:
    stage: str
    evaluated_at: datetime
    # Whether Dagster, the source of every run time, could be read; an unreadable one leaves every product unknown.
    dagster: IntegrationStatus
    products: tuple[SlaCompliance, ...]

    def of(self, product: str) -> SlaCompliance | None:
        return next((entry for entry in self.products if entry.product == product), None)


def read_stage_compliance(
    client: DagsterClient | None,
    stage: str,
    now: datetime,
    declarations: SlaDeclarations,
    quality: QualityReader | None = None,
) -> StageCompliance:
    """The compliance of every product of `declarations` that declares an SLA, at `now`.

    A product with no job in Dagster, or any product while Dagster cannot be read, is `unknown`: an absent
    observation is never read as a pass.
    """
    dagster, pipelines = read_stage_pipelines(client, stage, now, quality)
    return compliance_of(dagster, pipelines, stage, now, declarations)


def compliance_of(
    dagster: IntegrationStatus,
    pipelines: Sequence[PipelineEvaluation],
    stage: str,
    now: datetime,
    declarations: SlaDeclarations,
) -> StageCompliance:
    """The same judgement over a stage's pipelines already read, so a caller that has them (the alert evaluator)
    does not read Dagster twice."""
    by_product = {pipeline.product: pipeline for pipeline in pipelines if pipeline.product}
    readable = dagster.status == "available"
    evidence = {
        product: (
            sla_evidence(by_product[product], sla, now)
            if readable and product in by_product
            else ProductEvidence(
                ScheduleState.RUNNING,
                problem="Dagster could not be read" if not readable else "no Dagster job reports this product",
            )
        )
        for product, sla in declarations.slas.items()
    }
    # A product that declares no SLA still limits the data of those reading it, so its runs are read too.
    for product in _read_through(declarations):
        if readable and product in by_product and product not in evidence:
            evidence[product] = _bare_evidence(by_product[product])
    judged = evaluate_compliance(stage, declarations.slas, evidence, declarations.producers, now=now)
    return StageCompliance(stage, now, dagster, tuple(judged[product] for product in sorted(judged)))


def _read_through(declarations: SlaDeclarations) -> Collection[str]:
    return {producer for producers in declarations.producers.values() for producer in producers}


def _state(pipeline: PipelineEvaluation) -> ScheduleState:
    if pipeline.schedule is None:
        return ScheduleState.ABSENT
    return ScheduleState.RUNNING if pipeline.schedule.status == "RUNNING" else ScheduleState.STOPPED


def _successes(pipeline: PipelineEvaluation) -> tuple[SuccessfulRun, ...]:
    return tuple(
        SuccessfulRun(
            at(run.started_at or run.created_at), at(run.ended_at or run.started_at or run.created_at)
        )
        for run in pipeline.runs
        if run.status == "SUCCESS"
    )


def _last_success(pipeline: PipelineEvaluation) -> DagsterRun | None:
    # The latest completion, not the newest-created: overlapping runs can finish out of creation order.
    done = [run for run in pipeline.runs if run.status == "SUCCESS"]
    return max(done, key=lambda run: run.ended_at or run.started_at or run.created_at, default=None)


def _completed(run: DagsterRun | None) -> datetime | None:
    return None if run is None else at(run.ended_at or run.started_at or run.created_at)


def _ran_since(pipeline: PipelineEvaluation, due: datetime) -> bool:
    return bool(pipeline.runs) and at(pipeline.runs[0].created_at) >= due


def _bare_evidence(pipeline: PipelineEvaluation) -> ProductEvidence:
    return ProductEvidence(
        _state(pipeline), last_success_at=_completed(_last_success(pipeline)), successes=_successes(pipeline)
    )


def sla_evidence(pipeline: PipelineEvaluation, sla: ProductSla, now: datetime) -> ProductEvidence:
    """The evidence `sla` is judged by: the product's runs, the due times its declaration owes, its quality score."""
    state = _state(pipeline)
    problem: str | None = None
    owed: datetime | None = None
    unobserved = False
    if sla.schedule:
        grace = parse_duration(sla.grace_period) if sla.grace_period else timedelta(0)
        due = latest_due(sla.schedule, sla.timezone or _UTC, now - (grace or timedelta(0)))
        if due is None:
            problem = f"the availability schedule {sla.schedule!r} could not be evaluated"
        else:
            schedule = pipeline.schedule
            started = schedule.started_at if schedule else None
            if started is not None:
                # An occurrence before the schedule was switched on was never expected.
                owed = due if due >= at(started) else None
            elif schedule is not None and schedule.last_tick_at is None and not _ran_since(pipeline, due):
                # Dagster stores no start time for a schedule that is on by default in code. With no tick either,
                # nothing shows it was on at the due time, so a missing run is not evidence (as in `pipeline_health`).
                unobserved = True
            else:
                owed = due
    floor = _ready_floor(sla, now) if sla.ready_by and sla.timezone else None
    latest = _last_success(pipeline)
    return ProductEvidence(
        state,
        last_success_at=_completed(latest),
        successes=_successes(pipeline),
        owed_due=owed,
        availability_unobserved=unobserved,
        ready_floor=floor,
        quality_score=_score_of(pipeline, latest),
        problem=problem,
    )


def _score_of(pipeline: PipelineEvaluation, latest: DagsterRun | None) -> float | None:
    """The quality score of the run that supplies the freshness: a score from another run is not about this data."""
    quality = pipeline.quality
    if quality is None or latest is None or quality.run_id != latest.run_id:
        return None
    return quality_score(quality.manifest)


def _ready_floor(sla: ProductSla, now: datetime) -> datetime | None:
    """The `readyBy` instant before the latest one at or before `now`, in UTC."""
    assert sla.ready_by and sla.timezone
    zone = ZoneInfo(sla.timezone)
    hour, minute = (int(part) for part in sla.ready_by.split(":"))
    local = now.astimezone(zone)
    latest = datetime.combine(local.date(), time(hour, minute), tzinfo=zone)
    if latest > local:
        latest = datetime.combine(local.date() - timedelta(days=1), time(hour, minute), tzinfo=zone)
    previous = datetime.combine(latest.date() - timedelta(days=1), time(hour, minute), tzinfo=zone)
    return previous.astimezone(UTC)


def quality_score(manifest: QualityManifest | None) -> float | None:
    """The percent of a complete manifest's checks that passed; None when it cannot say.

    A manifest the run has not finished writing, or one holding a check that did not run or reported nothing, says
    nothing about the data, so it gives no score: the SLA is then `unknown`, not a pass or a breach.
    """
    if manifest is None or not manifest.complete or not manifest.results:
        return None
    if any(result.outcome in (QualityOutcome.NOT_RUN, QualityOutcome.UNKNOWN) for result in manifest.results):
        return None
    passed = sum(result.outcome is QualityOutcome.PASSED for result in manifest.results)
    # Full precision: rounded, a score just under a declared minimum could read as meeting it. Round to show it.
    return 100 * passed / len(manifest.results)


__all__ = ["SlaDeclarations", "SlaState", "StageCompliance", "quality_score", "read_stage_compliance", "sla_evidence"]
