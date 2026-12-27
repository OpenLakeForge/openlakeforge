from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from olf.infra import project_revision
from olf.infra.artifact_store import FilesystemRevisionStore
from olf.infra.deployment import revision_build

_IMAGE = "ghcr.io/openlakeforge/openlakeforge-project-code@sha256:" + "a" * 64


def test_publish_project_revision_publishes_a_verifiable_revision(external_project: Path, tmp_path: Path) -> None:
    store = FilesystemRevisionStore(tmp_path / "store")

    manifest = revision_build.publish_project_revision(
        str(external_project), image=_IMAGE, open_store=lambda _root: nullcontext(store)
    )

    assert manifest.project_code_image == _IMAGE
    verified = project_revision.verify(store, manifest.revision, running_distribution_version=None)
    assert verified == manifest


def test_build_stage_revision_pins_the_image_the_provider_built(
    external_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushes: list[bool] = []

    def build_project_image(*, push: bool) -> str:
        pushes.append(push)
        return _IMAGE

    seen: dict[str, Any] = {}
    sentinel = object()

    def publish(project: str, **kwargs: Any) -> object:
        seen.update(project=project, **kwargs)
        return sentinel

    monkeypatch.setattr(revision_build, "publish_project_revision", publish)
    monkeypatch.setattr(revision_build, "require_platform_contract", lambda *_args: None)
    provider: Any = SimpleNamespace(build_project_image=build_project_image)
    context: Any = SimpleNamespace()

    result = revision_build.build_stage_revision(provider, context, str(external_project))

    assert result is sentinel
    assert pushes == [True]
    assert seen["image"] == _IMAGE
    assert seen["project"] == str(external_project)


def test_build_stage_revision_can_skip_the_push_for_the_local_loop(
    external_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_image = f"{project_revision.LOCAL_IMAGE_REPOSITORY}@sha256:" + "c" * 64
    pushes: list[bool] = []
    seen: dict[str, Any] = {}

    def build_project_image(*, push: bool) -> str:
        pushes.append(push)
        return local_image

    monkeypatch.setattr(revision_build, "publish_project_revision", lambda project, **kwargs: seen.update(kwargs))
    monkeypatch.setattr(revision_build, "require_platform_contract", lambda *_args: None)
    provider: Any = SimpleNamespace(build_project_image=build_project_image)

    revision_build.build_stage_revision(provider, SimpleNamespace(), str(external_project), push=False)  # type: ignore[arg-type]

    assert pushes == [False]
    assert seen["image"] == local_image


def test_activate_stage_project_activates_the_revision_it_built(
    external_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.infra.deployment import activation

    store = object()
    opened: list[Path] = []
    activated: dict[str, Any] = {}
    sentinel = object()
    provider: Any = SimpleNamespace(context=SimpleNamespace())

    monkeypatch.setattr(
        revision_build, "build_stage_revision", lambda *_args, **_kwargs: SimpleNamespace(revision="sha256:" + "b" * 64)
    )

    def open_store(_provider: object, _context: object, root: Path) -> Any:
        opened.append(root)
        return nullcontext(store)

    def deploy_revision(received: object, **kwargs: Any) -> object:
        activated.update(provider=received, **kwargs)
        return sentinel

    monkeypatch.setattr(revision_build, "provider_revision_store", open_store)
    monkeypatch.setattr(activation, "deploy_revision", deploy_revision)

    result = revision_build.activate_stage_project(
        provider, str(external_project), profile_name="demo", pull_secret="ghcr-pull"
    )

    assert result is sentinel
    assert opened == [external_project]
    assert activated == {
        "provider": provider,
        "revision": "sha256:" + "b" * 64,
        "store": store,
        "profile_name": "demo",
        "pull_secret": "ghcr-pull",
    }


def test_activate_deploy_project_takes_the_profile_name_and_pull_secret_from_the_topology(
    external_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.common.profile import ProjectImageSpec, ProjectSpec, Provider

    seen: dict[str, Any] = {}

    def activate(_provider: object, project: str, **kwargs: Any) -> None:
        seen.update(project=project, **kwargs)

    monkeypatch.setattr(revision_build, "activate_stage_project", activate)
    topology = SimpleNamespace(
        profile_name="acme",
        provider=Provider.LOCAL,
        project=ProjectSpec(
            repository="acme/data", image=ProjectImageSpec(repository="ghcr.io/acme/code", pull_secret_name="ghcr-pull")
        ),
    )
    provider: Any = SimpleNamespace(
        context=SimpleNamespace(topology=topology, paths=SimpleNamespace(repo_root=external_project)), env={}
    )

    revision_build.activate_deploy_project(provider, push=False)

    assert seen == {"project": str(external_project), "profile_name": "acme", "pull_secret": "ghcr-pull", "push": False}


@pytest.mark.parametrize(
    "stderr",
    ['Error: Backend initialization required, please run "terraform init"', 'Output "provider_contracts" not found'],
    ids=["unreadable", "not-applied"],
)
def test_an_unreadable_platform_state_stops_before_the_image_build(
    stderr: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from olf.common.deployment.context import DeploymentContext
    from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError

    def terraform_output(_self: object, argv: list[str], **_kwargs: object) -> None:
        raise CommandExecutionError(argv, 1, stderr=stderr)

    monkeypatch.setattr(
        "olf.common.tooling.resolver.build_resolver",
        lambda environ=None: SimpleNamespace(resolve=lambda _tool: Path("terraform")),
    )
    monkeypatch.setattr("olf.common.contract_state.ProcessRunner.run", terraform_output)
    context = DeploymentContext.local(repo_root=tmp_path)
    builds: list[bool] = []
    provider: Any = SimpleNamespace(context=context, env={}, build_project_image=lambda *, push: builds.append(push))

    with pytest.raises(DeploymentPreconditionError, match="--phase platform"):
        revision_build.build_stage_revision(provider, context, str(tmp_path))

    assert builds == []
