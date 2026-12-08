from __future__ import annotations

from pathlib import Path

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


def test_a_refusing_destroy_hook_stops_before_anything_is_destroyed(tmp_path: Path) -> None:
    class Refusing(FakeCloudBackend):
        def before_platform_destroy(self, *args: object, **kwargs: object) -> None:
            raise DeploymentPreconditionError("bucket holds objects")

    runner = RecordingRunner(_ok())

    with pytest.raises(DeploymentPreconditionError):
        teardown.platform_down(_config(tmp_path), _toolkit(runner), Refusing(scope="ovhcloud"), _FACTS, env={})

    assert runner.calls == []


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
