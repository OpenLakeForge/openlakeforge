"""Cloud (AWS/Azure) port-forward target selection.

Unlike local (which discovers the running `dagster-webserver` pod by name),
cloud always targets the stable `svc/dagster-dagster-webserver` Service
directly.
"""

from __future__ import annotations

import dataclasses
import socket

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.infra.deployment.cloud.backend import CloudBackend
from olf.infra.deployment.cloud.config import CloudDeploymentConfig, deploys_traefik, forwards_traefik
from olf.infra.deployment.portforward import ForwardSpec, ForwardTarget

_BANNER_LINES: dict[str, str] = {
    "seaweedfs-s3": "  SeaweedFS S3:     http://localhost:9000",
    "polaris": "  Polaris API:      http://localhost:8181",
    "trino": "  Trino UI:         http://localhost:8080",
    "dagster": "  Dagster UI:       http://localhost:3000",
    "superset": "  Superset UI:      http://localhost:8088  (admin; password in Secret superset-credentials)",
    "openmetadata": (
        "  OpenMetadata UI:  http://localhost:8585  (admin@open-metadata.org; password in Secret openmetadata-admin)"
    ),
}


def ready_message(config: CloudDeploymentConfig) -> str | None:
    access = config.context.topology.access
    if access is None or not deploys_traefik(config.context):
        return None
    if not forwards_traefik(config.context):
        return f"OpenLakeForge is ready: https://{access.base_domain}"
    return f"OpenLakeForge is ready: http://{access.base_domain} (run `olf infra forward`)"


def require_bindable(port: int) -> None:
    """Fail with the fix, not a kubectl traceback, when 127.0.0.1:<port> is taken or needs root."""
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as error:
            raise DeploymentPreconditionError(
                f"cannot bind 127.0.0.1:{port} ({error.strerror}): stop whatever listens there, or run as root, or "
                f"`sudo sysctl net.ipv4.ip_unprivileged_port_start={port}`, then re-run."
            ) from error


def cloud_forward_spec(config: CloudDeploymentConfig, backend: CloudBackend, *, kube_context: str) -> ForwardSpec:
    shared = config.context.shared_namespace
    access = config.context.topology.access
    if access is not None and forwards_traefik(config.context):
        # Traefik routes every service by Host header (ADR 0013), so one forward replaces the per-service ones.
        # AWS and Azure read no `spec.access` and deploy no Traefik: they keep the per-service forwards.
        return ForwardSpec(
            targets=(ForwardTarget("traefik", "svc/traefik", 80, 80, namespace=shared),),
            namespace=config.namespace,
            context=kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            banner=(
                f"Forwarding Traefik (Ctrl-C to stop): http://{access.base_domain}",
                "  Binding 127.0.0.1:80 needs root or `sudo sysctl net.ipv4.ip_unprivileged_port_start=80`.",
            ),
        )
    # `forward_base_targets()` is platform-level infra (Trino, plus Azure's
    # SeaweedFS/Polaris) - always shared-namespace services, not stage-scoped
    # ones, so every target it returns is rewritten to carry that namespace.
    targets: list[ForwardTarget] = [
        *(dataclasses.replace(target, namespace=shared) for target in backend.forward_base_targets()),
        ForwardTarget("dagster", "svc/dagster-dagster-webserver", 3000, 80),
    ]
    if config.features.analytics_enabled:
        targets.append(ForwardTarget("superset", "svc/superset", 8088, 8088))
    if config.features.governance_enabled:
        targets.append(ForwardTarget("openmetadata", "svc/openmetadata", 8585, 8585, namespace=shared))

    banner = [f"Starting {backend.scope.upper()} POC port-forwards (Ctrl-C to stop all)..."]
    banner += [_BANNER_LINES[target.label] for target in targets]

    return ForwardSpec(
        targets=tuple(targets),
        namespace=config.namespace,
        context=kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        banner=tuple(banner),
    )
