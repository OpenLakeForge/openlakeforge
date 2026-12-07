from __future__ import annotations

import pytest

from olf.common.provider_traits import CLOUD_PROVIDER_NAMES, provider_traits

_DIGEST = "sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b"


@pytest.mark.parametrize(
    ("provider", "cloud", "object_store", "catalog", "base_image", "prefixes", "tfvars"),
    [
        ("aws", True, False, False, f"public.ecr.aws/docker/library/python:3.12.16-slim@{_DIGEST}", ("AWS_",), True),
        (
            "azure",
            True,
            True,
            True,
            f"python:3.12.16-slim@{_DIGEST}",
            ("ARM_", "AZURE_", "IDENTITY_", "MSI_"),
            False,
        ),
        (
            "scaleway",
            True,
            False,
            True,
            f"public.ecr.aws/docker/library/python:3.12.16-slim@{_DIGEST}",
            ("SCW_",),
            False,
        ),
        (
            "ovhcloud",
            True,
            False,
            True,
            f"public.ecr.aws/docker/library/python:3.12.16-slim@{_DIGEST}",
            ("OVH_",),
            False,
        ),
    ],
)
def test_cloud_provider_traits(provider, cloud, object_store, catalog, base_image, prefixes, tfvars) -> None:
    traits = provider_traits(provider)
    assert (
        traits.cloud,
        traits.self_hosted_object_store,
        traits.in_cluster_catalog,
        traits.default_python_base_image,
        traits.credential_env_prefixes,
        traits.platform_reuses_tfvars,
    ) == (cloud, object_store, catalog, base_image, prefixes, tfvars)


def test_cloud_provider_names_exclude_local() -> None:
    assert CLOUD_PROVIDER_NAMES == ("aws", "azure", "scaleway", "ovhcloud")
