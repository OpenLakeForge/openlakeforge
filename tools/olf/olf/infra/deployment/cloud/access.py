"""`spec.access` as the shared `s3-cloud` root's inputs (Scaleway and OVHcloud; #1673)."""

from __future__ import annotations

from collections.abc import Mapping

from olf.common.deployment.context import identity_variables
from olf.infra.deployment.cloud.config import CloudDeploymentConfig

# No release has published the platform API image, so an operator names one; without it the root deploys no API.
PLATFORM_API_IMAGE_ENV = "PLATFORM_API_IMAGE"


def access_variables(config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
    """Absent `spec.access`, nothing: the root deploys no ingress and the stack is reached by per-service forwards."""
    access = config.context.topology.access
    if access is None:
        return {}
    variables = {"access_base_domain": access.base_domain, "access_tls": access.tls}
    if access.acme_email:
        variables["access_acme_email"] = access.acme_email
    # The profile refuses an issuer without a published `spec.access`, so these never reach an unpublished root.
    variables |= identity_variables(config.context)
    if image := environ.get(PLATFORM_API_IMAGE_ENV):
        variables["platform_api_image"] = image
    # `traefik_chart_package_path` rides with the other charts: `spec.access` adds Traefik to the chart set.
    return variables
