from __future__ import annotations

import io
import platform
import shutil
import tarfile
from pathlib import Path

import pytest
from _local_config_support import _PIN, _published_config, _write_full_catalog

from olf.common.deployment.charts import chart_version_variables
from olf.common.deployment.context import DeploymentContext, DeploymentFeatures, Profile
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.local.config import ImageSettings, LocalDeploymentConfig
from olf.common.profile import ProjectImageSpec, ProjectSpec


def test_full_profile_defaults(tmp_path: Path) -> None:
    context = DeploymentContext.local(repo_root=tmp_path, profile=Profile.FULL)

    config = LocalDeploymentConfig.from_environment({}, context=context)

    assert config.cluster.name == "openlakeforge-local"
    assert config.cluster.config_path == tmp_path / "infra/kind/local/kind-cluster.yaml"
    assert config.cluster.wait_timeout == "120s"
    assert config.cluster.reset_existing is False
    assert config.images.project_code_image == "ghcr.io/openlakeforge/openlakeforge/project-code:local"
    assert config.images.superset_image == "ghcr.io/openlakeforge/superset:local"
    assert config.images.project_code_pull_policy == "Never"
    assert config.charts["trino"].version == "1.45.0"
    assert config.charts["trino"].package_path == context.paths.helm_cache_dir / "trino-1.45.0.tgz"
    assert set(config.charts.settings) == {
        "trino",
        "dagster",
        "seaweedfs",
        "polaris",
        "openmetadata",
        "openmetadata-dependencies",
        "superset",
        "traefik",
        "cert-manager",
    }
    assert config.terraform.var_file is None
    assert config.terraform.apply_retry.max_attempts == 4
    assert config.terraform.apply_retry.delay_seconds == 20.0
    assert config.prefetch.pull_retry.max_attempts == 5
    assert config.prefetch.pull_retry.delay_seconds == 20.0
    assert config.force_foundation_down is False
    assert config.features.governance_enabled is True
    assert config.features.analytics_enabled is True


