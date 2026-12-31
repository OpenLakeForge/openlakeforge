from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from olf.cli import app
from olf.common.developer_overrides import OVERRIDES
from olf.common.tooling.process import ProcessRunner

runner = CliRunner()

_VALID_PROFILE = """\
apiVersion: openlakeforge.io/v1beta1
kind: DeploymentProfile

metadata:
  name: fixture-slim

spec:
  provider:
    type: local
  preset: slim
  stages:
    dev:
      enabled: true
"""

_INVALID_PROFILE = """\
apiVersion: openlakeforge.io/v1beta1
kind: DeploymentProfile

metadata:
  name: fixture

spec:
  provider:
    type: local
  preset: slim
  stages:
    dev:
      enabled: false
"""


def test_profile_validate_succeeds_for_a_valid_profile(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_VALID_PROFILE, encoding="utf-8")

    result = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])

    assert result.exit_code == 0
    assert "valid" in result.output.lower()


def test_profile_validate_fails_closed_for_an_invalid_profile(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_INVALID_PROFILE, encoding="utf-8")

    result = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])

    assert result.exit_code == 1
    assert "at least one stage must be enabled" in result.output


def test_profile_validate_fails_when_the_profile_is_missing(tmp_path: Path) -> None:
    result = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])

    assert result.exit_code == 1


def test_profile_resolve_json_is_machine_readable_and_deterministic(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_VALID_PROFILE, encoding="utf-8")

    first = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])
    second = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])

    assert first.exit_code == 0
    assert first.output == second.output

    payload = json.loads(first.output)
    assert payload["schema_version"] == 1
    assert payload["provider"] == "local"
    assert payload["preset"] == "slim"
    assert payload["query"] == {"engine": "trino", "size": "small"}
    assert payload["compute"] == {"engine": "trino"}
    assert payload["storage"] == {"size": "small"}
    assert payload["adapters"] == {
        "cluster": "kind",
        "storage": "seaweedfs",
        "catalog": "polaris",
        "metadata_database": "postgresql",
        "state": "local",
    }
    stages = {stage["name"]: stage for stage in payload["stages"]}
    assert stages["dev"]["enabled"] is True
    assert stages["prod"]["enabled"] is False


def test_profile_resolve_text_output_lists_every_stage(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_VALID_PROFILE, encoding="utf-8")

    result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])

    assert result.exit_code == 0
    assert "dev: enabled=True" in result.output
    assert "prod: enabled=False" in result.output
    assert "sizes: storage=small jobs=small" in result.output
    assert "dev: enabled=True analytics=False governance=False query=small" in result.output


def test_profile_resolve_fails_closed_for_an_invalid_profile(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_INVALID_PROFILE, encoding="utf-8")

    result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])

    assert result.exit_code == 1


def test_profile_resolve_reports_where_the_project_image_comes_from(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(
        _VALID_PROFILE + "  project:\n    image:\n      repository: ghcr.io/acme/code\n", encoding="utf-8"
    )

    result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output)["project"] == {
        "source": "profile",
        "repository": None,
        "image_repository": "ghcr.io/acme/code",
        "pull_secret_name": None,
    }


def test_profile_resolve_rejects_a_malformed_image_override(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_VALID_PROFILE, encoding="utf-8")

    result = runner.invoke(
        app, ["profile", "resolve", "--project", str(tmp_path)], env={"PROJECT_CODE_IMAGE_REPOSITORY": "acme/code:1"}
    )

    assert result.exit_code == 1
    assert "PROJECT_CODE_IMAGE_REPOSITORY" in result.output


def test_profile_validate_notes_preview_providers_only(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_VALID_PROFILE, encoding="utf-8")
    local = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])
    azure_profile = _VALID_PROFILE.replace("type: local", "type: azure\n    region: westeurope")
    (tmp_path / "openlakeforge.yaml").write_text(azure_profile, encoding="utf-8")

    azure = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])
    scaleway_profile = _VALID_PROFILE.replace("type: local", "type: scaleway\n    region: nl-ams")
    (tmp_path / "openlakeforge.yaml").write_text(scaleway_profile, encoding="utf-8")
    scaleway = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])

    assert "preview" not in local.output
    assert azure.exit_code == 0
    assert "preview" in azure.output
    assert scaleway.exit_code == 0, scaleway.output
    assert "Deployment Profile is valid." in scaleway.output
    assert "preview" not in scaleway.output
    ovhcloud_profile = _VALID_PROFILE.replace("type: local", "type: ovhcloud\n    region: GRA11")
    (tmp_path / "openlakeforge.yaml").write_text(ovhcloud_profile, encoding="utf-8")
    ovhcloud = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])
    assert ovhcloud.exit_code == 0, ovhcloud.output
    assert "preview" not in ovhcloud.output
    (tmp_path / "openlakeforge.yaml").write_text(_ONPREM_PROFILE, encoding="utf-8")
    onprem = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])
    assert onprem.exit_code == 0, onprem.output
    assert "preview" not in onprem.output


