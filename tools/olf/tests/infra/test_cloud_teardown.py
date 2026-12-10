from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _cloud_support import FakeCloudBackend
from _tooling_support import RecordingRunner

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud import teardown
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig

_TOOLS = ("terraform", "docker", "kind", "kubectl", "helm", "aws", "az")
_FACTS = FoundationFacts(
    cluster_name="eks-openlakeforge-poc",
    kube_context="eks-openlakeforge-poc",
    project_code_repository="123.dkr.ecr.eu-west-1.amazonaws.com/project-code",
    aws_region="eu-west-1",
)


def _config(tmp_path: Path) -> CloudDeploymentConfig:
    context = DeploymentContext.aws(repo_root=tmp_path)
    return CloudDeploymentConfig.from_environment({}, context=context)


def _toolkit(runner: RecordingRunner) -> Toolkit:
    from olf.common.tooling.docker import Docker
    from olf.common.tooling.helm import Helm
    from olf.common.tooling.kind import Kind
    from olf.common.tooling.kubectl import Kubectl
    from olf.common.tooling.terraform import Terraform

    resolver = PathExecutableResolver(overrides={tool: Path(tool) for tool in _TOOLS})
    return Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )


def _ok(stdout: str = "") -> CommandResult:
    return CommandResult(argv=(), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)


def test_platform_down_deletes_superset_job_destroys_and_deletes_namespace(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)

    teardown.platform_down(config, tools, backend, _FACTS, env={})

    assert "platform_destroy_variables" in backend.calls
    job_delete = next(c for c in runner.calls if "superset-init-db" in c.argv)
    assert "--wait=true" in job_delete.argv
    destroy_call = next(c for c in runner.calls if c.argv[0] == "terraform" and c.argv[2:3] == ["destroy"])
    assert "-var=namespace=olf-dev" in destroy_call.argv
    namespace_delete = next(
        c for c in runner.calls if c.argv[0] == "kubectl" and "delete" in c.argv and "namespace" in c.argv
    )
    assert "olf-dev" in namespace_delete.argv


def test_platform_down_runs_the_destroy_hook_before_terraform_destroy(tmp_path: Path) -> None:
    runner = RecordingRunner(_ok())
    destroyed_at_hook: list[bool] = []

    def destroyed() -> bool:
        return any(c.argv[0] == "terraform" and c.argv[2:3] == ["destroy"] for c in runner.calls)

    class Observing(FakeCloudBackend):
        def before_platform_destroy(self, *args: object, **kwargs: object) -> None:
            destroyed_at_hook.append(destroyed())

    teardown.platform_down(_config(tmp_path), _toolkit(runner), Observing(scope="scaleway"), _FACTS, env={})

    assert destroyed_at_hook == [False]
    assert destroyed()


class _Cluster(RecordingRunner):
    """Answers `kubectl get ... -o name` as a stack with writers on it would."""

    _LISTINGS = {
        "cronjob": "cronjob.batch/alert-evaluator\n",
        "deployment": "deployment.apps/platform-api\ndeployment.apps/trino\n",
        "daemonset": "daemonset.apps/log-collector\n",
    }

    def run(self, command: Any, **kwargs: Any) -> CommandResult:  # type: ignore[override]
        result = super().run(command, **kwargs)
        argv = self.calls[-1].argv
        if argv[0] == "kubectl" and "get" in argv:
            return _ok(self._LISTINGS.get(argv[argv.index("get") + 1], ""))
        return result


def _writer_calls(runner: RecordingRunner) -> list[list[str]]:
    return [c.argv for c in runner.calls if c.argv[0] == "kubectl" and ("patch" in c.argv or "wait" in c.argv)]


def test_an_s3_cloud_destroy_stops_the_bucket_writers_before_checking_the_buckets(tmp_path: Path) -> None:
    runner = _Cluster(_ok())
    stopped_at_hook: list[list[list[str]]] = []

    class Observing(FakeCloudBackend):
        def before_platform_destroy(self, *args: object, **kwargs: object) -> None:
            stopped_at_hook.append(_writer_calls(runner))

    teardown.platform_down(_config(tmp_path), _toolkit(runner), Observing(scope="ovhcloud"), _FACTS, env={})

    stopped = stopped_at_hook[0]
    suspend = '{"spec":{"suspend":true}}'
    scale = '{"spec":{"replicas":0}}'
    assert any("cronjob" in a and "alert-evaluator" in a and suspend in a for a in stopped)
    assert any("deployment" in a and "platform-api" in a and scale in a for a in stopped)
    # The shared namespace keeps its non-writers; a stage namespace is scaled down whole.
    assert not any("trino" in a and "olf-system" in a for a in stopped)
    assert any("trino" in a and "olf-dev" in a for a in stopped)
    assert any("daemonset" in a and "log-collector" in a for a in stopped)
    assert any("wait" in a and "--for=delete" in a and "app.kubernetes.io/name=log-collector" in a for a in stopped)
    destroy_index = next(i for i, c in enumerate(runner.calls) if c.argv[0] == "terraform" and "destroy" in c.argv)
    last_writer_index = max(i for i, c in enumerate(runner.calls) if c.argv in stopped)
    assert last_writer_index < destroy_index


