"""The observed SLA compliance of a stage's products (#921), and the `observed` section of a product's context (#922).

Declared SLAs and the product dependencies come from the stage's activated project revision, exactly as the governed
context reads do (`context_reads._declared`); what was observed comes from Dagster and the quality manifests through
`read_stage_compliance`. A section that cannot be read says why instead of reading as compliant: an unreadable Dagster
is `unknown`, a stage with none is `capability_unavailable`. The answer is a state, a cause, times and percentages: no
run id, job name, check name or evidence pointer, so it can be read at the context routes' floor.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import Request
from openlakeforge_core.sla_compliance import SlaCompliance
from pydantic import BaseModel

from openlakeforge_platform_api.context_models import Section
from openlakeforge_platform_api.context_reads import _declared
from openlakeforge_platform_api.declared_source import DeclaredProject
from openlakeforge_platform_api.reads import _dagster
from openlakeforge_platform_api.sla_compliance import SlaDeclarations, StageCompliance, read_stage_compliance

SlaStateName = Literal["compliant", "breached", "unknown", "not_applicable"]


class SlaStatus(BaseModel):
    state: SlaStateName
    # A stable cause (`max_age_exceeded`, `schedule_stopped`, ...) or `upstream:<product>` when another product's run
    # is the reason.
    cause: str
    evaluated_at: datetime
    # When the data the product serves was produced, counting the products it reads, and which of them limits it.
    data_as_of: datetime | None = None
    limited_by: str | None = None
    age_seconds: int | None = None
    maximum_age_seconds: int | None = None
    quality_score: float | None = None
    minimum_quality_score: float | None = None


class ObservedSla(Section):
    """The `observed` section of a product that declares an SLA: `state` says whether it could be read."""

    sla: SlaStatus | None = None


class ProductSla(ObservedSla):
    product: str


class StageSla(BaseModel):
    stage: str
    evaluated_at: datetime
    # Whether the stage's declarations and Dagster could be read at all, apart from what each product's state says.
    observed: Section
    products: list[ProductSla]


def status_of(entry: SlaCompliance) -> SlaStatus:
    # model_validate: the core enum's values are the model's literals, which pydantic checks and mypy cannot.
    return SlaStatus.model_validate(
        {
            "state": entry.state.value,
            "cause": entry.cause,
            "evaluated_at": entry.evaluated_at,
            "data_as_of": entry.data_as_of,
            "limited_by": entry.limited_by,
            "age_seconds": None if entry.age is None else int(entry.age.total_seconds()),
            "maximum_age_seconds": None if entry.maximum_age is None else int(entry.maximum_age.total_seconds()),
            # Judged at full precision; rounded here, to show it.
            "quality_score": None if entry.quality_score is None else round(entry.quality_score, 2),
            "minimum_quality_score": entry.minimum_quality_score,
        }
    )


def observed_sla(stage: StageCompliance, product: str) -> ObservedSla:
    """The `observed` section of `product`, for a product-context read to place as it is.

    A product that declares no SLA is read fine and has nothing to observe against, so it answers `ok` with no status.
    """
    entry = stage.of(product)
    if stage.dagster.status == "disabled":
        return ObservedSla(state="capability_unavailable", reason=stage.dagster.reason)
    if entry is None:
        return ObservedSla(state="ok", reason="the product declares no sla")
    if stage.dagster.status != "available":
        # The product still answers `unknown`: the section says it is unknown because the source could not be read.
        return ObservedSla(state="unknown", reason=stage.dagster.reason, sla=status_of(entry))
    return ObservedSla(state="ok", as_of=entry.evaluated_at.isoformat(), sla=status_of(entry))


def declarations_of(project: DeclaredProject) -> SlaDeclarations:
    return SlaDeclarations(
        slas={product.id: product.sla for product in project.inventory.products if product.sla},
        producers=project.dependencies.producers_by_consumer,
    )


def get_stage_sla(request: Request, stage: str) -> StageSla:
    """Each product that declares an SLA, with whether the stage observed it within bounds, and why."""
    now = datetime.now(UTC)
    project, fields = _declared(request, stage)
    if project is None:
        return StageSla(
            stage=stage,
            evaluated_at=now,
            observed=Section(
                state=fields.get("state", "unknown"),
                reason=str(fields.get("reason", "the stage's declarations could not be read")),
            ),
            products=[],
        )
    configured = request.app.state.settings.dagster_graphql_urls.get(stage)
    compliance = read_stage_compliance(
        _dagster(request, stage) if configured else None,
        stage,
        now,
        declarations_of(project),
        request.app.state.quality_readers.get(stage),
    )
    products = [
        ProductSla(product=entry.product, **observed_sla(compliance, entry.product).model_dump())
        for entry in compliance.products
    ]
    if compliance.dagster.status == "disabled":
        return StageSla(
            stage=stage,
            evaluated_at=now,
            observed=Section(state="capability_unavailable", reason=compliance.dagster.reason),
            products=[],
        )
    if compliance.dagster.status != "available":
        # The products keep their `unknown` answers; the section says why they are.
        observed = Section(state="unknown", reason=compliance.dagster.reason)
    else:
        observed = Section(state="ok", as_of=now.isoformat())
    return StageSla(stage=stage, evaluated_at=now, observed=observed, products=products)