def test_profile_resolve_reports_the_observability_defaults_for_slim_and_full(tmp_path: Path) -> None:
    resolved = {}
    for preset in ("slim", "full"):
        profile = _VALID_PROFILE.replace("preset: slim", f"preset: {preset}")
        (tmp_path / "openlakeforge.yaml").write_text(profile, encoding="utf-8")
        result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])
        assert result.exit_code == 0
        resolved[preset] = json.loads(result.output)["observability"]

    assert resolved["slim"]["logs"] == {
        "archive": {"retention_days": 30},
        "search": {"enabled": False},
    }
    assert resolved["slim"]["metrics"]["enabled"] is False
    assert resolved["full"]["metrics"]["enabled"] is True
    assert resolved["slim"]["grafana"] == resolved["full"]["grafana"] == {"enabled": False}


def test_profile_resolve_text_output_summarises_observability(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_VALID_PROFILE, encoding="utf-8")

    result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])

    assert "observability: archive_retention_days=30 log_search=False metrics=False grafana=False" in result.output


def test_profile_validate_names_the_path_of_an_invalid_observability_value(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(
        _VALID_PROFILE + "  observability:\n    logs:\n      archive:\n        enabled: false\n", encoding="utf-8"
    )

    result = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])

    assert result.exit_code == 1
    assert "spec.observability.logs.archive.enabled" in result.output


_ONPREM_PROFILE = _VALID_PROFILE.replace("type: local", "type: onprem\n    cluster:\n      context: k3d-olf-onprem")


def test_profile_resolve_prints_the_node_pool_a_cloud_profile_follows_from_query_size(tmp_path: Path) -> None:
    profile = _VALID_PROFILE.replace("type: local", "type: scaleway\n    region: nl-ams").replace(
        "      enabled: true", "      enabled: true\n      query:\n        size: large"
    )
    (tmp_path / "openlakeforge.yaml").write_text(profile, encoding="utf-8")

    result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])

    assert result.exit_code == 0
    assert (
        "nodes: type=PRO2-S (follows query=large) count=3 (follows query=large) disk_gb=unset (default)"
        in result.output
    )


def test_profile_resolve_prints_the_ovhcloud_node_pool(tmp_path: Path) -> None:
    profile = _VALID_PROFILE.replace("type: local", "type: ovhcloud\n    region: GRA11").replace(
        "      enabled: true", "      enabled: true\n      query:\n        size: large"
    )
    (tmp_path / "openlakeforge.yaml").write_text(profile, encoding="utf-8")

    result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])

    assert result.exit_code == 0
    assert "nodes: type=b3-32 (follows query=large) count=3 (follows query=large)\n" in result.output


def test_profile_resolve_says_where_each_node_pool_key_comes_from(tmp_path: Path) -> None:
    profile = _VALID_PROFILE.replace(
        "type: local", "type: aws\n    region: eu-west-1\n  cluster:\n    nodes:\n      count: 2"
    )
    (tmp_path / "openlakeforge.yaml").write_text(profile, encoding="utf-8")

    text = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])
    document = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])

    assert text.exit_code == 0, text.output
    assert (
        "nodes: type=m7i.large (default) count=2 (profile) min=2 (profile) max=2 (profile) disk_gb=unset (default)"
        in text.output
    )
    nodes = json.loads(document.output)["cluster"]["nodes"]
    assert nodes["count"] == {"value": 2, "source": "profile"}
    assert nodes["type"] == {"value": "m7i.large", "source": "default"}


def test_profile_resolve_names_the_onprem_context_and_its_phases(tmp_path: Path) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_ONPREM_PROFILE, encoding="utf-8")

    result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])

    assert result.exit_code == 0
    assert "cluster=k3d-olf-onprem phases=platform,artifacts" in result.output


def test_the_slim_shorthand_keeps_the_onprem_profiles_cluster_context(tmp_path: Path) -> None:
    from olf.infra.commands._shared import deployment_context

    (tmp_path / "openlakeforge.yaml").write_text(_ONPREM_PROFILE, encoding="utf-8")

    context = deployment_context("", profile="slim", cluster_name="", project_root=str(tmp_path), stage="")

    assert context.kube_context == "k3d-olf-onprem"


def test_destroying_the_foundation_of_an_onprem_profile_is_refused_without_running_a_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = tmp_path / "openlakeforge.yaml"
    profile.write_text(_ONPREM_PROFILE, encoding="utf-8")
    ran: list[object] = []
    monkeypatch.setattr(ProcessRunner, "run", lambda self, command, **kwargs: ran.append(command))
    monkeypatch.setattr(ProcessRunner, "popen", lambda self, command, **kwargs: ran.append(command))

    result = runner.invoke(app, ["infra", "destroy", "--phase", "foundation", "--yes", "--project-root", str(tmp_path)])

    assert result.exit_code == 1
    assert "kind-only" in result.output
    assert ran == []


