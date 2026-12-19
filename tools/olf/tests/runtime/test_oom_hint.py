"""An OOMKilled Floe Job or step pod fails its step with the `jobs.yml` setting to raise."""

from __future__ import annotations

from collections.abc import Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest

pytest.importorskip("dagster")
pytest.importorskip("dagster_k8s")
pytest.importorskip("floe_dagster")

from dagster import DagsterInstance, Failure
from dagster._core.executor.step_delegating import CheckStepHealthResult
from dagster_k8s import k8s_job_executor
from dagster_k8s.client import DagsterKubernetesClient
from dagster_k8s.executor import K8sStepHandler
from floe_dagster.manifest import ManifestRunnerDefinition
from floe_dagster.runner import Runner, RunResult, drain
from kubernetes import client as k8s
from openlakeforge_runtime.oom_hint import OomHintRunner, OomHintStepHandler, with_oom_hint

JOB = "order_revenue_pipeline"
DBT_OP = "order_revenue_dbt_gold_assets"


# The fields without a default that the hint does not read.
_UNSET = (
    "image",
    "namespace",
    "service_account",
    "env",
    "command",
    "args",
    "timeout_seconds",
    "ttl_seconds_after_finished",
    "poll_interval_seconds",
    "secrets",
)


class _Floe(Runner):
    def __init__(self, result: RunResult) -> None:
        self.result = result

    def stream_floe_entities(self, *args: Any, **kwargs: Any) -> Generator[dict[str, Any], None, RunResult]:
        yield {"event": "entity_finished"}
        return self.result


def _stream(reason: str | None, exit_code: int, job: str = JOB) -> Generator[dict[str, Any], None, RunResult]:
    result = RunResult(stdout="", stderr="", exit_code=exit_code, failure_reason=reason)
    definition = ManifestRunnerDefinition(
        runner_type="kubernetes_job",
        **dict.fromkeys(_UNSET),
        resources={"memory_limit_mb": 6144},
        job_resources={JOB: {"memory_limit_mb": 24576}},
    )
    return OomHintRunner(_Floe(result), "prod").stream_floe_entities(
        runner_definition=definition, dagster_job_name=job, domain="sales"
    )


def test_an_oomkilled_floe_job_names_the_setting_and_the_limit_it_ran_with() -> None:
    stream = _stream("OOMKilled (exit_code=137)", 137)

    assert next(stream) == {"event": "entity_finished"}  # what Floe finished before the kill is still reported
    with pytest.raises(Failure) as failure:
        next(stream)

    assert failure.value.description == (
        "out of memory: the Floe Job of order_revenue_pipeline on prod was OOMKilled at its 24576Mi limit. "
        "Raise pipelines.order_revenue_pipeline.stages.prod.floe.memory_limit_mb in lakehouse_code/jobs.yml."
    )


def test_a_run_outside_the_projects_jobs_is_not_told_to_edit_jobs_yml() -> None:
    with pytest.raises(Failure, match=r"6144Mi limit\. jobs\.yml sizes only the project's jobs"):
        drain(_stream("OOMKilled (exit_code=137)", 137, job="__ASSET_JOB"))


@pytest.mark.parametrize(("reason", "exit_code"), [(None, 0), ("Error (exit_code=137)", 137)])
def test_any_other_end_of_a_floe_job_is_left_to_dagster_floe(reason: str | None, exit_code: int) -> None:
    assert drain(_stream(reason, exit_code)).failure_reason == reason


def _pod(reason: str) -> k8s.V1Pod:
    terminated = k8s.V1ContainerStateTerminated(exit_code=137, reason=reason)
    status = k8s.V1ContainerStatus(
        name="dagster",
        image="project-code",
        image_id="",
        ready=False,
        restart_count=0,
        state=k8s.V1ContainerState(terminated=terminated),
    )
    resources = k8s.V1ResourceRequirements(limits={"memory": "16384Mi"})
    container = k8s.V1Container(name="dagster", resources=resources)
    return k8s.V1Pod(spec=k8s.V1PodSpec(containers=[container]), status=k8s.V1PodStatus(container_statuses=[status]))


def _handler(step: str, pods: Any, *, healthy: bool = False) -> OomHintStepHandler:
    # Autospec of the pinned dagster-k8s: an upgrade that renames what the hint reads fails here.
    inner = create_autospec(K8sStepHandler, instance=True)
    inner.check_step_health.return_value = (
        CheckStepHealthResult.healthy() if healthy else CheckStepHealthResult.unhealthy(reason="failed Kubernetes job")
    )
    inner._get_step_key.return_value = step
    inner._get_k8s_step_job_name.return_value = "dagster-step-1"
    inner._get_container_context.return_value = SimpleNamespace(namespace="olf-prod")
    inner._api_client = create_autospec(DagsterKubernetesClient, instance=True)
    inner._api_client.get_pods_in_job.side_effect = pods if isinstance(pods, Exception) else [pods]
    return OomHintStepHandler(inner, "prod", DBT_OP)


_CONTEXT: Any = SimpleNamespace(dagster_run=SimpleNamespace(job_name=JOB))


@pytest.mark.parametrize(("step", "part"), [(DBT_OP, "dbt"), ("crm_bronze_resources", "run")])
def test_an_oomkilled_step_pod_names_the_part_that_sizes_it(step: str, part: str) -> None:
    health = _handler(step, [_pod("OOMKilled")]).check_step_health(_CONTEXT)

    assert not health.is_healthy
    assert "OOMKilled at its 16384Mi limit" in health.unhealthy_reason
    assert f"pipelines.{JOB}.stages.prod.{part}.memory_limit_mb" in health.unhealthy_reason


@pytest.mark.parametrize("pods", [[_pod("Error")], [], RuntimeError("forbidden")])
def test_a_step_that_failed_otherwise_keeps_dagsters_reason(pods: Any) -> None:
    assert _handler(DBT_OP, pods).check_step_health(_CONTEXT).unhealthy_reason == "failed Kubernetes job"


def test_a_healthy_step_reads_no_pod() -> None:
    handler = _handler(DBT_OP, [], healthy=True)

    assert handler.check_step_health(_CONTEXT).is_healthy
    handler._handler._api_client.get_pods_in_job.assert_not_called()


def test_the_hint_wraps_the_step_handler_of_the_real_kubernetes_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("kubernetes.config.load_incluster_config", lambda: None)
    definition = with_oom_hint(
        k8s_job_executor.configured({"max_concurrent": 1, "job_namespace": "olf-prod"}),
        stage="prod",
        dbt_op_name=DBT_OP,
    )
    config = definition.config_schema.resolve_config({}).value["config"]

    with DagsterInstance.ephemeral() as instance:
        executor = definition.executor_creation_fn(SimpleNamespace(instance=instance, executor_config=config))

    assert definition.name == "k8s"
    assert isinstance(executor._step_handler, OomHintStepHandler)
    assert isinstance(executor._step_handler._handler, K8sStepHandler)
