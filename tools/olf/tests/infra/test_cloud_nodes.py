"""`spec.cluster.nodes` reaching the four cloud foundations, and the variables it replaced."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import resolve_topology, validate_deployment_profile
from olf.infra.deployment.cloud.aws import AwsBackend
from olf.infra.deployment.cloud.azure import AzureBackend
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.ovhcloud import OvhcloudBackend
from olf.infra.deployment.cloud.scaleway import ScalewayBackend

_ENV = {"SCW_DEFAULT_PROJECT_ID": "p", "OVH_CLOUD_PROJECT_SERVICE": "s", "AWS_CLUSTER_NAME": "eks-t"}
_REGIONS = {"aws": "eu-west-1", "azure": "northeurope", "scaleway": "fr-par", "ovhcloud": "GRA11"}
_BACKENDS = {"aws": AwsBackend, "azure": AzureBackend, "scaleway": ScalewayBackend, "ovhcloud": OvhcloudBackend}
_CIDRS = '["203.0.113.0/24"]'


def _config(tmp_path: Path, provider: str, nodes: dict | None = None) -> CloudDeploymentConfig:
    spec: dict = {
        "provider": {"type": provider, "region": _REGIONS[provider]},
        "preset": "slim",
        "stages": {"dev": {"enabled": True}},
        "project": {"image": {"repository": "ghcr.io/acme/code"}},
        "cluster": {"api_access_cidrs": json.loads(_CIDRS)},
    }
    if provider == "azure":
        spec["provider"]["account"] = {"resource_group": "rg-olf"}
    if nodes is not None:
        spec["cluster"]["nodes"] = nodes
    document = {
        "apiVersion": "openlakeforge.io/v1beta1",
        "kind": "DeploymentProfile",
        "metadata": {"name": "legacy"},
        "spec": spec,
    }
    topology = resolve_topology(validate_deployment_profile(document))
    context = getattr(DeploymentContext, provider)(repo_root=tmp_path, topology=topology)
    return CloudDeploymentConfig.from_environment({}, context=context)


def _expected_without_nodes(provider: str, config: CloudDeploymentConfig) -> dict[str, str]:
    return {
        "aws": {
            "cluster_name": "eks-t",
            "kubeconfig_path": str(config.paths.kubeconfig_path),
            "aws_region": "eu-west-1",
            "node_desired_size": "3",
            "node_min_size": "1",
            "node_max_size": "4",
            "node_instance_types": '["m7i.large"]',
            "public_access_cidrs": _CIDRS,
        },
        "azure": {
            "location": "northeurope",
            "cluster_name": "aks-openlakeforge-poc",
            "node_count": "3",
            "acr_name_prefix": "openlakeforgepoc",
            "kubeconfig_path": str(config.paths.kubeconfig_path),
            "node_vm_size": "Standard_D4s_v5",
            "resource_group_name": "rg-olf",
            "create_resource_group": "false",
            "api_server_authorized_ip_ranges": _CIDRS,
        },
        "scaleway": {
            "region": "fr-par",
            "project_id": "p",
            "cluster_name": "k8s-legacy",
            "private_network_name": "pn-legacy",
            "node_type": "DEV1-XL",
            "node_count": "2",
            "api_access_cidrs": _CIDRS,
        },
        "ovhcloud": {
            "ovh_endpoint": "ovh-eu",
            "service_name": "s",
            "region": "GRA11",
            "cluster_name": "k8s-legacy",
            "flavor_name": "b3-16",
            "node_count": "2",
            "api_access_cidrs": _CIDRS,
        },
    }[provider]


@pytest.mark.parametrize("provider", list(_BACKENDS))
def test_without_nodes_the_foundation_variables_are_unchanged(tmp_path: Path, provider: str) -> None:
    # Azure has no default type, so its unchanged dict is the destroy one, which fills the required variable.
    config = _config(tmp_path, provider)
    backend = _BACKENDS[provider]()
    build = backend.foundation_destroy_variables if provider == "azure" else backend.foundation_apply_variables

    assert build(config, _ENV) == _expected_without_nodes(provider, config)


@pytest.mark.parametrize(
    ("provider", "nodes", "expected"),
    [
        (
            "aws",
            {"type": "r7i.xlarge", "count": 2, "disk_gb": 100},
            {
                "node_instance_types": '["r7i.xlarge"]',
                "node_desired_size": "2",
                "node_min_size": "2",
                "node_max_size": "2",
                "node_disk_size_gb": "100",
            },
        ),
        ("aws", {"min": 2, "max": 6}, {"node_desired_size": "2", "node_min_size": "2", "node_max_size": "6"}),
        (
            "azure",
            {"type": "Standard_E4s_v5", "count": 2, "disk_gb": 256},
            {"node_vm_size": "Standard_E4s_v5", "node_count": "2", "node_os_disk_size_gb": "256"},
        ),
        (
            "scaleway",
            {"type": "PRO2-S", "disk_gb": 150},
            {"node_type": "PRO2-S", "node_count": "2", "root_volume_size_gb": "150"},
        ),
        ("ovhcloud", {"count": 4}, {"flavor_name": "b3-16", "node_count": "4"}),
    ],
)
def test_the_profile_node_pool_reaches_the_foundation(tmp_path: Path, provider, nodes, expected) -> None:
    config = _config(tmp_path, provider, nodes)
    backend = _BACKENDS[provider]()
    variables = (
        backend.foundation_destroy_variables(config, _ENV)
        if provider == "azure" and "type" not in nodes
        else backend.foundation_apply_variables(config, _ENV)
    )

    assert {key: variables[key] for key in expected} == expected


@pytest.mark.parametrize(
    ("provider", "variable", "field"),
    [
        ("aws", "AWS_NODE_INSTANCE_TYPES", "type"),
        ("aws", "AWS_NODE_DESIRED_SIZE", "count"),
        ("aws", "AWS_NODE_MIN_SIZE", "min"),
        ("aws", "AWS_NODE_MAX_SIZE", "max"),
        ("azure", "AZURE_NODE_COUNT", "count"),
        ("azure", "AZURE_NODE_VM_SIZE", "type"),
        ("scaleway", "SCW_ROOT_VOLUME_GB", "disk_gb"),
    ],
)
def test_a_replaced_variable_refuses_an_apply_and_not_a_destroy(tmp_path: Path, provider, variable, field) -> None:
    config = _config(tmp_path, provider, {"count": 2})
    backend = _BACKENDS[provider]()
    environ = {**_ENV, variable: "99"}

    with pytest.raises(DeploymentPreconditionError, match=rf"{variable} \(set spec\.cluster\.nodes\.{field} in"):
        backend.foundation_apply_variables(config, environ)
    assert backend.foundation_destroy_variables(config, environ) == backend.foundation_destroy_variables(config, _ENV)


def test_an_azure_deploy_without_a_type_names_the_field(tmp_path: Path) -> None:
    with pytest.raises(DeploymentPreconditionError, match=r"spec\.cluster\.nodes\.type"):
        AzureBackend().foundation_apply_variables(_config(tmp_path, "azure"), _ENV)