def test_onprem_destroy_without_yes_on_a_non_tty_exits_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_ONPREM_PROFILE, encoding="utf-8")
    ran: list[object] = []
    monkeypatch.setattr(ProcessRunner, "run", lambda self, command, **kwargs: ran.append(command))

    result = runner.invoke(app, ["infra", "destroy", "--project-root", str(tmp_path)])

    assert result.exit_code == 1
    assert "--yes" in result.output
    assert ran == []


_PORTAL_CASES = [("", "portal: on"), ("\n    portal:\n      enabled: false", "portal: off")]


@pytest.mark.parametrize(("portal", "line"), _PORTAL_CASES)
def test_profile_resolve_reports_whether_the_portal_is_deployed(tmp_path: Path, portal: str, line: str) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(
        _VALID_PROFILE + f"  access:\n    base_domain: olf.localhost{portal}\n", encoding="utf-8"
    )

    result = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])

    assert result.exit_code == 0
    assert line in result.output.splitlines()


def test_profile_resolve_reports_developer_overrides_set_in_the_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "openlakeforge.yaml").write_text(_VALID_PROFILE, encoding="utf-8")
    for entry in OVERRIDES:
        monkeypatch.delenv(entry.name.replace("{SCOPE}", "LOCAL"), raising=False)

    clean = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])
    clean_json = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])
    monkeypatch.setenv("PROJECT_CODE_IMAGE_TAG", "dev-1")
    text = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])
    as_json = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])

    assert "overrides: none" in clean.output
    assert json.loads(clean_json.output)["overrides"] == []
    assert "PROJECT_CODE_IMAGE_TAG=dev-1" in text.output
    assert "overrides: none" not in text.output
    (override,) = json.loads(as_json.output)["overrides"]
    assert (override["name"], override["value"]) == ("PROJECT_CODE_IMAGE_TAG", "dev-1")


def test_profile_validate_notes_a_cloud_project_taken_from_the_environment(tmp_path: Path) -> None:
    profile = _VALID_PROFILE.replace("type: local", "type: scaleway\n    region: nl-ams")
    (tmp_path / "openlakeforge.yaml").write_text(profile, encoding="utf-8")
    without = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])
    pinned = profile.replace("region: nl-ams", "region: nl-ams\n    account:\n      project_id: 1b2c")
    (tmp_path / "openlakeforge.yaml").write_text(pinned, encoding="utf-8")

    with_account = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])

    assert "the cloud project comes from the environment" in without.output
    assert with_account.exit_code == 0, with_account.output
    assert "comes from the environment" not in with_account.output


def test_profile_validate_notes_an_azure_resource_group_that_is_not_named(tmp_path: Path) -> None:
    profile = _VALID_PROFILE.replace("type: local", "type: azure\n    region: northeurope")
    (tmp_path / "openlakeforge.yaml").write_text(profile, encoding="utf-8")
    without = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])
    pinned = profile.replace("region: northeurope", "region: northeurope\n    account:\n      resource_group: rg-olf")
    (tmp_path / "openlakeforge.yaml").write_text(pinned, encoding="utf-8")

    with_group = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])

    assert "no resource group is named" in without.output
    assert with_group.exit_code == 0, with_group.output
    assert "no resource group is named" not in with_group.output


def test_profile_validate_and_resolve_report_the_platform_pin_and_never_refuse(tmp_path: Path) -> None:
    path = tmp_path / "openlakeforge.yaml"
    path.write_text(_VALID_PROFILE, encoding="utf-8")
    unpinned = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])
    unpinned_text = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])
    unpinned_json = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])
    path.write_text(_VALID_PROFILE.replace("spec:\n", 'spec:\n  platform:\n    version: "0.1"\n'), encoding="utf-8")

    pinned = runner.invoke(app, ["profile", "validate", "--project", str(tmp_path)])
    pinned_text = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])
    pinned_json = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"])

    assert "Set spec.platform.version" in unpinned.output
    assert "platform: unpinned" in unpinned_text.output
    assert json.loads(unpinned_json.output)["platform_version"] is None
    assert pinned.exit_code == 0, pinned.output
    assert "spec.platform.version" not in pinned.output
    assert "platform: 0.1" in pinned_text.output
    assert json.loads(pinned_json.output)["platform_version"] == "0.1"


def test_profile_resolve_prints_the_kubernetes_version_of_a_cloud_profile(tmp_path: Path) -> None:
    profile = _VALID_PROFILE.replace("type: local", "type: scaleway\n    region: nl-ams").replace(
        "spec:\n", "spec:\n  cluster:\n    kubernetes_version: '1.32'\n", 1
    )
    (tmp_path / "openlakeforge.yaml").write_text(profile, encoding="utf-8")

    text = runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path)])
    payload = json.loads(runner.invoke(app, ["profile", "resolve", "--project", str(tmp_path), "--json"]).output)

    assert "kubernetes: 1.32" in text.output
    assert payload["cluster"]["kubernetes_version"] == "1.32"
