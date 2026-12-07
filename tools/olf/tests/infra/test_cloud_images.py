from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from _cloud_support import FakeCloudBackend
from _tooling_support import RecordingRunner

from olf.common.deployment.context import DeploymentContext
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.images import build_and_push_project_code_image, resolve_effective_images

_FACTS = FoundationFacts(
    cluster_name="eks-openlakeforge-poc",
    kube_context="eks-openlakeforge-poc",
    project_code_repository="123456789012.dkr.ecr.eu-west-1.amazonaws.com/openlakeforge/project-code",
    aws_region="eu-west-1",
)


def _config(tmp_path: Path, environ: dict | None = None) -> CloudDeploymentConfig:
    context = DeploymentContext.aws(repo_root=tmp_path)
    return CloudDeploymentConfig.from_environment(environ or {}, context=context)


def _toolkit(runner: RecordingRunner) -> Toolkit:
    from olf.common.tooling.docker import Docker
    from olf.common.tooling.helm import Helm
    from olf.common.tooling.kind import Kind
    from olf.common.tooling.kubectl import Kubectl
    from olf.common.tooling.terraform import Terraform

    resolver = PathExecutableResolver(
        overrides={t: Path(t) for t in ("terraform", "docker", "kind", "kubectl", "helm", "aws", "az")}
    )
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


@dataclass
class _RecordingBackend(FakeCloudBackend):
    login_repositories: list[str] = field(default_factory=list)

    def registry_login(self, tools, facts, *, repository, env):
        self.calls.append("registry_login")
        self.login_repositories.append(repository)


def test_resolve_effective_images_fills_empty_repositories_from_facts(tmp_path: Path) -> None:
    config = _config(tmp_path)

    images = resolve_effective_images(config.images, _FACTS)

    assert images.project_code_repository == _FACTS.project_code_repository


def test_resolve_effective_images_keeps_explicit_override(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        {
            "PROJECT_CODE_IMAGE_REPOSITORY": "999999999999.dkr.ecr.us-east-1.amazonaws.com/shared/project-code",
        },
    )

    images = resolve_effective_images(config.images, _FACTS)

    assert images.project_code_repository == "999999999999.dkr.ecr.us-east-1.amazonaws.com/shared/project-code"


def test_build_and_push_project_code_image_logs_in_to_the_overridden_repository(tmp_path: Path) -> None:
    overridden = "999999999999.dkr.ecr.us-east-1.amazonaws.com/shared/project-code"
    config = _config(tmp_path, {"PROJECT_CODE_IMAGE_REPOSITORY": overridden})
    tools = _toolkit(RecordingRunner(_ok()))
    backend = _RecordingBackend(scope="aws")

    build_and_push_project_code_image(config, tools, backend, _FACTS, env={})

    assert backend.login_repositories == [overridden]


def test_build_and_push_project_code_image_logs_in_to_the_foundation_default_when_unset(tmp_path: Path) -> None:
    config = _config(tmp_path)
    tools = _toolkit(RecordingRunner(_ok()))
    backend = _RecordingBackend(scope="aws")

    build_and_push_project_code_image(config, tools, backend, _FACTS, env={})

    assert backend.login_repositories == [_FACTS.project_code_repository]


def _push_docker_config(scope: str, tmp_path: Path, monkeypatch) -> str | None:
    monkeypatch.setenv("DOCKER_CONFIG", "/operators/docker")
    context = getattr(DeploymentContext, scope)(repo_root=tmp_path)
    environ = {"PROJECT_CODE_IMAGE_REPOSITORY": "ghcr.io/acme/code"}
    config = CloudDeploymentConfig.from_environment(environ, context=context)
    runner = RecordingRunner(_ok())
    backend = _RecordingBackend(scope=scope)

    build_and_push_project_code_image(config, _toolkit(runner), backend, _FACTS, env={"DOCKER_CONFIG": "/olf/scoped"})

    push = next(call for call in runner.calls if call.argv[1:2] == ["push"])
    return push.kwargs["env"].get("DOCKER_CONFIG")


def test_an_external_registry_push_uses_the_operators_docker_login(tmp_path: Path, monkeypatch) -> None:
    assert _push_docker_config("scaleway", tmp_path, monkeypatch) == "/operators/docker"


def test_a_provider_registry_push_keeps_the_scoped_docker_config(tmp_path: Path, monkeypatch) -> None:
    assert _push_docker_config("aws", tmp_path, monkeypatch) == "/olf/scoped"
