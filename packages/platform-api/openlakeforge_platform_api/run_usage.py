"""One run's peak memory and CPU per part, beside each part's request and limit (ADR 0024, decision 4).

The one read that reaches Prometheus outside the catalog: a fixed set of four queries (`openlakeforge_core.run_usage`),
parameterised only by the stage and the run ID Dagster returned for this stage, answering peaks per part and no series.
A run absent from the stage's Dagster is a 404 before anything is asked of Prometheus. Peaks come from samples every
30 s, so a short spike can be missed. A value the backend does not hold is null, never 0.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import UTC, datetime
from typing import Literal, get_args

from fastapi import Request
from openlakeforge_core.run_usage import DBT_OP_SUFFIX, usage_queries
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.prometheus import PrometheusSeries

from openlakeforge_platform_api import metrics_routes, reads
from openlakeforge_platform_api.metrics_routes import ReadDeadlineError, _backend, bounded, unavailable_reason
from openlakeforge_platform_api.models import IntegrationStatus, MetricState, RunPartUsage, RunUsage
from openlakeforge_platform_api.settings import Settings

log = logging.getLogger(__name__)

# Either side of the run: a pod is sampled up to 30 s after it starts and its last sample can trail its end.
MARGIN_SECONDS = 60
FLOE_CONTAINER = "floe-runner"
Part = Literal["run", "floe", "dbt"]


def _part(series: PrometheusSeries) -> Part:
    if series.labels.get("container") == FLOE_CONTAINER:
        return "floe"
    # Off Trino every step has its own pod labelled `dagster/op`; only the dbt Gold step takes the `dbt` size, and the
    # run pod and the other step pods (Bronze, Silver) take the `run` size.
    return "dbt" if series.labels.get("label_dagster_op", "").endswith(DBT_OP_SUFFIX) else "run"


def _value(series: PrometheusSeries | None) -> float | None:
    return series.samples[0][1] if series is not None and series.samples else None


def _largest(found: list[PrometheusSeries]) -> dict[Part, PrometheusSeries]:
    """Per part, the container with the highest peak: of one pod, as a size applies to each Floe pod."""
    largest: dict[Part, PrometheusSeries] = {}
    for item in found:
        value = _value(item)
        part = _part(item)
        if value is not None and (part not in largest or value > (_value(largest[part]) or 0)):
            largest[part] = item
    return largest


def _size(found: list[PrometheusSeries], container: PrometheusSeries | None, resource: str) -> float | None:
    """The request or limit of that pod's container, or null: none set, or not in the backend."""
    if container is None:
        return None
    for item in found:
        same = all(item.labels.get(name) == container.labels.get(name) for name in ("pod", "container"))
        if same and item.labels.get("resource") == resource:
            return _value(item)
    return None


def _parts(found: dict[str, list[PrometheusSeries]]) -> dict[Part, RunPartUsage]:
    memory, cpu = _largest(found["memory_peak"]), _largest(found["cpu_peak"])
    requests, limits = found["requests"], found["limits"]
    parts: dict[Part, RunPartUsage] = {}
    for part in get_args(Part):
        if part in memory or part in cpu:
            # A pod sampled once has a memory peak but no CPU rate: its CPU size is still known, from the container
            # that holds the part's other peak.
            for_memory, for_cpu = memory.get(part) or cpu.get(part), cpu.get(part) or memory.get(part)
            parts[part] = RunPartUsage(
                memory_peak_bytes=_value(memory.get(part)),
                memory_request_bytes=_size(requests, for_memory, "memory"),
                memory_limit_bytes=_size(limits, for_memory, "memory"),
                cpu_peak_cores=_value(cpu.get(part)),
                cpu_request_cores=_size(requests, for_cpu, "cpu"),
                cpu_limit_cores=_size(limits, for_cpu, "cpu"),
            )
    return parts


def get_run_usage(request: Request, stage: str, run_id: str) -> RunUsage:
    """Peak memory and CPU per part of one run. Blocks on Dagster and Prometheus, so it runs on a worker thread."""
    settings: Settings = request.app.state.settings
    run = reads.get_run(request, stage, run_id)
    now = datetime.now(UTC)

    def answer(state: MetricState, reason: str, parts: dict[Part, RunPartUsage] | None = None) -> RunUsage:
        return RunUsage(
            stage=stage,
            run_id=run.run_id,
            job=run.job_name,
            state=state,
            reason=reason,
            observed_at=now,
            parts=parts or {},
        )

    client = _backend(settings)
    if isinstance(client, IntegrationStatus):
        return answer(client.status, client.reason)
    begins = (run.started_at if run.started_at is not None else run.created_at) - MARGIN_SECONDS
    if begins < now.timestamp() - settings.metrics_retention_days * 86400:
        days = settings.metrics_retention_days
        return answer("unavailable", f"the run is older than the metrics retention of {days} days")
    at = min((run.ended_at if run.ended_at is not None else now.timestamp()) + MARGIN_SECONDS, now.timestamp())
    queries = usage_queries(stage, run.run_id, max(math.ceil(at - begins), MARGIN_SECONDS))

    deadline = metrics_routes.READ_DEADLINE_SECONDS
    expires = time.monotonic() + deadline

    def read() -> dict[str, list[PrometheusSeries]]:
        found = {}
        for name, text in queries.items():
            # bounded() cannot stop a read that has started: past the deadline, free the shared worker.
            if time.monotonic() >= expires:
                raise ReadDeadlineError(f"the metrics backend did not answer within {deadline:g} s")
            found[name] = client.query(text, time=at)
        return found

    try:
        found = bounded(read)
    except ServiceClientError as exc:
        log.warning("usage of run %s in stage %s could not be read: %s", run.run_id, stage, exc)
        return answer("unavailable", unavailable_reason(exc))
    parts = _parts(found)
    if not parts:
        return answer(
            "unavailable",
            "the metrics backend holds no samples for this run; one shorter than the 30 s scrape interval may not "
            "have been sampled",
        )
    return answer("available", "read from the metrics backend; peaks come from samples every 30 s", parts)
