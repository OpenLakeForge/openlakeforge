"""The SLA signals of a stage for the evaluator (#921): one per product that declares an `sla`.

The declarations come from the revision the stage is running, as the alert policy does (`policy.py`); the judgement
is `read_stage_compliance`'s, over the pipelines the evaluator has already read, so Dagster is read once. A stage whose
declarations cannot be read sends no SLA signal at all: an open `sla_breach` is held, never resolved, and none opens.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta

from openlakeforge_core.health import HealthState, Scope, Signal, sla_signal
from openlakeforge_core.sla_compliance import SlaState

from openlakeforge_platform_api import declared_source
from openlakeforge_platform_api.alerting.store import AlertStore
from openlakeforge_platform_api.declared_source import DeclaredUnavailable
from openlakeforge_platform_api.models import IntegrationStatus
from openlakeforge_platform_api.pipeline_health import PipelineEvaluation
from openlakeforge_platform_api.sla_compliance import SlaDeclarations, compliance_of, declarations_of

log = logging.getLogger(__name__)

_HEALTH = {
    SlaState.COMPLIANT: HealthState.HEALTHY,
    SlaState.BREACHED: HealthState.CRITICAL,
    SlaState.UNKNOWN: HealthState.UNKNOWN,
    # A stopped schedule suspends the deadline: it closes an open breach without a notification.
    SlaState.NOT_APPLICABLE: HealthState.DISABLED,
}


# The reason of a signal about a product that declares no `sla`; it opens and resolves nothing by itself.
_NO_SLA = "no_sla_declared"


def read_declarations(store: AlertStore, stage: str) -> SlaDeclarations | None:
    """The SLAs the stage's activated revision declares, or None when nothing is activated or it cannot be read."""
    try:
        active = declared_source.active_activation(store.client, store.bucket, stage)
        if active is None:
            return None
        activation, revision = active
        return declarations_of(declared_source.load_declared(store.client, store.bucket, stage, activation, revision))
    except DeclaredUnavailable as error:
        log.warning("stage %s: its declared SLAs could not be read, so none is evaluated: %s", stage, error)
        return None
    except Exception as error:  # noqa: BLE001 - one stage's unreadable revision must not stop the evaluation
        log.warning(
            "stage %s: its declared SLAs could not be read (unexpected %s), so none is evaluated: %s",
            stage,
            type(error).__name__,
            error,
        )
        return None


def sla_signals(
    stage: str,
    dagster: IntegrationStatus,
    pipelines: Sequence[PipelineEvaluation],
    declarations: SlaDeclarations | None,
    now: datetime,
    max_age: timedelta,
) -> list[Signal]:
    """One signal per product that has a Dagster job, under that job's scope.

    The scope is the job's, like every pipeline signal: a policy rule resolves by job, and an incident is held or
    resolved with the product's other conditions. A product with no job has no scope to attach an incident to; it
    reads `unknown` in the route and sends nothing here.

    A product whose `sla` the revision no longer declares is `disabled`, which closes the `sla_breach` it left open
    without a notification: its declaration was read, so it is not a read that said nothing. Declarations that could
    not be read (`None`) send nothing at all.
    """
    if declarations is None:
        return []
    jobs = {pipeline.product: pipeline.job for pipeline in pipelines if pipeline.product}
    signals = [
        sla_signal(Scope(stage=stage, product=job), HealthState.DISABLED, _NO_SLA, now=now, max_age=max_age)
        for product, job in sorted(jobs.items())
        if product not in declarations.slas
    ]
    for entry in compliance_of(dagster, pipelines, stage, now, declarations).products:
        job = jobs.get(entry.product)
        if job is None:
            continue
        state = _HEALTH[entry.state]
        # One line per product, the evidence the live run asserts on; the cause is the evaluator's closed vocabulary.
        log.info("sla signal: stage=%s product=%s state=%s reason=%s", stage, entry.product, state.value, entry.cause)
        signals.append(sla_signal(Scope(stage=stage, product=job), state, entry.cause, now=now, max_age=max_age))
    return signals
