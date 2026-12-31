from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from olf.common import registry, source_images
from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError, UnsupportedProviderError
from olf.common.deployment.local.config import ImageSettings
from olf.common.profile import IdentitySpec, Provider, QueryEngine
from olf.infra.deployment.engine import DeploymentEngine, DeploymentPhase, build_provider

ROOT = Path(__file__).resolve().parents[4]


def _runnable_project(tmp_path: Path) -> Path:
    """A throwaway project root carrying the real, strictly valid lakehouse_code."""
    shutil.copytree(ROOT / "lakehouse_code", tmp_path / "lakehouse_code")
    return tmp_path


@pytest.fixture(autouse=True)
def _capacity_checked_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """These deploy from throwaway roots without the release tables; test_capacity.py covers the check."""
    monkeypatch.setattr(DeploymentEngine, "_require_capacity", lambda self: None)


@pytest.fixture(autouse=True)
def _bootstrap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Polaris and OpenMetadata bootstraps the platform phase runs, recorded in the provider's call log."""
    monkeypatch.setattr(
        "olf.infra.deployment.governance.bootstrap_polaris", lambda provider: provider.calls.append("polaris")
    )
    monkeypatch.setattr(
        "olf.infra.deployment.governance.bootstrap_openmetadata", lambda provider: provider.calls.append("bootstrap")
    )


class _FakeProvider:
    def __init__(self, repo_root: Path) -> None:
        self.calls: list[str] = []
        self.context = DeploymentContext.local(repo_root=repo_root)

    def before_deploy(self) -> None:
        self.calls.append("before_deploy")

    def foundation_up(self) -> None:
        self.calls.append("foundation_up")

    def foundation_down(self, *, force: bool = False) -> None:
        self.calls.append(f"foundation_down(force={force})")

    def prepare_images(self) -> None:
        self.calls.append("prepare_images")

    def platform_up(self) -> None:
        self.calls.append("platform_up")

    def platform_down(self, confirm_empty: object = None) -> None:
        self.calls.append("platform_down")

    def artifacts_deploy(self) -> None:
        self.calls.append("artifacts_deploy")

    def status(self) -> str:
        self.calls.append("status")
        return "report"

    def forward(self) -> None:
        self.calls.append("forward")


