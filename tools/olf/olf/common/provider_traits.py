"""Per-provider facts that deployment and auth code branch on, kept as data.

A new provider is one more row here, not another `if provider == ...` branch that
sends it down the Azure path.
"""

from __future__ import annotations

from dataclasses import dataclass

from olf.common.profile import Provider

_PYTHON_BASE_IMAGE_DIGEST = "sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b"


@dataclass(frozen=True)
class ProviderTraits:
    cloud: bool  # deployed by `CloudProvider` with a cloud backend
    self_hosted_object_store: bool  # SeaweedFS runs in the cluster; false when the cloud's own store is used
    in_cluster_catalog: bool  # Polaris runs in the cluster; false when a managed catalog (Glue) is used
    default_python_base_image: str | None  # cloud providers only
    credential_env_prefixes: tuple[str, ...]  # env vars that select the cloud credential source
    platform_reuses_tfvars: bool  # the platform Terraform root takes the foundation's tfvars file
    own_registry: bool = True  # false: images go to an external registry, under the operator's own docker login


PROVIDER_TRAITS: dict[Provider, ProviderTraits] = {
    Provider.LOCAL: ProviderTraits(False, True, True, None, (), False),
    Provider.ONPREM: ProviderTraits(False, True, True, None, (), False),
    Provider.AWS: ProviderTraits(
        True,
        False,
        False,
        f"public.ecr.aws/docker/library/python:3.12.16-slim@{_PYTHON_BASE_IMAGE_DIGEST}",
        ("AWS_",),
        True,
    ),
    Provider.AZURE: ProviderTraits(
        True,
        True,
        True,
        f"python:3.12.16-slim@{_PYTHON_BASE_IMAGE_DIGEST}",
        ("ARM_", "AZURE_", "IDENTITY_", "MSI_"),
        False,
    ),
    Provider.SCALEWAY: ProviderTraits(
        True,
        False,
        True,
        f"public.ecr.aws/docker/library/python:3.12.16-slim@{_PYTHON_BASE_IMAGE_DIGEST}",
        ("SCW_",),
        False,
        own_registry=False,
    ),
    Provider.OVHCLOUD: ProviderTraits(
        True,
        False,
        True,
        f"public.ecr.aws/docker/library/python:3.12.16-slim@{_PYTHON_BASE_IMAGE_DIGEST}",
        ("OVH_",),
        False,
        own_registry=False,
    ),
}

CLOUD_PROVIDER_NAMES = tuple(p.value for p, t in PROVIDER_TRAITS.items() if t.cloud)


def provider_traits(provider: str) -> ProviderTraits:
    return PROVIDER_TRAITS[Provider(provider)]
