from __future__ import annotations

import socket

import pytest
from _cloud_support import published_access_config, scaleway_context, unpublished_access_config

from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import (
    AccessSpec,
    DeploymentProfile,
    Preset,
    Provider,
    ProviderSpec,
    StageName,
    StageSpec,
    resolve_topology,
)
from olf.infra.deployment.cloud.aws import AwsBackend
from olf.infra.deployment.cloud.azure import AzureBackend
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.forward import cloud_forward_spec, ready_message, require_bindable
from olf.infra.deployment.cloud.ovhcloud import OvhcloudBackend
from olf.infra.deployment.cloud.scaleway import ScalewayBackend
from olf.infra.deployment.portforward import ForwardTarget


@pytest.mark.parametrize(
    ("context_factory", "backend", "shared_targets"),
    [
        (DeploymentContext.aws, AwsBackend(), {"trino", "openmetadata"}),
        (DeploymentContext.azure, AzureBackend(), {"seaweedfs-s3", "polaris", "trino", "openmetadata"}),
    ],
)
def test_cloud_forward_targets_use_their_service_namespace(tmp_path, context_factory, backend, shared_targets) -> None:
    context = context_factory(repo_root=tmp_path, profile=Profile.FULL)
    config = CloudDeploymentConfig.from_environment({}, context=context)

    spec = cloud_forward_spec(config, backend, kube_context="cloud-context")

    namespaces = {target.label: target.namespace or spec.namespace for target in spec.targets}
    assert {label: namespaces[label] for label in shared_targets} == {label: "olf-system" for label in shared_targets}
    assert namespaces["dagster"] == "olf-dev"
    assert namespaces["superset"] == "olf-dev"


@pytest.mark.parametrize("provider", [Provider.SCALEWAY, Provider.OVHCLOUD])
def test_a_cloud_with_unpublished_access_forwards_only_traefik_on_port_80(tmp_path, provider) -> None:
    backend = ScalewayBackend() if provider == Provider.SCALEWAY else OvhcloudBackend()
    config = unpublished_access_config(tmp_path, provider)

    spec = cloud_forward_spec(config, backend, kube_context="cloud-context")

    assert spec.targets == (ForwardTarget("traefik", "svc/traefik", 80, 80, namespace="olf-system"),)
    assert spec.banner == (
        "Forwarding Traefik (Ctrl-C to stop): http://olf.localhost",
        "  Binding 127.0.0.1:80 needs root or `sudo sysctl net.ipv4.ip_unprivileged_port_start=80`.",
    )


def _aws_with_access(tmp_path) -> CloudDeploymentConfig:
    profile = DeploymentProfile(
        name="legacy",
        provider=ProviderSpec(type=Provider.AWS, region="eu-west-1"),
        preset=Preset.SLIM,
        stages=(StageSpec(name=StageName.DEV),),
        access=AccessSpec(base_domain="olf.localhost", tls="none"),
    )
    context = DeploymentContext.aws(repo_root=tmp_path, topology=resolve_topology(profile))
    return CloudDeploymentConfig.from_environment({}, context=context)


def test_aws_with_access_still_forwards_each_service_because_its_root_deploys_no_traefik(tmp_path) -> None:
    spec = cloud_forward_spec(_aws_with_access(tmp_path), AwsBackend(), kube_context="cloud-context")

    assert {target.label for target in spec.targets} >= {"trino", "dagster"}


def test_aws_with_access_has_no_traefik_chart_and_no_forward_readiness_line(tmp_path) -> None:
    # Its root declares no `traefik_chart_package_path`, and Terraform rejects an undeclared -var.
    config = _aws_with_access(tmp_path)

    assert config.charts.get("traefik") is None
    assert ready_message(config) is None


def test_a_cloud_without_access_forwards_each_service(tmp_path) -> None:
    config = CloudDeploymentConfig.from_environment({}, context=scaleway_context(tmp_path))

    spec = cloud_forward_spec(config, ScalewayBackend(), kube_context="cloud-context")

    namespaces = {target.label: target.namespace or spec.namespace for target in spec.targets}
    assert namespaces == {"trino": "olf-dev", "dagster": "olf-dev"}


@pytest.mark.parametrize("provider", [Provider.SCALEWAY, Provider.OVHCLOUD])
def test_a_published_domain_is_not_forwarded_and_is_ready_at_its_https_url(tmp_path, provider) -> None:
    backend = ScalewayBackend() if provider == Provider.SCALEWAY else OvhcloudBackend()
    config = published_access_config(tmp_path, provider)

    spec = cloud_forward_spec(config, backend, kube_context="cloud-context")

    assert ready_message(config) == "OpenLakeForge is ready: https://data.example.com"
    assert "traefik" not in {target.label for target in spec.targets}
    assert config.charts.get("traefik") is not None


def test_the_readiness_line_names_the_url_and_the_forward_command(tmp_path) -> None:
    config = unpublished_access_config(tmp_path, Provider.SCALEWAY)
    plain = CloudDeploymentConfig.from_environment({}, context=scaleway_context(tmp_path))

    assert ready_message(config) == "OpenLakeForge is ready: http://olf.localhost (run `olf infra forward`)"
    assert ready_message(plain) is None


def test_a_port_that_cannot_be_bound_stops_the_forward_with_a_message() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        with pytest.raises(DeploymentPreconditionError, match=f"cannot bind 127.0.0.1:{port}"):
            require_bindable(port)
