"""`--via` defaults to the provider's transport, so a cloud stack never forwards to an in-cluster SeaweedFS."""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from olf.cli import app
from olf.infra import artifact_store
from olf.infra.commands import project as project_cmd
from olf.infra.commands import runtime
from olf.infra.deployment import contract_env, revision_build
from olf.infra.openmetadata import _quality_sync

runner = CliRunner()


def test_quality_sync_opens_the_bucket_with_the_providers_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    @contextlib.contextmanager
    def client(via, bucket, **_kwargs):
        opened.append(via)
        yield object()

    def run(_contract, *, open_store, **_kwargs):
        with open_store("ops"):
            return SimpleNamespace(stage="prod", report=None)

    monkeypatch.setattr(runtime, "provider_contract_environment", lambda **_kw: contextlib.nullcontext({}))
    monkeypatch.setattr(runtime, "provider_artifact_transport", lambda **_kw: "direct")
    monkeypatch.setattr(artifact_store, "artifact_storage_client", client)
    monkeypatch.setattr(_quality_sync, "run_quality_sync", run)

    assert runner.invoke(app, ["infra", "openmetadata", "quality-sync"]).exit_code == 0
    assert opened == ["direct"]
    assert runner.invoke(app, ["infra", "openmetadata", "quality-sync", "--via", "port-forward"]).exit_code == 0
    assert opened == ["direct", "port-forward"], "an explicit --via stays an override"


@pytest.mark.parametrize("command", ["inspect", "verify"])
def test_revision_commands_open_the_store_with_the_providers_transport(
    command: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "openlakeforge.yaml").write_text("placeholder: resolved by the stubbed context\n")
    monkeypatch.chdir(tmp_path)
    context = SimpleNamespace(
        provider=SimpleNamespace(value="ovhcloud"),
        topology=SimpleNamespace(storage_endpoint=None),
        namespace="olf",
        kube_context="ctx",
        stage="dev",
        paths=SimpleNamespace(platform_terraform_dir=tmp_path, kubeconfig_path=None, port_forward_log_prefix="x"),
    )
    provider = SimpleNamespace(
        context=context, env={}, backend=SimpleNamespace(artifact_transport=lambda: "direct")
    )
    seen: list[str] = []

    @contextlib.contextmanager
    def store(*, via, output, environ=None):
        seen.append(via)
        yield object()

    monkeypatch.setattr(project_cmd, "deployment_context_for_profile", lambda *_a, **_k: context)
    monkeypatch.setattr(project_cmd, "_profile_provider", lambda *_a, **_k: provider)
    monkeypatch.setattr(contract_env, "applied_contract_environment", lambda **_kw: contextlib.nullcontext({}))
    monkeypatch.setattr(revision_build, "revision_store", store)
    stop = RuntimeError("store opened")
    monkeypatch.setattr("olf.infra.project_revision.inspect", lambda *_a: (_ for _ in ()).throw(stop))
    monkeypatch.setattr("olf.infra.project_revision.verify", lambda *_a, **_k: (_ for _ in ()).throw(stop))

    args = ["infra", "project", "revision", command, "--revision", "sha256:x"]
    runner.invoke(app, [*args, "--skip-compatibility-check"] if command == "verify" else args)

    assert seen == ["direct"]
