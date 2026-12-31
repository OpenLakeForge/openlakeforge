from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from _cloud_support import published_access_config, unpublished_access_config

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import AcmeDns01Spec, Provider
from olf.infra.deployment.cloud.access import access_variables, require_platform_api_image
from olf.infra.deployment.cloud.config import CloudDeploymentConfig

_PINNED = "ghcr.io/acme/platform-api:1.0.0@sha256:" + "a" * 64


def _stamp_catalog(root: Path) -> None:
    catalog = root / "release/component-catalog.yaml"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(f"components:\n  images:\n    platform_api: {_PINNED}\n")


@pytest.mark.parametrize("provider", [Provider.SCALEWAY, Provider.OVHCLOUD])
def test_the_release_catalog_pin_is_the_platform_api_image(tmp_path: Path, provider: Provider) -> None:
    config = unpublished_access_config(tmp_path, provider)  # reads the chart catalog, so stamp after
    _stamp_catalog(tmp_path)

    variables = access_variables(config, {})

    assert variables["platform_api_image"] == _PINNED


def test_platform_api_image_env_overrides_the_catalog(tmp_path: Path) -> None:
    config = unpublished_access_config(tmp_path, Provider.SCALEWAY)
    _stamp_catalog(tmp_path)

    variables = access_variables(config, {"PLATFORM_API_IMAGE": "ghcr.io/acme/api:2"})

    assert variables["platform_api_image"] == "ghcr.io/acme/api:2"


def test_access_without_an_image_fails_closed_naming_the_override(tmp_path: Path) -> None:
    config = unpublished_access_config(tmp_path, Provider.SCALEWAY)

    with pytest.raises(DeploymentPreconditionError, match="PLATFORM_API_IMAGE.*no source checkout"):
        require_platform_api_image(config, access_variables(config, {}))


def test_destroy_variables_need_no_platform_api_image(tmp_path: Path) -> None:
    # Destroy builds the same access variables; a deployment made without an image can still be torn down.
    assert "platform_api_image" not in access_variables(unpublished_access_config(tmp_path, Provider.SCALEWAY), {})


def test_a_published_origin_fails_closed_without_an_image(tmp_path: Path) -> None:
    config = published_access_config(tmp_path, Provider.SCALEWAY)

    with pytest.raises(DeploymentPreconditionError, match="PLATFORM_API_IMAGE"):
        require_platform_api_image(config, access_variables(config, {}))


def test_without_access_there_is_no_image_and_no_error(tmp_path: Path) -> None:
    config = unpublished_access_config(tmp_path, Provider.SCALEWAY)
    context = replace(config.context, topology=replace(config.context.topology, access=None))

    assert access_variables(CloudDeploymentConfig.from_environment({}, context=context), {}) == {}


def test_without_access_the_image_still_reaches_the_alert_evaluator(tmp_path: Path) -> None:
    config = unpublished_access_config(tmp_path, Provider.SCALEWAY)
    context = replace(config.context, topology=replace(config.context.topology, access=None))

    variables = access_variables(
        CloudDeploymentConfig.from_environment({}, context=context), {"PLATFORM_API_IMAGE": "ghcr.io/acme/api:2"}
    )
    assert variables == {"platform_api_image": "ghcr.io/acme/api:2"}


@pytest.mark.parametrize("provider", [Provider.SCALEWAY, Provider.OVHCLOUD])
def test_the_portal_input_is_sent_only_when_the_profile_turns_it_off(tmp_path: Path, provider: Provider) -> None:
    config = unpublished_access_config(tmp_path, provider)

    def variables(portal_enabled: bool) -> dict[str, str]:
        access = replace(config.context.topology.access, portal_enabled=portal_enabled)
        context = replace(config.context, topology=replace(config.context.topology, access=access))
        return access_variables(CloudDeploymentConfig.from_environment({}, context=context), {})

    assert "access_portal_enabled" not in variables(True)
    assert variables(False)["access_portal_enabled"] == "false"


def _with_dns01(config: CloudDeploymentConfig) -> CloudDeploymentConfig:
    access = replace(config.context.topology.access, acme_dns01=AcmeDns01Spec("cloudflare-api-token", "api-token"))
    context = replace(config.context, topology=replace(config.context.topology, access=access))
    return CloudDeploymentConfig.from_environment({}, context=context)


@pytest.mark.parametrize("provider", [Provider.SCALEWAY, Provider.OVHCLOUD])
def test_acme_dns01_reaches_the_root_as_names_only_and_is_absent_without_it(tmp_path: Path, provider: Provider) -> None:
    published = published_access_config(tmp_path, provider)

    assert "access_acme_dns01" not in access_variables(published, {})
    assert json.loads(access_variables(_with_dns01(published), {})["access_acme_dns01"]) == {
        "provider": "cloudflare",
        "secret_name": "cloudflare-api-token",
        "secret_key": "api-token",
    }


def test_a_source_checkout_without_a_stamped_digest_deploys_the_image_of_its_sources(tmp_path: Path) -> None:
    config = unpublished_access_config(tmp_path, Provider.SCALEWAY)  # reads the chart catalog, so write after
    (tmp_path / "images/platform-api").mkdir(parents=True)
    (tmp_path / "images/platform-api/Dockerfile").write_text("FROM base\n")
    catalog = tmp_path / "release/component-catalog.yaml"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text("components:\n  images:\n    project_code_base: python:3\n")

    assert "platform_api_image" not in access_variables(config, {})  # not a checkout: nothing to name it after

    (tmp_path / ".git").mkdir()
    named = access_variables(config, {})["platform_api_image"]
    assert re.fullmatch(r"ghcr\.io/openlakeforge/openlakeforge/platform-api:src-[0-9a-f]{12}", named)

    catalog.write_text(f"components:\n  images:\n    platform_api: {_PINNED}\n")
    assert access_variables(config, {})["platform_api_image"] == _PINNED
    override = {"PLATFORM_API_IMAGE": "ghcr.io/acme/api:2"}
    assert access_variables(config, override)["platform_api_image"] == "ghcr.io/acme/api:2"
