from __future__ import annotations

import os
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _cloud_support import FakeCloudBackend

from olf.common.deployment.context import DeploymentContext
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud import artifacts
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig

_FACTS = FoundationFacts(
    cluster_name="eks-openlakeforge-poc",
    kube_context="eks-openlakeforge-poc",
    project_code_repository="123.dkr.ecr.eu-west-1.amazonaws.com/project-code",
    aws_region="eu-west-1",
)


def _config(tmp_path: Path) -> CloudDeploymentConfig:
    context = DeploymentContext.aws(repo_root=tmp_path)
    return CloudDeploymentConfig.from_environment({}, context=context)


def _toolkit() -> Toolkit:
    return Toolkit.default(overrides={t: Path(t) for t in ("terraform", "docker", "kind", "kubectl", "helm")})


def _fake_contract_env(on_enter):
    @contextmanager
    def _cm(**kwargs):
        on_enter()
        yield dict(os.environ)

    return _cm


def _fake_provider(
    repo_root: Path, *, image: str, pushes: list[bool], env: dict[str, str] | None = None, **extra: Any
) -> Any:
    from olf.common.profile import Provider

    def build_project_image(*, push: bool) -> str:
        pushes.append(push)
        return image

    topology = SimpleNamespace(profile_name="legacy", provider=Provider.LOCAL, project=None)
    return SimpleNamespace(
        context=SimpleNamespace(topology=topology, paths=SimpleNamespace(repo_root=repo_root)),
        env=env or {},
        build_project_image=build_project_image,
        **extra,
    )


def _stub_activation(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Everything below `deploy_revision` needs a cluster; what it is handed is the behaviour under test."""
    from olf.infra.deployment import activation, revision_build

    monkeypatch.setattr(
        revision_build,
        "publish_project_revision",
        lambda project, *, image, open_store: SimpleNamespace(revision="sha256:" + "b" * 64, project_code_image=image),
    )
    monkeypatch.setattr(revision_build, "require_platform_contract", lambda *a: None)
    monkeypatch.setattr(revision_build, "provider_revision_store", lambda *a, **k: nullcontext("store"))
    activated: list[dict[str, Any]] = []
    monkeypatch.setattr(activation, "deploy_revision", lambda provider, **kwargs: activated.append(kwargs))
    return activated


@pytest.mark.parametrize(
    "image",
    [
        "123.dkr.ecr.eu-west-1.amazonaws.com/project-code@sha256:" + "d" * 64,
        "ghcr.io/openlakeforge/openlakeforge/project-code:1.0.0@sha256:" + "a" * 64,
    ],
    ids=["customer-project", "example-image"],
)
def test_artifacts_deploy_activates_a_revision_instead_of_patching_dagster(
    monkeypatch: pytest.MonkeyPatch, external_project: Path, image: str
) -> None:
    activated = _stub_activation(monkeypatch)
    pushed: list[bool] = []
    provider = _fake_provider(
        external_project, image=image, pushes=pushed, backend=FakeCloudBackend(scope="aws", transport="direct")
    )

    artifacts.artifacts_deploy(provider)

    assert [call["revision"] for call in activated] == ["sha256:" + "b" * 64]
    # A cloud cluster can only pull from a registry.
    assert pushed == [True]


def test_artifacts_deploy_leaves_the_process_environment_alone(
    monkeypatch: pytest.MonkeyPatch, external_project: Path
) -> None:
    """The selected credentials reach the SDK clients through `provider.env`; none is copied into `os.environ`."""
    for name in ("AWS_PROFILE", "AWS_CONFIG_FILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    before = dict(os.environ)
    seen: list[dict[str, str]] = []
    _stub_activation(monkeypatch)
    provider = _fake_provider(
        external_project,
        image="ghcr.io/openlakeforge/openlakeforge/project-code:1.0.0@sha256:" + "a" * 64,
        pushes=[],
        env={"AWS_PROFILE": "selected", "AWS_CONFIG_FILE": "/selected/config", "AWS_REGION": "eu-central-1"},
        backend=FakeCloudBackend(scope="aws", transport="direct"),
    )
    build = provider.build_project_image
    provider.build_project_image = lambda *, push: seen.append(dict(os.environ)) or build(push=push)

    artifacts.artifacts_deploy(provider)

    assert seen == [before]
    assert dict(os.environ) == before


@pytest.mark.parametrize("applied_here", [False, True], ids=["second-machine", "after-the-platform-phase"])
def test_the_platform_backend_is_initialised_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, applied_here: bool
) -> None:
    from olf.infra.deployment.cloud import platform
    from olf.infra.deployment.cloud import provider as cloud_provider

    inits: list[Path] = []
    monkeypatch.setattr(cloud_provider, "init_terraform", lambda _config, _tools, root, **_: inits.append(root))
    monkeypatch.setattr(platform, "platform_up", lambda *a, **k: None)
    provider = cloud_provider.CloudProvider.create(
        _config(tmp_path), FakeCloudBackend(scope="aws", transport="direct"), toolkit=_toolkit(), environ={}
    )
    provider.__dict__.update(env={}, foundation_facts=_FACTS)
    if applied_here:
        provider.platform_up()

    provider.init_platform_state()
    provider.init_platform_state()

    # `platform_up` runs its own init, faked away here.
    assert inits == ([] if applied_here else [provider.config.paths.platform_terraform_dir])
