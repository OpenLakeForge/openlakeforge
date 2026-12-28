from __future__ import annotations

import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from _cloud_support import FakeCloudBackend, published_access_config, unpublished_access_config
from _tooling_support import _fail, _ok

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import Provider
from olf.infra.deployment.cloud import platform
from olf.infra.deployment.cloud.address import release_public_address, reserve_public_address
from olf.infra.deployment.cloud.backend import FoundationFacts

_FACTS = FoundationFacts(cluster_name="c", kube_context="k8s-demo", project_code_repository="reg/code")
_ABSENT = _fail("Error from server (NotFound): not found")


class _Kubectl:
    """A cluster where the Service and its address appear once the manifest is applied."""

    def __init__(self, *, service: bool = False, address: bool = True, read=_ABSENT, type="LoadBalancer") -> None:
        self.service, self.address, self.read, self.type = service, address, read, type
        self.applied: list[dict] = []
        self.deleted: list[tuple] = []

    def get(self, resource, *, output=None, **kwargs):
        assert kwargs["context"] == "k8s-demo"
        if resource != "service":  # the shared namespace and the GitHub Secret
            return _ABSENT
        if not self.service:
            return self.read
        return _ok("203.0.113.7\n") if "ingress" in output else _ok(self.type)

    def apply_from_manifest(self, manifest, **kwargs):
        document = json.loads(manifest)
        self.applied.append(document)
        self.service = self.service or document["kind"] == "Service"

    def wait(self, resource, **kwargs):
        return _ok() if self.address else _fail("timed out")

    def delete(self, resource, name, **kwargs):
        self.deleted.append((resource, name, kwargs["namespace"]))


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    names: dict[str, str] = {}

    def lookup(host, *_args, **_kwargs):
        if host not in names:
            raise socket.gaierror(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (names[host], 443))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return names


def _reserve(config, kubectl: _Kubectl) -> None:
    reserve_public_address(config, SimpleNamespace(kubectl=kubectl), _FACTS, env={})


@pytest.mark.parametrize("provider", [Provider.SCALEWAY, Provider.OVHCLOUD])
def test_the_first_deploy_gives_the_address_before_it_stops_on_the_github_secret(
    tmp_path: Path, provider: Provider, dns: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    kubectl = _Kubectl()
    config = published_access_config(tmp_path, provider)

    with pytest.raises(DeploymentPreconditionError, match="olf infra github connect"):
        platform.platform_up(config, SimpleNamespace(kubectl=kubectl), FakeCloudBackend(), _FACTS, env={})

    namespace, service = kubectl.applied
    assert namespace["metadata"]["labels"]["openlakeforge.io/scope"] == "shared"
    assert service["spec"]["type"] == "LoadBalancer"
    # What Helm checks before it takes over an object it did not create.
    assert service["metadata"]["labels"] == {"app.kubernetes.io/managed-by": "Helm"}
    assert service["metadata"]["annotations"] == {
        "meta.helm.sh/release-name": "traefik",
        "meta.helm.sh/release-namespace": "olf-system",
    }
    output = "".join(capsys.readouterr())
    assert "203.0.113.7" in output
    assert "set spec.access.base_domain to 203-0-113-7.sslip.io." in output


def test_an_existing_service_is_left_to_helm(tmp_path: Path, dns: dict[str, str], capsys) -> None:
    dns |= {"data.example.com": "203.0.113.7", "auth.data.example.com": "203.0.113.7"}
    kubectl = _Kubectl(service=True)

    _reserve(published_access_config(tmp_path, Provider.SCALEWAY), kubectl)

    assert kubectl.applied == []
    assert "sslip.io" not in "".join(capsys.readouterr())


@pytest.mark.parametrize("auth", [None, "198.51.100.1"], ids=["no-wildcard-record", "elsewhere"])
def test_a_domain_that_points_elsewhere_is_named(tmp_path: Path, dns: dict[str, str], capsys, auth) -> None:
    dns["data.example.com"] = "203.0.113.7"
    if auth:
        dns["auth.data.example.com"] = auth

    _reserve(published_access_config(tmp_path, Provider.SCALEWAY), _Kubectl(service=True))

    assert "does not point at it" in "".join(capsys.readouterr())


def test_no_address_and_an_unreadable_service_stop_the_deploy(tmp_path: Path, dns: dict[str, str]) -> None:
    config = published_access_config(tmp_path, Provider.OVHCLOUD)

    with pytest.raises(DeploymentPreconditionError, match="no public address after 600s"):
        _reserve(config, _Kubectl(address=False))

    unreadable = _Kubectl(read=_fail("Unable to connect to the server"))
    with pytest.raises(DeploymentPreconditionError, match="Unable to connect"):
        _reserve(config, unreadable)
    assert unreadable.applied == []  # an outage is not an absent Service


def test_a_stack_reached_through_a_forward_is_not_published_before_the_apply(
    tmp_path: Path, dns: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    kubectl = _Kubectl(service=True, type="ClusterIP", address=False)  # waiting for an address would raise

    _reserve(published_access_config(tmp_path, Provider.SCALEWAY), kubectl)

    assert kubectl.applied == []
    assert "exists only after this deploy" in "".join(capsys.readouterr())


def test_an_unpublished_domain_asks_for_no_load_balancer(tmp_path: Path) -> None:
    kubectl = _Kubectl()

    _reserve(unpublished_access_config(tmp_path, Provider.SCALEWAY), kubectl)

    assert kubectl.applied == []


def test_release_deletes_the_service_only_where_olf_deploys_traefik(tmp_path: Path) -> None:
    kubectl = _Kubectl()
    config = published_access_config(tmp_path, Provider.SCALEWAY)

    release_public_address(config, SimpleNamespace(kubectl=kubectl), _FACTS, env={})

    assert kubectl.deleted == [("service", "traefik", "olf-system")]
