"""`olf infra restore` hands each stage back its restored revision instead of deploying the checkout."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from olf.cli import app
from olf.common.profile import Provider, StageName
from olf.infra.backup import _restore as backup_restore
from olf.infra.commands import deployment
from olf.infra.commands import restore as restore_command
from olf.infra.commands.runtime import foundation_kube_context
from olf.infra.deployment import revision_build
from olf.infra.deployment.engine import DeploymentPhase


class _Platform:
    """What the cluster holds: which phases ran, and which revision each stage runs (None: nothing)."""

    def __init__(self, pointers: dict[StageName, str | None]) -> None:
        self.pointers = pointers
        self.phases: list[DeploymentPhase] = []
        self.running: dict[StageName, str] = {}
        self.checkout_builds = 0
        self.kube_contexts: list[str] = []


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> _Platform:
    stages = (StageName.DEV, StageName.PROD)
    state = _Platform({StageName.DEV: "sha256:restored-dev", StageName.PROD: None})

    def context(*_a: object, stage: str = "", **_k: object) -> SimpleNamespace:
        return SimpleNamespace(
            provider=Provider.LOCAL,
            stage=StageName(stage or "dev"),
            enabled_stages=stages,
            namespace_for=lambda s: f"olf-{s.value}",
            shared_namespace="olf-system",
            paths=SimpleNamespace(repo_root=Path("/project")),
            topology=SimpleNamespace(storage_endpoint=None),
        )

    class Engine:
        def __init__(self, ctx: SimpleNamespace) -> None:
            self.provider = SimpleNamespace(context=ctx)

        def require_published_platform_api_image(self) -> None: ...

        def deploy(self, phase: DeploymentPhase) -> None:
            state.phases.append(phase)
            if phase in (DeploymentPhase.ALL, DeploymentPhase.ARTIFACTS):
                state.checkout_builds += 1
                state.running.update({stage: "checkout" for stage in stages})

    def reactivate(provider: SimpleNamespace) -> object | None:
        stage = provider.context.stage
        if state.pointers[stage] is None:
            return None
        state.running[stage] = state.pointers[stage]
        return object()

    @contextmanager
    def runtime(_context: object, *, env: str, kube_context: str):
        state.kube_contexts.append(kube_context)
        yield {}

    monkeypatch.setattr(restore_command, "_build_context", context)
    monkeypatch.setattr(restore_command, "_build_engine", lambda ctx, var_file: Engine(ctx))
    monkeypatch.setattr(restore_command, "applied_runtime_environment", runtime)
    monkeypatch.setattr(restore_command, "foundation_kube_context", lambda _ctx: "foundation-cluster")
    monkeypatch.setattr(backup_restore, "restore", lambda *_a, **_k: True)  # the backup held the CA
    monkeypatch.setattr(backup_restore, "reissue_after_reconcile", lambda *_a: None)
    monkeypatch.setattr(backup_restore, "open_store", lambda *_a, **_k: nullcontext())
    monkeypatch.setattr(revision_build, "reactivate_active_revision", reactivate)
    monkeypatch.setenv("OLF_BACKUP_PASSPHRASE", "pw")
    return state


def test_each_stage_runs_its_restored_revision_and_the_checkout_is_not_deployed(platform: _Platform) -> None:
    result = CliRunner().invoke(app, ["infra", "restore", "--from", "/backup"])

    assert result.exit_code == 0, result.output
    assert platform.phases == [DeploymentPhase.PLATFORM]
    assert platform.checkout_builds == 0
    # dev has a pointer and runs it; prod has none and is left alone.
    assert platform.running == {StageName.DEV: "sha256:restored-dev"}
    assert "Stage prod has no active project revision" in result.output
    # The data restore and the CA reissue after the reconcile both address the cluster the foundation made.
    assert len(platform.kube_contexts) == 2
    assert set(platform.kube_contexts) == {"foundation-cluster"}


@pytest.mark.parametrize(("provider", "expected"), [(Provider.OVHCLOUD, "kubernetes-admin@k8s"), (Provider.LOCAL, "")])
def test_a_cloud_restore_names_the_cluster_its_foundation_made(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, expected: str
) -> None:
    facts = SimpleNamespace(kube_context="kubernetes-admin@k8s")
    engine = SimpleNamespace(provider=SimpleNamespace(foundation_facts=facts))
    monkeypatch.setattr(deployment, "_build_engine", lambda _ctx, var_file: engine)
    context: Any = SimpleNamespace(provider=provider)

    assert foundation_kube_context(context) == expected
