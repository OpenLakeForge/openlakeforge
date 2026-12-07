from __future__ import annotations

import json
from pathlib import Path

import pytest
from _cloud_support import OVHCLOUD_ENV, SCALEWAY_ENV, FakeObjectStore
from typer.testing import CliRunner

from olf.common import terraform_state
from olf.infra.commands import state as state_command

_PROFILE = """\
apiVersion: openlakeforge.io/v1beta1
kind: DeploymentProfile
metadata:
  name: acme-data
spec:
  provider:
    type: {provider}
{region}  preset: slim
  stages:
    dev:
      enabled: true
"""


def _project(tmp_path: Path, provider: str) -> Path:
    region = "    region: fr-par\n" if provider == "scaleway" else ""
    (tmp_path / "openlakeforge.yaml").write_text(_PROFILE.format(provider=provider, region=region))
    return tmp_path


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeObjectStore:
    fake = FakeObjectStore()
    monkeypatch.setattr(terraform_state, "s3_client", lambda backend, credentials: fake)
    monkeypatch.setattr("olf.infra.deployment.cloud.state.s3_client", lambda backend, credentials: fake)
    monkeypatch.setattr(terraform_state, "scaleway_key_principal", lambda environ: "user_id:abc")
    for name, value in SCALEWAY_ENV.items():
        monkeypatch.setenv(name, value)
    return fake


@pytest.mark.parametrize("command", ["init", "status"])
def test_a_local_profile_says_its_state_is_local_and_succeeds(tmp_path: Path, command: str) -> None:
    result = CliRunner().invoke(state_command.app, [command, "--project-root", str(_project(tmp_path, "local"))])

    assert result.exit_code == 0
    assert "keeps its Terraform state locally" in result.output


def test_status_reports_a_missing_bucket_without_creating_it(tmp_path: Path, store: FakeObjectStore) -> None:
    result = CliRunner().invoke(state_command.app, ["status", "--project-root", str(_project(tmp_path, "scaleway"))])

    report = json.loads(result.output)
    assert (result.exit_code, report["bucket_exists"], report["provider"]) == (0, False, "scaleway")
    assert store.buckets == {}
    assert SCALEWAY_ENV["SCW_SECRET_KEY"] not in result.output


def test_init_creates_the_bucket_with_versioning_and_an_owner_policy(tmp_path: Path, store: FakeObjectStore) -> None:
    result = CliRunner().invoke(state_command.app, ["init", "--project-root", str(_project(tmp_path, "scaleway"))])

    report = json.loads(result.output)
    assert result.exit_code == 0
    assert (report["bucket_exists"], report["versioning"], report["policy"]) == (True, "Enabled", True)


def test_a_missing_credential_variable_is_reported_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SCALEWAY_ENV:
        monkeypatch.delenv(name, raising=False)

    result = CliRunner().invoke(state_command.app, ["status", "--project-root", str(_project(tmp_path, "scaleway"))])

    assert result.exit_code == 1
    assert "SCW_DEFAULT_PROJECT_ID" in result.output


def test_ovhcloud_state_status_needs_its_keys_and_hides_them(
    tmp_path: Path, store: FakeObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in OVHCLOUD_ENV.items():
        monkeypatch.setenv(name, value)
    (tmp_path / "openlakeforge.yaml").write_text(_PROFILE.format(provider="ovhcloud", region="    region: GRA11\n"))

    result = CliRunner().invoke(state_command.app, ["status", "--project-root", str(tmp_path)])

    report = json.loads(result.output)
    assert (result.exit_code, report["provider"], report["bucket_exists"]) == (0, "ovhcloud", False)
    assert OVHCLOUD_ENV["OVH_S3_SECRET_KEY"] not in result.output
