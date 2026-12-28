"""Traefik's public address, asked for before the platform is applied (Scaleway and OVHcloud).

The profile's `base_domain` and the GitHub App's callback both depend on it, so it has to exist first.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Mapping
from typing import Any

from olf.common import log
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment import kube_ops
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig, deploys_traefik, forwards_traefik

_SERVICE = "traefik"  # the release and its Service (modules/access/traefik)
_TIMEOUT = "600s"
_ADDRESSES = r'go-template={{range .status.loadBalancer.ingress}}{{if .ip}}{{.ip}}{{"\n"}}{{end}}{{end}}'


def _kube(config: CloudDeploymentConfig, facts: FoundationFacts, env: Mapping[str, str]) -> dict[str, Any]:
    return {"context": facts.kube_context, "kubeconfig": config.paths.kubeconfig_path, "env": env}


def _service_manifest(namespace: str) -> str:
    """The chart's LoadBalancer Service under the marks Helm adopts an existing object by, so the Traefik release takes
    it over in place and the address stays."""
    return json.dumps(
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": _SERVICE,
                "namespace": namespace,
                "labels": {"app.kubernetes.io/managed-by": "Helm"},
                "annotations": {
                    "meta.helm.sh/release-name": _SERVICE,
                    "meta.helm.sh/release-namespace": namespace,
                },
            },
            "spec": {
                "type": "LoadBalancer",
                "selector": {
                    "app.kubernetes.io/name": _SERVICE,
                    "app.kubernetes.io/instance": f"{_SERVICE}-{namespace}",
                },
                "ports": [
                    {"name": "web", "port": 80, "targetPort": "web"},
                    {"name": "websecure", "port": 443, "targetPort": "websecure"},
                ],
            },
        }
    )


def _resolves_to(host: str, addresses: list[str]) -> bool:
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except OSError:
        return False
    return not found.isdisjoint(addresses)


def reserve_public_address(
    config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
) -> None:
    """Make sure Traefik's LoadBalancer has its address, and say where the domain must point when it does not yet.

    Only a warning: this machine's DNS can lag or differ, and with ACME DNS-01 the names may come later."""
    access = config.context.topology.access
    if access is None or not deploys_traefik(config.context) or forwards_traefik(config.context):
        return
    namespace, kube = config.context.shared_namespace, _kube(config, facts, env)
    found = tools.kubectl.get(
        "service", name=_SERVICE, namespace=namespace, output="jsonpath={.spec.type}", check=False, **kube
    )
    if found.ok and found.stdout.strip() != "LoadBalancer":
        # Was reached through a forward. Publishing it now would expose a stack that may have no sign-in yet; the apply
        # changes the Service together with the perimeter.
        log.warn(
            f"This stack was not published yet, so its public address exists only after this deploy. Then point DNS A "
            f"records for {access.base_domain} and *.{access.base_domain} at the address `kubectl -n {namespace} get "
            f"service {_SERVICE}` shows, and deploy again."
        )
        return
    if not found.ok:
        if "NotFound" not in found.stderr:
            raise DeploymentPreconditionError(
                f"could not read Service '{_SERVICE}' in namespace '{namespace}': "
                f"{found.stderr.strip() or 'kubectl failed'}"
            )
        log.step("Asking the cloud for the platform's public address (a few minutes)...")
        kube_ops.ensure_shared_namespace(tools.kubectl, config.context, **kube)
        tools.kubectl.apply_from_manifest(_service_manifest(namespace), **kube)
    waited = tools.kubectl.wait(
        f"service/{_SERVICE}",
        for_condition="jsonpath={.status.loadBalancer.ingress[0].ip}",
        namespace=namespace,
        timeout=_TIMEOUT,
        check=False,
        **kube,
    )
    if not waited.ok:
        raise DeploymentPreconditionError(
            f"the LoadBalancer of Service '{_SERVICE}' in namespace '{namespace}' has no public address after "
            f"{_TIMEOUT}: {waited.stderr.strip()}. `kubectl -n {namespace} describe service {_SERVICE}` says why "
            "(often a quota); then re-run this deploy."
        )
    listed = tools.kubectl.get("service", name=_SERVICE, namespace=namespace, output=_ADDRESSES, **kube)
    addresses = listed.stdout.split()
    hosts = (access.base_domain, f"auth.{access.base_domain}")
    if all(_resolves_to(host, addresses) for host in hosts):
        log.info(f"{access.base_domain} points at the platform's public address, {addresses[0]}.")
        return
    log.warn(
        f"The platform's public address is {addresses[0]}, and {' or '.join(hosts)} does not point at it. "
        f"Before you go on, point DNS A records for {access.base_domain} and *.{access.base_domain} at it or, without "
        f"a domain of your own, set spec.access.base_domain to {addresses[0].replace('.', '-')}.sslip.io. "
        "Certificates and sign-in need it, and the GitHub App's callback uses it."
    )


def release_public_address(
    config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
) -> None:
    """Delete the Service a deploy made and no Traefik release took over: its LoadBalancer would outlive the cluster
    and stay billed. kubectl waits until the cloud has released it."""
    if not deploys_traefik(config.context):
        return
    tools.kubectl.delete("service", _SERVICE, namespace=config.context.shared_namespace, **_kube(config, facts, env))
