"""`spec.access` as the shared `s3-cloud` root's inputs (Scaleway and OVHcloud)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from olf.common.deployment.context import identity_variables
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.project_code import release_stamped_image
from olf.common.source_images import platform_api_source_image
from olf.infra.deployment.cloud.config import CloudDeploymentConfig

# Overrides the platform API image olf would deploy.
PLATFORM_API_IMAGE_ENV = "PLATFORM_API_IMAGE"


def pinned_platform_api_image(distribution_root: Path, environ: Mapping[str, str]) -> str | None:
    """`PLATFORM_API_IMAGE`, else the digest a release stamped into its catalog, else in a source checkout the image
    named after its sources (ADR 0021, decision 1)."""
    return (
        environ.get(PLATFORM_API_IMAGE_ENV)
        or release_stamped_image(distribution_root, "platform_api")
        or platform_api_source_image(distribution_root)
    )


def access_variables(config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
    """Absent `spec.access`, only the image: the root deploys no ingress, but the alert evaluator still runs from it."""
    access = config.context.topology.access
    variables: dict[str, str] = {}
    image = pinned_platform_api_image(config.context.paths.distribution_root, environ)
    if image:
        variables["platform_api_image"] = str(image)
    if access is None:
        return variables
    variables |= {"access_base_domain": access.base_domain, "access_tls": access.tls}
    if not access.portal_enabled:
        variables["access_portal_enabled"] = "false"
    if access.acme_email:
        variables["access_acme_email"] = access.acme_email
    if access.acme_dns01:
        variables["access_acme_dns01"] = json.dumps(
            {
                "provider": access.acme_dns01.provider,
                "secret_name": access.acme_dns01.secret_name,
                "secret_key": access.acme_dns01.secret_key,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    # The profile refuses an issuer without a published `spec.access`, so these never reach an unpublished root.
    variables |= identity_variables(config.context)
    # `traefik_chart_package_path` rides with the other charts: `spec.access` adds Traefik to the chart set.
    return variables


def require_platform_api_image(config: CloudDeploymentConfig, variables: Mapping[str, str]) -> None:
    """Apply only: destroy reaches Terraform without an image, so a deployment made without one can still go."""
    access = config.context.topology.access
    if access is None or "platform_api_image" in variables:
        return
    raise DeploymentPreconditionError(
        f"spec.access deploys the platform API, but no image is named: set {PLATFORM_API_IMAGE_ENV}. "
        "No release stamped one into the catalog, and no source checkout is there whose sources could name one."
    )