def test_a_stack_without_trino_requires_no_trino_chart(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.common.profile import ComputeEngine, QueryEngine

    context = DeploymentContext.local(repo_root=tmp_path, profile=Profile.SLIM)
    assert "trino" in LocalDeploymentConfig.from_environment({}, context=context).charts.required

    topology = replace(context.topology, query_engine=QueryEngine.DUCKDB, compute_engine=ComputeEngine.POLARS)
    context = replace(context, topology=topology, features=DeploymentFeatures.across_stages(topology))
    config = LocalDeploymentConfig.from_environment({}, context=context)

    assert "trino" not in config.charts.required
    assert "dagster" in config.charts.required


def test_the_slim_preset_needs_no_var_file(tmp_path: Path) -> None:
    """Capabilities travel in the resolved topology, not in a platform-owned
    tfvars file: a slim run passes no var file at all."""
    context = DeploymentContext.local(repo_root=tmp_path, profile=Profile.SLIM)

    config = LocalDeploymentConfig.from_environment({}, context=context)

    assert config.terraform.var_file is None
    assert config.features.governance_enabled is False
    assert config.features.analytics_enabled is False


def test_an_explicit_var_file_is_resolved_against_the_project(tmp_path: Path) -> None:
    context = DeploymentContext.local(repo_root=tmp_path, profile=Profile.SLIM)

    config = LocalDeploymentConfig.from_environment({}, context=context, var_file=Path("custom.tfvars"))

    assert config.terraform.var_file == tmp_path / "custom.tfvars"


def test_environment_overrides_are_honored(tmp_path: Path) -> None:
    context = DeploymentContext.local(repo_root=tmp_path)
    environ = {
        "PROJECT_CODE_IMAGE_REPOSITORY": "example.com/project-code",
        "PROJECT_CODE_IMAGE_TAG": "v1",
        "LOCAL_FOUNDATION_RESET": "true",
        "LOCAL_FOUNDATION_FORCE_DOWN": "true",
        "LOCAL_UP_RETRY_ATTEMPTS": "2",
        "LOCAL_UP_RETRY_DELAY_SECONDS": "5",
        "DOCKER_PULL_ATTEMPTS": "9",
    }

    config = LocalDeploymentConfig.from_environment(environ, context=context)

    assert config.images.project_code_image == "example.com/project-code:v1"
    assert config.cluster.reset_existing is True
    assert config.force_foundation_down is True
    assert config.terraform.apply_retry.max_attempts == 2
    assert config.terraform.apply_retry.delay_seconds == 5.0
    assert config.images.pull_retry.max_attempts == 9


def test_docker_retry_fallback_chain(tmp_path: Path) -> None:
    context = DeploymentContext.local(repo_root=tmp_path)

    default_config = LocalDeploymentConfig.from_environment({}, context=context)
    assert default_config.images.pull_retry.max_attempts == 3
    assert default_config.images.pull_retry.delay_seconds == 10.0

    generic_config = LocalDeploymentConfig.from_environment(
        {"DOCKER_REGISTRY_ATTEMPTS": "7", "DOCKER_REGISTRY_RETRY_DELAY_SECONDS": "3"}, context=context
    )
    assert generic_config.images.pull_retry.max_attempts == 7
    assert generic_config.images.pull_retry.delay_seconds == 3.0

    specific_config = LocalDeploymentConfig.from_environment(
        {"DOCKER_REGISTRY_ATTEMPTS": "7", "DOCKER_PULL_ATTEMPTS": "11"}, context=context
    )
    assert specific_config.images.pull_retry.max_attempts == 11


def test_installed_default_project_still_pins_the_catalog_chart_digest(tmp_path: Path) -> None:
    """Companion to the `command_env` regression: the quick start's
    `project_root == distribution_root` (bundled demo) must not read as
    "source mode". It previously did, so the installed CLI accepted whatever
    Trino chart Helm downloaded instead of verifying the catalog digest.
    """
    payload = tmp_path / "payload"
    digest = "a" * 64
    _write_full_catalog(payload, overrides={"trino": digest})
    context = DeploymentContext.local(
        repo_root=payload,
        distribution_root=payload,
        state_root=tmp_path / "state",
        work_root=tmp_path / "work",
        cache_root=tmp_path / "cache",
    )

    config = LocalDeploymentConfig.from_environment({}, context=context)

    assert config.charts["trino"].sha256 == digest
    assert config.charts["trino"].package_path == tmp_path / "cache/helm" / f"{digest}.tgz"


def test_installed_chart_version_override_does_not_reuse_the_catalog_addressed_package(tmp_path: Path) -> None:
    # The catalog digest names the catalog version's archive: a cache hit on that path would deploy it
    # instead of failing verification for the version the operator asked for.
    digest = "a" * 64
    _write_full_catalog(tmp_path / "payload", overrides={"trino": digest})
    context = DeploymentContext.local(
        repo_root=tmp_path / "payload",
        distribution_root=tmp_path / "payload",
        state_root=tmp_path / "state",
        work_root=tmp_path / "work",
        cache_root=tmp_path / "cache",
    )

    config = LocalDeploymentConfig.from_environment({"TRINO_CHART_VERSION": "0.0.1"}, context=context)

    assert config.charts["trino"].package_path.name == "trino-0.0.1.tgz"
    assert config.charts["trino"].sha256 == digest


def test_source_checkout_pins_chart_digests(tmp_path: Path) -> None:
    # A checkout is how CI and contributors deploy; an unverified chart there reaches the cluster just the same.
    _write_full_catalog(tmp_path, overrides={"trino": "a" * 64})
    context = DeploymentContext.local(repo_root=tmp_path)

    config = LocalDeploymentConfig.from_environment({}, context=context)

    assert config.charts["trino"].sha256 == "a" * 64


@pytest.mark.parametrize("installed", [False, True])
def test_an_explicit_chart_package_path_is_the_operators_archive(tmp_path: Path, installed: bool) -> None:
    # Not verified against the catalog, and (see test_deployment_charts) never downloaded into.
    _write_full_catalog(tmp_path, overrides={"trino": "a" * 64})
    roots = {"state_root": tmp_path / "state", "work_root": tmp_path / "work", "cache_root": tmp_path / "cache"}
    context = DeploymentContext.local(repo_root=tmp_path, **(roots if installed else {}))
    local_package = tmp_path / "my-trino.tgz"

    config = LocalDeploymentConfig.from_environment({"TRINO_CHART_PACKAGE_PATH": str(local_package)}, context=context)

    assert config.charts["trino"].package_path == local_package
    assert config.charts["trino"].sha256 is None
    assert config.charts["trino"].supplied is True
    assert config.charts["dagster"].supplied is False


def test_chart_version_variables_read_the_archive_not_the_requested_version(tmp_path: Path) -> None:
    # A supplied package decides the version; the subchart's Chart.yaml comes first and must not.
    package = tmp_path / "superset.tgz"
    with tarfile.open(package, "w:gz") as archive:
        for name, version in (("superset/charts/redis/Chart.yaml", "1.0.0"), ("superset/Chart.yaml", "9.9.9")):
            content = f"version: {version}\n".encode()
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    context = DeploymentContext.local(repo_root=tmp_path)
    config = LocalDeploymentConfig.from_environment({"SUPERSET_CHART_PACKAGE_PATH": str(package)}, context=context)

    assert chart_version_variables(config.charts.values()) == {"superset_chart_version": "9.9.9"}


def test_relative_local_var_file_resolves_against_the_writable_project(tmp_path: Path) -> None:
    """A relative `--var-file`/`LOCAL_TFVARS_FILE` is the user's own tfvars -
    for an installed deployment with `--project-root`, that file lives in
    the writable project, never inside the read-only distribution payload.
    Regression test: this used to resolve against distribution_root.
    """
    project = tmp_path / "project"
    distribution = tmp_path / "distribution"
    project.mkdir()
    distribution.mkdir()
    context = DeploymentContext.local(repo_root=project, distribution_root=distribution)

    config = LocalDeploymentConfig.from_environment({}, context=context, var_file=Path("custom.tfvars"))

    assert config.terraform.var_file == project / "custom.tfvars"


def test_relative_local_tfvars_file_env_var_resolves_against_the_writable_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    distribution = tmp_path / "distribution"
    project.mkdir()
    distribution.mkdir()
    context = DeploymentContext.local(repo_root=project, distribution_root=distribution)

    config = LocalDeploymentConfig.from_environment({"LOCAL_TFVARS_FILE": "custom.tfvars"}, context=context)

    assert config.terraform.var_file == project / "custom.tfvars"


def test_a_user_var_file_resolves_against_the_project_not_the_payload(tmp_path: Path) -> None:
    """A user-provided tfvars file lives in the writable project; the
    distribution payload is read-only and owns no var file of its own."""
    project = tmp_path / "project"
    distribution = tmp_path / "distribution"
    project.mkdir()
    distribution.mkdir()
    context = DeploymentContext.local(repo_root=project, distribution_root=distribution, profile=Profile.SLIM)

    config = LocalDeploymentConfig.from_environment({"LOCAL_TFVARS_FILE": "custom.tfvars"}, context=context)

    assert config.terraform.var_file == project / "custom.tfvars"


@pytest.fixture(autouse=True)
def _amd64(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")


def test_no_customer_project_deploys_the_published_example_by_digest(tmp_path: Path) -> None:
    images = _published_config(tmp_path).images

    assert images.project_code_published
    assert images.project_code_image == _PIN
    assert images.project_code_pull_policy == "IfNotPresent"


def test_a_customer_project_never_deploys_the_example(tmp_path: Path) -> None:
    declared = ProjectSpec(image=ProjectImageSpec(repository="localhost:5001/acme/code"))
    for images in (
        _published_config(tmp_path, project=declared).images,
        _published_config(tmp_path, {"PROJECT_CODE_IMAGE_REPOSITORY": "localhost:5001/acme/code"}).images,
        _published_config(tmp_path, {"PROJECT_CODE_IMAGE_TAG": "dev"}).images,
    ):
        assert not images.project_code_published
        assert images.project_code_pull_policy == "Never"
        assert "@sha256:" not in images.project_code_image


def test_edits_to_the_writable_project_are_never_replaced_by_the_example(tmp_path: Path) -> None:
    bundled = tmp_path / "lakehouse_code"
    bundled.mkdir()
    (bundled / "definitions.py").write_text("defs = 1\n")
    project = tmp_path / "work"
    shutil.copytree(bundled, project / "lakehouse_code")
    (project / "lakehouse_code" / "__pycache__").mkdir()
    (project / "lakehouse_code" / "__pycache__" / "x.pyc").write_bytes(b"cache")

    assert _published_config(tmp_path, project_root=project).images.project_code_published

    (project / "lakehouse_code" / "new_product.py").write_text("edited = 1\n")
    assert not _published_config(tmp_path, project_root=project).images.project_code_published


def test_a_spark_profile_builds_the_example_itself(tmp_path: Path) -> None:
    """The published image does not install Spark, so its code servers would refuse the engine."""
    from olf.common.profile import ComputeEngine

    assert not _published_config(tmp_path, compute_engine=ComputeEngine.SPARK).images.project_code_published


def test_a_non_amd64_machine_builds_the_example_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "machine", lambda: "arm64")

    assert not _published_config(tmp_path).images.project_code_published


def test_a_pin_without_a_digest_fails_clearly() -> None:
    with pytest.raises(DeploymentPreconditionError, match="no digest"):
        ImageSettings.from_environment({}, published="ghcr.io/o/project-code:0.5.0-alpha.1")


def _edited_project(tmp_path: Path) -> Path:
    (tmp_path / "lakehouse_code").mkdir()
    (tmp_path / "lakehouse_code" / "definitions.py").write_text("defs = 1\n")
    project = tmp_path / "acme"
    (project / "lakehouse_code").mkdir(parents=True)
    (project / "lakehouse_code" / "definitions.py").write_text("acme = 1\n")
    return project


def test_the_profile_image_repository_is_where_the_project_builds_and_deploys(tmp_path: Path) -> None:
    declared = ProjectSpec(image=ProjectImageSpec(repository="ghcr.io/acme/acme-lakehouse-code"))
    # The profile outranks the environment, as `resolve_project` documents.
    environ = {"PROJECT_CODE_IMAGE_REPOSITORY": "ghcr.io/someone-else/code"}

    images = _published_config(tmp_path, environ, project=declared, project_root=_edited_project(tmp_path)).images

    assert images.project_code_build_image == "ghcr.io/acme/acme-lakehouse-code:local"
    assert images.project_code_image == "ghcr.io/acme/acme-lakehouse-code:local"
    assert not images.project_code_needs_repository


def test_the_environment_names_the_repository_when_the_profile_does_not(tmp_path: Path) -> None:
    environ = {"PROJECT_CODE_IMAGE_REPOSITORY": "ghcr.io/acme/code"}

    images = _published_config(tmp_path, environ, project_root=_edited_project(tmp_path)).images

    assert images.project_code_build_image == "ghcr.io/acme/code:local"
    assert not images.project_code_needs_repository


def test_edited_code_without_a_repository_is_flagged_but_the_example_is_not(tmp_path: Path) -> None:
    edited = _published_config(tmp_path, project_root=_edited_project(tmp_path)).images
    example = _published_config(tmp_path).images

    assert edited.project_code_needs_repository
    assert not example.project_code_needs_repository
