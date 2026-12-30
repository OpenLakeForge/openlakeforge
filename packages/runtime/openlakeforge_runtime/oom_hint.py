"""Make a step say which `jobs.yml` setting to raise when the Kubernetes pod it waits for is OOMKilled (#1944).

dagster-floe leaves the pod's termination reason out of the failure it raises, and Dagster's Kubernetes executor reports
only a failed Job. Both know the pod, so the hint is added there. The run pod's own OOM has no process left to report
it: Dagster's run monitoring does, and the readers of that message (olf, the platform API) add the hint.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Generator, Iterator
from typing import Any

from dagster import DagsterEvent, ExecutorDefinition, Failure, get_dagster_logger
from dagster._core.executor.step_delegating import CheckStepHealthResult, StepHandler, StepHandlerContext
from floe_dagster.k8s_job_spec import sized_for
from floe_dagster.runner import Runner, RunRequest, RunResult
from openlakeforge_core.job_profiles import OOM_KILLED, out_of_memory_hint

_log = logging.getLogger(__name__)


class OomHintRunner(Runner):
    """`runner`, failing the step with the hint when the domain's Floe Job is OOMKilled."""

    def __init__(self, runner: Runner, stage: str) -> None:
        self._runner = runner
        self._stage = stage

    def run_floe_entity(self, request: RunRequest, log: Callable[[str], None] | None = None) -> RunResult:
        return self._runner.run_floe_entity(request, log)

    def run_floe_entities(self, request: RunRequest) -> RunResult:
        return self._runner.run_floe_entities(request)

    def stream_floe_entities(self, request: RunRequest) -> Generator[dict[str, Any], None, RunResult]:
        result = yield from self._runner.stream_floe_entities(request)
        if OOM_KILLED not in (result.failure_reason or ""):
            return result
        # Raised here, dagster-floe no longer logs the Job's output, which says how far it got.
        if result.stdout.strip():
            get_dagster_logger().info(result.stdout)
        job = request.dagster_job_name or ""
        resources = sized_for(request.runner_definition, job, request.domain).resources or {}
        limit = resources.get("memory_limit_mb")
        hint = out_of_memory_hint(job, "floe", stage=self._stage, limit=f"{limit}Mi" if limit else None)
        raise Failure(description=hint, metadata={"failure_reason": result.failure_reason or ""})


class OomHintStepHandler(StepHandler):
    """dagster-k8s's step handler, giving a step whose pod was OOMKilled the hint as its failure."""

    def __init__(self, handler: Any, stage: str, dbt_op_name: str) -> None:
        super().__init__()
        self._handler = handler
        self._stage = stage
        self._dbt_op_name = dbt_op_name

    @property
    def name(self) -> str:
        return self._handler.name

    def launch_step(self, step_handler_context: StepHandlerContext) -> Iterator[DagsterEvent]:
        return self._handler.launch_step(step_handler_context)

    def terminate_step(self, step_handler_context: StepHandlerContext) -> Iterator[DagsterEvent]:
        return self._handler.terminate_step(step_handler_context)

    def check_step_health(self, step_handler_context: StepHandlerContext) -> CheckStepHealthResult:
        health = self._handler.check_step_health(step_handler_context)
        if health.is_healthy:
            return health
        try:
            hint = self._hint(step_handler_context)
        except Exception:
            # The step has failed either way: not reading its pod must not replace that.
            _log.warning("could not read the pod of a failed step", exc_info=True)
            return health
        return CheckStepHealthResult.unhealthy(reason=hint) if hint else health

    def _hint(self, context: StepHandlerContext) -> str | None:
        handler = self._handler
        pods = handler._api_client.get_pods_in_job(
            handler._get_k8s_step_job_name(context), handler._get_container_context(context).namespace
        )
        for pod in pods:
            for status in pod.status.container_statuses or []:
                terminated = status.state and status.state.terminated
                if terminated and terminated.reason == OOM_KILLED:
                    container = next(c for c in pod.spec.containers if c.name == status.name)
                    limits = (container.resources and container.resources.limits) or {}
                    return out_of_memory_hint(
                        context.dagster_run.job_name,
                        "dbt" if handler._get_step_key(context) == self._dbt_op_name else "run",
                        stage=self._stage,
                        limit=limits.get("memory"),
                    )
        return None


def with_oom_hint(executor: ExecutorDefinition, *, stage: str, dbt_op_name: str) -> ExecutorDefinition:
    """`executor`, a `k8s_job_executor`, with `OomHintStepHandler` around its step handler."""

    def create(init_context: Any) -> Any:
        built = executor.executor_creation_fn(init_context)
        built._step_handler = OomHintStepHandler(built._step_handler, stage, dbt_op_name)
        return built

    return ExecutorDefinition(
        name=executor.name,
        config_schema=executor.config_schema,
        requirements=executor._requirements_fn,
        executor_creation_fn=create,
        description=executor.description,
    )
