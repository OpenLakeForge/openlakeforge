"""`spec.cluster.kubernetes_version` reaching the four cloud foundations, and the downgrade check."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.profile import resolve_topology, validate_deployment_profile
from olf.infra.deployment.cloud import foundation
from olf.infra.deployment.cloud.aws import AwsBackend
from olf.infra.deployment.cloud.azure import AzureBackend
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.ovhcloud import OvhcloudBackend
from olf.infra.deployment.cloud.scaleway import ScalewayBackend

_CIDRS = ["203.0.113.0/24"]
_ENV = {"SCW_DEFAULT_PROJECT_ID": "p", "OVH_CLOUD_PROJECT_SERVICE": "s"}
_REGIONS = {"aws": "eu-west-1", "azure": "northeurope", "scaleway": "fr-par", "ovhcloud": "GRA11"}
_BACKENDS = {"aws": AwsBackend, "azure": AzureBackend, "scaleway": ScalewayBackend, "ovhcloud": OvhcloudBackend}


def _config(
    tmp_path: Path, provider: str, version: str | None, cidrs: list[str] | None = None
) -> CloudDeploymentConfig:
    spec: dict = {
        "provider": {"type": provider, "region": _REGIONS[provider]},
        "preset": "slim",
        "stages": {"dev": {"enabled": True}},
        "project": {"image": {"repository": "ghcr.io/acme/code"}},
    }
    if provider == "azure":
        spec["provider"]["account"] = {"resource_group": "rg-olf"}
        spec["cluster"] = {"nodes": {"type": "Standard_D4s_v5"}}
    if version is not None:
        spec["cluster"] = {**spec.get("cluster", {}), "kubernetes_version": version}
    if cidrs is not None:
        spec["cluster"] = {**spec.get("cluster", {}), "api_access_cidrs": cidrs}
    profile = validate_deployment_profile(
        {
            "apiVersion": "openlakeforge.io/v1beta1",
            "kind": "DeploymentProfile",
            "metadata": {"name": "legacy"},
            "spec": spec,
        }
    )
    topology = resolve_topology(profile)
    context = getattr(DeploymentContext, provider)(repo_root=tmp_path, topology=topology)
    return CloudDeploymentConfig.from_environment({}, context=context)


@pytest.mark.parametrize("provider", list(_BACKENDS))
@pytest.mark.parametrize("version", [None, "latest"])
def test_latest_or_absent_passes_no_kubernetes_version(tmp_path: Path, provider: str, version: str | None) -> None:
    variables = _BACKENDS[provider]().foundation_apply_variables(_config(tmp_path, provider, version, _CIDRS), _ENV)

    assert "kubernetes_version" not in variables


@pytest.mark.parametrize("provider", list(_BACKENDS))
def test_a_pinned_minor_reaches_the_foundation(tmp_path: Path, provider: str) -> None:
    variables = _BACKENDS[provider]().foundation_apply_variables(_config(tmp_path, provider, "1.32", _CIDRS), _ENV)

    assert variables["kubernetes_version"] == "1.32"


def _tools(running: str | None) -> SimpleNamespace:
    def output_raw(_dir, name, *, env=None):
        assert name == "kubernetes_version"
        if running is None:
            raise CommandExecutionError(("terraform", "output"), 1, stderr="output not found")
        return running

    return SimpleNamespace(terraform=SimpleNamespace(output_raw=output_raw))


def _upgrade(tmp_path: Path, pinned: str, running: str | None) -> str | None:
    config = _config(tmp_path, "scaleway", pinned)
    return foundation.kubernetes_upgrade(config, _tools(running), ScalewayBackend(), env={})  # type: ignore[arg-type]


def test_a_pinned_minor_below_the_running_one_is_refused_naming_both(tmp_path: Path) -> None:
    with pytest.raises(DeploymentPreconditionError, match=r"'1\.30'.*'1\.32'"):
        _upgrade(tmp_path, "1.30", "1.32")


def test_a_pinned_minor_above_the_running_one_is_an_upgrade(tmp_path: Path) -> None:
    assert _upgrade(tmp_path, "1.33", "1.32") == "1.32 -> 1.33"


@pytest.mark.parametrize(("pinned", "running"), [("1.32", "1.32"), ("latest", "1.32"), ("1.30", None), ("1.30", "")])
def test_the_same_minor_latest_and_an_unknown_running_version_are_not_checked(
    tmp_path: Path, pinned: str, running: str | None
) -> None:
    assert _upgrade(tmp_path, pinned, running) is None


_CIDR_VARIABLE = {
    "aws": "public_access_cidrs",
    "azure": "api_server_authorized_ip_ranges",
    "scaleway": "api_access_cidrs",
    "ovhcloud": "api_access_cidrs",
}


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
def test_without_api_access_cidrs_no_variable_is_passed(tmp_path: Path, provider: str) -> None:
    variables = _BACKENDS[provider]().foundation_apply_variables(_config(tmp_path, provider, None), _ENV)

    assert not {"public_access_cidrs", "api_server_authorized_ip_ranges", "api_access_cidrs"} & variables.keys()


@pytest.mark.parametrize("provider", list(_BACKENDS))
def test_api_access_cidrs_reach_the_foundations_variable(tmp_path: Path, provider: str) -> None:
    config = _config(tmp_path, provider, None, ["203.0.113.0/24"])
    variables = _BACKENDS[provider]().foundation_apply_variables(config, _ENV)

    assert json.loads(variables[_CIDR_VARIABLE[provider]]) == ["203.0.113.0/24"]
