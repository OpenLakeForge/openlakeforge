"""An OOMKilled Floe Job or step pod fails its step with the `jobs.yml` setting to raise."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Any, cast

import pytest

pytest.importorskip("dagster")
pytest.importorskip("dagster_k8s")
pytest.importorskip("floe_dagster")

from dagster import DagsterInstance, Failure, execute_job, job, op, reconstructable
from dagster._core.executor.step_delegating import step_delegating_executor
from dagster_k8s import k8s_job_executor
from floe_dagster.manifest import ManifestRunnerDefinition
from floe_dagster.runner import Runner, RunRequest, RunResult, drain
from kubernetes import client as k8s
from openlakeforge_runtime.oom_hint import OomHintRunner, with_oom_hint

JOB = "order_revenue_pipeline"
DBT_OP = "order_revenue_dbt_gold_assets"
BRONZE_OP = "crm_bronze_resources"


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

    def stream_floe_entities(self, request: RunRequest) -> Generator[dict[str, Any], None, RunResult]:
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
    request = RunRequest(
        config_uri="floe.yml",
        run_id=None,
        entities=["orders"],
        execution=cast(Any, None),  # the hint does not read it
        runner_definition=definition,
        domain="sales",
        dagster_job_name=job,
    )
    return OomHintRunner(_Floe(result), "prod").stream_floe_entities(request)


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


@op(name=DBT_OP)
def _dbt() -> None: ...


@op(name=BRONZE_OP)
def _bronze() -> None: ...


_EXECUTOR = {
    "job_image": "example/project-code:test",
    "step_k8s_config": {"container_config": {"resources": {"limits": {"memory": "4096Mi"}}}},
    "per_step_k8s_config": {DBT_OP: {"container_config": {"resources": {"limits": {"memory": "16384Mi"}}}}},
}


_RUN_LAUNCHER = {
    "module": "dagster_k8s",
    "class": "K8sRunLauncher",
    "config": {
        "service_account_name": "dagster",
        "job_namespace": "olf-prod",
        "instance_config_map": "dagster-instance",
        "dagster_home": "/opt/dagster/dagster_home",
        "load_incluster_config": False,
    },
}


@job(name=JOB, executor_def=with_oom_hint(k8s_job_executor.configured(_EXECUTOR), stage="prod", dbt_op_name=DBT_OP))
def _pipeline() -> None:
    _dbt()
    _bronze()


class _Cluster:
    """The Kubernetes API the executor calls: each Job it creates fails, its pod terminated for `reason`."""

    def __init__(self, reason: str | None) -> None:
        self.reason = reason
        self.jobs: dict[str, k8s.V1Job] = {}

    def create_namespaced_job(self, *, body: k8s.V1Job, **_kwargs: Any) -> None:
        self.jobs[body.metadata.name] = body

    def read_namespaced_job_status(self, _name: str, **_kwargs: Any) -> k8s.V1Job:
        return k8s.V1Job(status=k8s.V1JobStatus(failed=1))

    def list_namespaced_pod(self, *, label_selector: str, **_kwargs: Any) -> k8s.V1PodList:
        if self.reason is None:
            raise k8s.ApiException(status=403, reason="Forbidden")
        spec = self.jobs[label_selector.removeprefix("job-name=")].spec.template.spec
        status = k8s.V1ContainerStatus(
            name=spec.containers[0].name,
            image="project-code",
            image_id="",
            ready=False,
            restart_count=0,
            state=k8s.V1ContainerState(
                terminated=k8s.V1ContainerStateTerminated(exit_code=137, reason=self.reason),
            ),
        )
        return k8s.V1PodList(items=[k8s.V1Pod(spec=spec, status=k8s.V1PodStatus(container_statuses=[status]))])


def _failures(reason: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Each step's failure message, from a run whose step pods all end with `reason`."""
    cluster = _Cluster(reason)
    monkeypatch.setattr("kubernetes.config.load_kube_config", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("kubernetes.client.BatchV1Api", lambda **_kwargs: cluster)
    monkeypatch.setattr("kubernetes.client.CoreV1Api", lambda **_kwargs: cluster)
    # Dagster checks a step's health every 20 s: a clock that gains a minute per reading makes each loop due.
    monkeypatch.setenv("DAGSTER_STEP_DELEGATING_EXECUTOR_SLEEP_SECONDS", "0.01")
    ticks = (datetime.now(UTC) + timedelta(minutes=minute) for minute in count())
    monkeypatch.setattr(step_delegating_executor, "get_current_datetime", lambda: next(ticks))
    with (
        DagsterInstance.local_temp(str(tmp_path), overrides={"run_launcher": _RUN_LAUNCHER}) as instance,
        execute_job(reconstructable(_pipeline), instance) as run,
    ):
        return {
            event.step_key: event.step_failure_data.error.message
            for event in run.all_events
            if event.is_step_failure and event.step_key
        }


def test_an_oomkilled_step_pod_fails_its_step_with_the_part_that_sizes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures = _failures("OOMKilled", tmp_path, monkeypatch)

    assert set(failures) == {DBT_OP, BRONZE_OP}
    assert failures[DBT_OP].endswith(
        "out of memory: the dbt step of order_revenue_pipeline on prod was OOMKilled at its 16384Mi limit. "
        "Raise pipelines.order_revenue_pipeline.stages.prod.dbt.memory_limit_mb in lakehouse_code/jobs.yml."
    )
    # Outside the dbt step, a step does a run pod's work at the run pod's size.
    assert failures[BRONZE_OP].endswith(
        "out of memory: the run pod of order_revenue_pipeline on prod was OOMKilled at its 4096Mi limit. "
        "Raise pipelines.order_revenue_pipeline.stages.prod.run.memory_limit_mb in lakehouse_code/jobs.yml."
    )


@pytest.mark.parametrize("reason", ["Error", None], ids=["another kill", "pod unreadable"])
def test_a_step_pod_that_failed_otherwise_keeps_dagsters_reason(
    reason: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures = _failures(reason, tmp_path, monkeypatch)

    assert set(failures) == {DBT_OP, BRONZE_OP}
    assert all("Discovered failed Kubernetes job" in message for message in failures.values())