def test_a_provider_off_the_s3_cloud_root_has_no_writers_stopped(tmp_path: Path) -> None:
    runner = _Cluster(_ok())

    teardown.platform_down(_config(tmp_path), _toolkit(runner), FakeCloudBackend(scope="aws"), _FACTS, env={})

    assert _writer_calls(runner) == []


def test_a_refusing_destroy_hook_stops_before_anything_is_destroyed(tmp_path: Path) -> None:
    class Refusing(FakeCloudBackend):
        def before_platform_destroy(self, *args: object, **kwargs: object) -> None:
            raise DeploymentPreconditionError("bucket holds objects")

    runner = _Cluster(_ok())

    with pytest.raises(DeploymentPreconditionError):
        teardown.platform_down(_config(tmp_path), _toolkit(runner), Refusing(scope="ovhcloud"), _FACTS, env={})

    assert _writer_calls(runner)
    assert not any(c.argv[0] == "terraform" for c in runner.calls)
    assert not any("delete" in c.argv for c in runner.calls)


def test_platform_down_uses_facts_kube_context_not_config_kube_context(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)

    teardown.platform_down(config, tools, backend, _FACTS, env={})

    assert all(c.argv[1:3] != ["--context", ""] for c in runner.calls if c.argv and c.argv[0] == "kubectl")
    context_calls = [c for c in runner.calls if c.argv[0] == "kubectl" and "--context" in c.argv]
    assert context_calls
    for call in context_calls:
        idx = call.argv.index("--context")
        assert call.argv[idx + 1] == _FACTS.kube_context


class _Holding(FakeCloudBackend):
    """A backend whose buckets hold data; records the order of what the teardown does with it."""

    def __init__(self, runner: RecordingRunner, **counts: int) -> None:
        super().__init__(scope="scaleway", bucket_counts=counts)
        self.runner = runner

    def before_platform_destroy(self, *args: object, empty_buckets: bool, **kwargs: object) -> dict[str, str]:
        self.calls.append(f"hook(empty_buckets={empty_buckets}, writers_stopped={bool(_writer_calls(self.runner))})")
        return {"empty_buckets_on_destroy": "true"}


def test_destroy_asks_with_the_counts_then_empties_then_destroys_with_the_variable(tmp_path: Path) -> None:
    runner = _Cluster(_ok())
    backend = _Holding(runner, bronze=1000, ops=284, silver=0)
    asked: list[str] = []

    def confirm(message: str) -> bool:
        backend.calls.append("confirm")
        asked.append(message)
        return True

    teardown.platform_down(_config(tmp_path), _toolkit(runner), backend, _FACTS, env={}, confirm_empty=confirm)

    assert asked == ["This permanently deletes 1,284 objects in 2 buckets (bronze, ops). Continue?"]
    # Counted and confirmed before any writer is stopped; the hook then runs with the writers gone.
    assert backend.calls[:3] == ["bucket_object_counts", "confirm", "hook(empty_buckets=True, writers_stopped=True)"]
    destroy = next(c for c in runner.calls if c.argv[0] == "terraform" and c.argv[2:3] == ["destroy"])
    assert "-var=empty_buckets_on_destroy=true" in destroy.argv
    # What a Job made outside Terraform goes once the destroy has removed the writers.
    assert backend.calls[-1] == "after_platform_destroy(empty_buckets=True)"


@pytest.mark.parametrize("answer", [None, False])
def test_destroy_changes_nothing_without_a_confirmation(tmp_path: Path, answer: bool | None) -> None:
    runner = _Cluster(_ok())
    backend = _Holding(runner, bronze=3)
    confirm = None if answer is None else (lambda message: answer)

    with pytest.raises(DeploymentPreconditionError, match=r"3 objects in 1 buckets \(bronze\)|cancelled") as raised:
        teardown.platform_down(_config(tmp_path), _toolkit(runner), backend, _FACTS, env={}, confirm_empty=confirm)

    if answer is None:
        assert "--empty-buckets" in str(raised.value)
    assert backend.calls == ["bucket_object_counts"]
    assert runner.calls == []


def test_destroy_does_not_ask_when_every_bucket_is_empty(tmp_path: Path) -> None:
    runner = _Cluster(_ok())
    backend = _Holding(runner, bronze=0, ops=0)

    teardown.platform_down(_config(tmp_path), _toolkit(runner), backend, _FACTS, env={}, confirm_empty=None)

    assert "hook(empty_buckets=False, writers_stopped=True)" in backend.calls