def test_deploy_all_runs_phases_in_adr_0002_order(tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    engine = DeploymentEngine(provider)

    engine.deploy()

    assert provider.calls == [
        "before_deploy",
        "foundation_up",
        "prepare_images",
        "platform_up",
        "polaris",
        "bootstrap",
        "artifacts_deploy",
    ]


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        (DeploymentPhase.FOUNDATION, ["foundation_up"]),
        (DeploymentPhase.PREFETCH, ["prepare_images"]),
        (DeploymentPhase.PLATFORM, ["platform_up", "polaris", "bootstrap"]),
        (DeploymentPhase.ARTIFACTS, ["artifacts_deploy"]),
    ],
)
def test_deploy_single_phase_runs_only_that_step(phase: DeploymentPhase, expected: list[str], tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    engine = DeploymentEngine(provider)

    engine.deploy(phase)

    assert provider.calls == expected


def test_deploy_refuses_artifacts_for_a_project_without_a_runnable_descriptor(tmp_path: Path) -> None:
    provider = _FakeProvider(tmp_path)

    with pytest.raises(DeploymentPreconditionError, match="project is not runnable"):
        DeploymentEngine(provider).deploy(DeploymentPhase.ARTIFACTS)

    assert provider.calls == []


def test_deploy_all_refuses_before_the_first_phase_mutates_anything(tmp_path: Path) -> None:
    provider = _FakeProvider(tmp_path)

    with pytest.raises(DeploymentPreconditionError, match="project is not runnable"):
        DeploymentEngine(provider).deploy()

    assert provider.calls == []


@pytest.mark.parametrize("phase", [DeploymentPhase.FOUNDATION, DeploymentPhase.PREFETCH, DeploymentPhase.PLATFORM])
def test_static_phases_stay_descriptor_free_under_adr_0002(phase: DeploymentPhase, tmp_path: Path) -> None:
    provider = _FakeProvider(tmp_path)

    DeploymentEngine(provider).deploy(phase)

    assert provider.calls != []


def test_destroy_all_tears_down_platform_before_foundation(tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    engine = DeploymentEngine(provider)

    engine.destroy(force=True)

    assert provider.calls == ["platform_down", "foundation_down(force=True)"]


def test_destroy_platform_phase_leaves_foundation_running(tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    engine = DeploymentEngine(provider)

    engine.destroy(DeploymentPhase.PLATFORM)

    assert provider.calls == ["platform_down"]


def test_destroy_foundation_phase_only(tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    engine = DeploymentEngine(provider)

    engine.destroy(DeploymentPhase.FOUNDATION)

    assert provider.calls == ["foundation_down(force=False)"]


def test_status_and_forward_delegate_to_provider(tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    engine = DeploymentEngine(provider)

    assert engine.status() == "report"
    engine.forward()

    assert provider.calls == ["status", "forward"]


def test_build_provider_rejects_unsupported_providers(tmp_path) -> None:
    # Every real `Provider` enum member is supported now (local, aws, azure); this exercises
    # the guard clause itself, which protects against a future enum member missing a branch.
    context = replace(DeploymentContext.local(repo_root=tmp_path), provider="gcp")

    with pytest.raises(UnsupportedProviderError):
        build_provider(context)


def test_build_provider_returns_local_provider(tmp_path) -> None:
    context = DeploymentContext.local(repo_root=tmp_path)

    provider = build_provider(context, environ={})

    assert provider.context is context


def test_build_provider_returns_cloud_provider_for_aws_and_azure(tmp_path) -> None:
    for provider_enum in (Provider.AWS, Provider.AZURE):
        context = DeploymentContext.for_provider(provider_enum, repo_root=tmp_path)

        provider = build_provider(context, environ={})

        assert provider.context is context
        assert provider.backend.scope == provider_enum.value


_GITHUB = IdentitySpec(issuer="github")


@pytest.mark.parametrize("action", ["deploy", "plan"])
@pytest.mark.parametrize("identity", [None, IdentitySpec(issuer="external", issuer_url="https://idp.example.com")])
def test_duckdb_without_dex_sign_in_is_refused_before_any_provider_step(
    action: str, identity: IdentitySpec | None, tmp_path: Path
) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    provider.context = replace(
        provider.context,
        topology=replace(provider.context.topology, query_engine=QueryEngine.DUCKDB, identity=identity),
    )

    with pytest.raises(DeploymentPreconditionError, match=r"needs spec.identity.issuer 'github'"):
        getattr(DeploymentEngine(provider), action)()

    assert provider.calls == []


@pytest.mark.parametrize("action", ["deploy", "plan"])
def test_duckdb_on_a_store_without_sts_is_refused_before_any_provider_step(action: str, tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    topology = replace(
        provider.context.topology,
        query_engine=QueryEngine.DUCKDB,
        storage_endpoint="https://s3.example.com",
        identity=_GITHUB,
    )
    provider.context = replace(provider.context, topology=topology)

    with pytest.raises(DeploymentPreconditionError, match=r"needs every enabled stage.s storage to vend credentials"):
        getattr(DeploymentEngine(provider), action)()

    assert provider.calls == []


def test_duckdb_on_a_store_with_sts_is_no_longer_refused(tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    topology = replace(provider.context.topology, query_engine=QueryEngine.DUCKDB, identity=_GITHUB)
    provider.context = replace(provider.context, topology=topology)

    DeploymentEngine(provider).deploy()

    assert provider.calls != []


def _pending_engine(
    tmp_path: Path, *, environ: dict[str, str] | None = None, arch: str = "amd64", **context: object
) -> tuple[DeploymentEngine, _FakeProvider]:
    """An engine on a distribution whose catalog records an unpublished images/superset change."""
    catalog = tmp_path / "release/component-catalog.yaml"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text(
        "kind: ComponentCatalog\ndistribution:\n  version: 0.1.0\n"
        "components:\n  image_sources_pending:\n    superset: sha256:" + "a" * 64 + "\n"
    )
    provider = _FakeProvider(tmp_path)
    provider.context = DeploymentContext.local(repo_root=ROOT, distribution_root=tmp_path)
    if context:
        provider.context = replace(provider.context, **context)
    provider.env = {}
    provider.tools = SimpleNamespace(docker=SimpleNamespace(server_arch=lambda env: arch))
    provider.config = SimpleNamespace(images=ImageSettings.from_environment(environ or {}))
    return DeploymentEngine(provider), provider


def test_deploy_refuses_to_run_the_old_superset_image_while_a_change_is_unpublished(tmp_path: Path) -> None:
    engine, provider = _pending_engine(tmp_path)

    with pytest.raises(DeploymentPreconditionError, match="set BUILD_SUPERSET_IMAGE=true"):
        engine.deploy()

    assert provider.calls == []


@pytest.mark.parametrize(
    ("environ", "arch"),
    [({"BUILD_SUPERSET_IMAGE": "true"}, "amd64"), ({}, "arm64")],
)
def test_deploy_accepts_a_pending_change_when_superset_is_built(
    tmp_path: Path, environ: dict[str, str], arch: str
) -> None:
    engine, provider = _pending_engine(tmp_path, environ=environ, arch=arch)

    engine.deploy(DeploymentPhase.PLATFORM)

    assert "platform_up" in provider.calls


def test_deploy_from_an_installed_package_ignores_a_pending_change(tmp_path: Path) -> None:
    engine, provider = _pending_engine(tmp_path)
    provider.context = replace(provider.context, paths=replace(provider.context.paths, installed=True))

    engine.deploy(DeploymentPhase.PLATFORM)

    assert "platform_up" in provider.calls


@pytest.mark.parametrize("phase", [DeploymentPhase.ALL, DeploymentPhase.PLATFORM])
def test_deploy_applies_nothing_when_the_platform_api_image_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: DeploymentPhase
) -> None:
    monkeypatch.setattr(registry, "anonymous_manifest_status", lambda image, **_: 404)
    provider = _FakeProvider(_runnable_project(tmp_path))
    provider.platform_api_image = lambda: source_images.PLATFORM_API_SOURCE_PREFIX + "0" * 12

    with pytest.raises(DeploymentPreconditionError, match="is not published"):
        DeploymentEngine(provider).deploy(phase)

    assert provider.calls == []


def test_plan_and_destroy_do_not_ask_the_registry(tmp_path: Path) -> None:
    provider = _FakeProvider(_runnable_project(tmp_path))
    provider.platform_api_image = lambda: pytest.fail("only an apply needs the image to exist")
    provider.plan = lambda phase: False

    DeploymentEngine(provider).plan()
    DeploymentEngine(provider).destroy(DeploymentPhase.PLATFORM)

    assert provider.calls == ["platform_down"]
