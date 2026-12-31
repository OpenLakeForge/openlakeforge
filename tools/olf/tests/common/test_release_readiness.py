import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from olf.common.release import _readiness
from olf.common.release._manifest import load_catalog
from olf.common.release._stamp import stamp_superset_image

ROOT = Path(__file__).parents[4]


def test_check_images_digest_pinned_flags_missing_digest() -> None:
    catalog = {"components": {"images": {"bad": "python:3.12-slim"}}}
    result = _readiness._check_images_digest_pinned(catalog)
    assert not result.ok
    assert "bad" in result.detail


_VALID_TOOLCHAIN_ENTRY = {
    "version": "1.2.3",
    "platforms": {
        "darwin-amd64": "sha256:" + "a" * 64,
        "darwin-arm64": "sha256:" + "b" * 64,
        "linux-amd64": "sha256:" + "c" * 64,
        "linux-arm64": "sha256:" + "d" * 64,
    },
}


def _valid_toolchain_catalog() -> dict:
    return {
        "components": {
            "toolchain": {tool: dict(_VALID_TOOLCHAIN_ENTRY) for tool in ("terraform", "helm", "kubectl", "kind")}
        }
    }


def test_check_toolchain_pinned_passes_on_real_repo_catalog() -> None:
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    result = _readiness._check_toolchain_pinned(catalog)
    assert result.ok, result.detail


def test_check_toolchain_pinned_flags_missing_components_block() -> None:
    result = _readiness._check_toolchain_pinned({"components": {}})
    assert not result.ok
    assert "missing" in result.detail


def test_check_toolchain_pinned_flags_missing_tool() -> None:
    catalog = _valid_toolchain_catalog()
    del catalog["components"]["toolchain"]["kind"]
    result = _readiness._check_toolchain_pinned(catalog)
    assert not result.ok
    assert "kind" in result.detail


@pytest.mark.parametrize("malformed", [None, "1.0.0", 42, ["not", "a", "mapping"]])
def test_check_toolchain_pinned_flags_a_non_mapping_entry(malformed: object) -> None:
    """A present-but-malformed entry (e.g. `terraform: null`) must be
    flagged, not silently skipped - `build_spec()` would otherwise crash on
    `entry.get()` at runtime for a catalog this check already approved."""
    catalog = _valid_toolchain_catalog()
    catalog["components"]["toolchain"]["terraform"] = malformed
    result = _readiness._check_toolchain_pinned(catalog)
    assert not result.ok
    assert "terraform" in result.detail


def test_check_toolchain_pinned_rejects_latest_version() -> None:
    catalog = _valid_toolchain_catalog()
    catalog["components"]["toolchain"]["terraform"]["version"] = "latest"
    result = _readiness._check_toolchain_pinned(catalog)
    assert not result.ok
    assert "terraform" in result.detail


def test_check_toolchain_pinned_flags_missing_platform() -> None:
    catalog = _valid_toolchain_catalog()
    del catalog["components"]["toolchain"]["helm"]["platforms"]["linux-arm64"]
    result = _readiness._check_toolchain_pinned(catalog)
    assert not result.ok
    assert "helm" in result.detail
    assert "linux-arm64" in result.detail


def test_check_toolchain_pinned_flags_malformed_digest() -> None:
    catalog = _valid_toolchain_catalog()
    catalog["components"]["toolchain"]["kubectl"]["platforms"]["linux-amd64"] = "not-a-digest"
    result = _readiness._check_toolchain_pinned(catalog)
    assert not result.ok
    assert "kubectl" in result.detail
    assert "linux-amd64" in result.detail


def test_check_images_match_deployment_sources_passes_on_real_repo_catalog() -> None:
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    result = _readiness._check_images_match_deployment_sources(ROOT, catalog)
    assert result.ok, result.detail


def test_check_images_match_deployment_sources_flags_a_stale_catalog_digest(tmp_path: Path) -> None:
    """A Helm values file's digest changing without the matching catalog
    update must be caught -- neither _check_images_digest_pinned (validates
    only the catalog's own shape) nor check-components.sh's Helm-values loop
    (validates only that some digest is present) compares the two.
    """
    values_dir = tmp_path / "infra/helm/values/local"
    values_dir.mkdir(parents=True)
    (values_dir / "trino.yaml").write_text(
        'image:\n  repository: trinodb/trino\n  tag: "480@sha256:' + "b" * 64 + '"\n'
    )

    catalog = {"components": {"images": {"trino": "trinodb/trino:480@sha256:" + "a" * 64}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "trino" in result.detail
    assert "b" * 64 in result.detail


def test_check_images_match_deployment_sources_ignores_build_only_images() -> None:
    """project_code_base/superset_base are Dockerfile-only build inputs with
    no Helm values counterpart -- absence from infra/helm/values must not be
    flagged as drift.
    """
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    result = _readiness._check_images_match_deployment_sources(ROOT, catalog)
    assert result.ok, result.detail


_SUPERSET_BASE_REF = "apache/superset:6.1.0@sha256:" + "a" * 64


def _superset_source_checkout(tmp_path: Path) -> tuple[Path, dict]:
    """A checkout with a superset image source and a catalog that records its fingerprint."""
    images_dir = tmp_path / "images/superset"
    images_dir.mkdir(parents=True)
    (images_dir / "Dockerfile").write_text("FROM apache/superset:6.1.0\n")
    (images_dir / "extra_module.py").write_text("import trino_settings\n")
    catalog = {
        "components": {
            "images": {"superset_base": _SUPERSET_BASE_REF},
            "image_sources": {
                "superset": _readiness._image_source_fingerprint(
                    tmp_path, "superset", {"superset_base": _SUPERSET_BASE_REF}
                )
            },
        }
    }
    return tmp_path, catalog


def test_check_image_source_pins_passes_on_real_repo_catalog() -> None:
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    result = _readiness._check_image_source_pins(ROOT, catalog)
    assert result.ok, result.detail


def test_check_image_source_pins_flags_edited_source_without_repin(tmp_path: Path) -> None:
    """The regression: an edit to images/superset shipped without
    republishing the image, and a deploy of main crashed Superset on the
    ImportError. The recorded fingerprint is what makes the skew visible.
    """
    root, catalog = _superset_source_checkout(tmp_path)
    (root / "images/superset/other_module.py").write_text("import trino_settings\n")
    result = _readiness._check_image_source_pins(root, catalog)
    assert not result.ok
    assert "superset" in result.detail
    assert "image_sources_pending" in result.detail


def test_check_image_source_pins_ignores_a_readme_edit(tmp_path: Path) -> None:
    root, catalog = _superset_source_checkout(tmp_path)
    (root / "images/superset/README.md").write_text("documentation, not build context\n")
    result = _readiness._check_image_source_pins(root, catalog)
    assert result.ok, result.detail


def test_check_image_source_pins_flags_a_base_image_bump(tmp_path: Path) -> None:
    """The base image is a build input, so bumping its pin changes the built
    image; a catalog that keeps the old fingerprint is stale.
    """
    root, catalog = _superset_source_checkout(tmp_path)
    bumped = "apache/superset:6.1.0@sha256:" + "b" * 64
    catalog["components"]["images"]["superset_base"] = bumped
    result = _readiness._check_image_source_pins(root, catalog)
    assert not result.ok
    assert "superset" in result.detail


@pytest.mark.parametrize(
    "recorded",
    [None, 42, "not-a-digest", "sha256:tooshort"],
)
def test_check_image_source_pins_flags_a_missing_or_malformed_pin(tmp_path: Path, recorded: object) -> None:
    root, catalog = _superset_source_checkout(tmp_path)
    catalog["components"]["image_sources"]["superset"] = recorded
    result = _readiness._check_image_source_pins(root, catalog)
    assert not result.ok
    assert "components.image_sources.superset" in result.detail


def test_check_image_source_pins_flags_an_entry_without_a_fingerprint_scheme(tmp_path: Path) -> None:
    root, catalog = _superset_source_checkout(tmp_path)
    catalog["components"]["image_sources"]["trino"] = "sha256:" + "a" * 64
    result = _readiness._check_image_source_pins(root, catalog)
    assert not result.ok
    assert "no fingerprint scheme" in result.detail
    assert "trino" in result.detail


def _changed_source(tmp_path: Path) -> tuple[Path, dict, str, str]:
    """A checkout whose superset source moved on from the recorded pin: (root, catalog, recorded, current)."""
    root, catalog = _superset_source_checkout(tmp_path)
    recorded = catalog["components"]["image_sources"]["superset"]
    (root / "images/superset/other_module.py").write_text("import trino_settings\n")
    current = _readiness._image_source_fingerprint(root, "superset", {"superset_base": _SUPERSET_BASE_REF})
    return root, catalog, recorded, current


def test_check_image_source_pins_passes_when_the_change_is_recorded_as_pending(tmp_path: Path) -> None:
    root, catalog, _recorded, current = _changed_source(tmp_path)

    refused = _readiness._check_image_source_pins(root, catalog)
    assert not refused.ok
    assert f"'superset: {current}' under components.image_sources_pending" in refused.detail

    catalog["components"]["image_sources_pending"] = {"superset": current}
    result = _readiness._check_image_source_pins(root, catalog)
    assert result.ok, result.detail


@pytest.mark.parametrize(
    ("pending", "changed", "reason"),
    [
        ("sha256:" + "c" * 64, True, "does not match"),
        ("sha256:" + "c" * 64, False, "does not match"),
        ("recorded", True, "nothing is pending"),
        ("recorded", False, "nothing is pending"),
        (None, True, "does not match"),
    ],
)
def test_check_image_source_pins_flags_a_pending_entry_that_is_not_the_unpublished_source(
    tmp_path: Path, pending: str | None, changed: bool, reason: str
) -> None:
    if changed:
        root, catalog, _recorded, _current = _changed_source(tmp_path)
    else:
        root, catalog = _superset_source_checkout(tmp_path)
    if pending == "recorded":
        pending = catalog["components"]["image_sources"]["superset"]
    catalog["components"]["image_sources_pending"] = {"superset": pending}

    result = _readiness._check_image_source_pins(root, catalog)

    assert not result.ok
    assert reason in result.detail


def test_check_image_source_pins_flags_a_pending_entry_without_a_fingerprint_scheme(tmp_path: Path) -> None:
    root, catalog = _superset_source_checkout(tmp_path)
    catalog["components"]["image_sources_pending"] = {"trino": "sha256:" + "a" * 64}

    result = _readiness._check_image_source_pins(root, catalog)

    assert not result.ok
    assert "image_sources_pending entries with no fingerprint scheme: trino" in result.detail


def test_image_source_fingerprint_ignores_pycache(tmp_path: Path) -> None:
    """Importing a module from images/superset writes __pycache__ there on a dev machine; it is not build input."""
    root, _catalog = _superset_source_checkout(tmp_path)
    before = _readiness._image_source_fingerprint(root, "superset", {"superset_base": _SUPERSET_BASE_REF})
    cache = root / "images/superset/__pycache__"
    cache.mkdir()
    (cache / "extra_module.cpython-312.pyc").write_bytes(b"\x00compiled")
    after = _readiness._image_source_fingerprint(root, "superset", {"superset_base": _SUPERSET_BASE_REF})
    assert before == after


def test_a_release_stamped_example_image_is_not_flagged_as_unregistered() -> None:
    """The release workflow adds `project_code` to the catalog it packages; the check must still pass there."""
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    catalog["components"]["images"]["project_code"] = "ghcr.io/o/project-code:0.5.0-alpha.1@sha256:" + "a" * 64
    result = _readiness._check_images_match_deployment_sources(ROOT, catalog)
    assert result.ok, result.detail


def test_a_release_stamped_platform_api_image_is_not_flagged_as_unregistered() -> None:
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    catalog["components"]["images"]["platform_api"] = "ghcr.io/o/platform-api:0.5.0-alpha.1@sha256:" + "b" * 64
    result = _readiness._check_images_match_deployment_sources(ROOT, catalog)
    assert result.ok, result.detail


def test_check_images_match_deployment_sources_catches_a_tag_bump_the_catalog_missed(
    tmp_path: Path,
) -> None:
    """The scenario from the review: bumping a deployed image to a new tag
    AND digest (e.g. Trino 480 -> 481) without updating the catalog removes
    every occurrence of the catalog's old tag from the deployment source.
    Matching against a registered file/field (not a substring search for the
    old tag) still catches this -- it reads whatever the field currently
    contains, not what the catalog remembers.
    """
    values_dir = tmp_path / "infra/helm/values/local"
    values_dir.mkdir(parents=True)
    (values_dir / "trino.yaml").write_text(
        'image:\n  repository: trinodb/trino\n  tag: "481@sha256:' + "b" * 64 + '"\n'
    )

    catalog = {"components": {"images": {"trino": "trinodb/trino:480@sha256:" + "a" * 64}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "480" in result.detail
    assert "481" in result.detail


def test_check_images_match_deployment_sources_catches_a_repository_override(
    tmp_path: Path,
) -> None:
    """A mirror override with an unchanged tag and digest is still drift."""
    values_dir = tmp_path / "infra/helm/values/local"
    values_dir.mkdir(parents=True)
    digest = "a" * 64
    (values_dir / "polaris.yaml").write_text(
        'image:\n  repository: mirror.example.com/apache/polaris\n  tag: "1.4.0@sha256:' + digest + '"\n'
    )

    catalog = {"components": {"images": {"polaris": "apache/polaris:1.4.0@sha256:" + digest}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "apache/polaris" in result.detail
    assert "mirror.example.com/apache/polaris" in result.detail


def test_check_images_match_deployment_sources_requires_a_complete_split_reference(
    tmp_path: Path,
) -> None:
    """Split Helm values must pin the repository as well as tag and digest."""
    values_dir = tmp_path / "infra/helm/values/local"
    values_dir.mkdir(parents=True)
    digest = "a" * 64
    (values_dir / "trino.yaml").write_text('image:\n  tag: "480@sha256:' + digest + '"\n')

    catalog = {"components": {"images": {"trino": "trinodb/trino:480@sha256:" + digest}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "no complete image reference" in result.detail


def test_check_images_match_deployment_sources_flags_an_unregistered_image(tmp_path: Path) -> None:
    """A catalog image with no entry in _IMAGE_DEPLOYMENT_SOURCES or
    _BUILD_ONLY_IMAGES must fail loudly, not silently skip -- silently
    skipping is exactly how the tag-bump case above went unnoticed before.
    """
    catalog = {"components": {"images": {"brand_new_image": "example/new:1.0@sha256:" + "a" * 64}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "brand_new_image" in result.detail
    assert "no registered deployment source" in result.detail


def test_check_images_match_deployment_sources_flags_every_postgres_terraform_reference(
    tmp_path: Path,
) -> None:
    postgres_dir = tmp_path / "infra/terraform/modules/storage/postgresql"
    postgres_dir.mkdir(parents=True)
    rds_dir = tmp_path / "infra/terraform/modules/storage/rds-postgresql"
    rds_dir.mkdir(parents=True)
    postgres_ref = "postgres:16-alpine@sha256:" + "a" * 64
    stale_ref = "postgres:16-alpine@sha256:" + "b" * 64
    (postgres_dir / "workload.tf").write_text(f'image = "{postgres_ref}"\n')
    (postgres_dir / "bootstrap.tf").write_text(f'image = "{stale_ref}"\n')
    (rds_dir / "main.tf").write_text(f'image = "{postgres_ref}"\n')

    catalog = {"components": {"images": {"postgres": postgres_ref}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "postgres" in result.detail
    assert stale_ref in result.detail


def test_check_images_match_deployment_sources_flags_a_drifted_dagster_init_image(tmp_path: Path) -> None:
    postgres_dir = tmp_path / "infra/terraform/modules/storage/postgresql"
    postgres_dir.mkdir(parents=True)
    rds_dir = tmp_path / "infra/terraform/modules/storage/rds-postgresql"
    rds_dir.mkdir(parents=True)
    values_dir = tmp_path / "infra/helm/values/local"
    values_dir.mkdir(parents=True)
    postgres_ref = "postgres:16-alpine@sha256:" + "a" * 64
    for path in (postgres_dir / "workload.tf", postgres_dir / "bootstrap.tf", rds_dir / "main.tf"):
        path.write_text(f'image = "{postgres_ref}"\n')
    (values_dir / "dagster.yaml").write_text(
        f"postgresql:\n  image:\n    registry: docker.io\n    repository: library/postgres\n"
        f'    tag: "14.6@sha256:{"b" * 64}"\n'
    )

    catalog = {"components": {"images": {"postgres": postgres_ref}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "dagster.yaml pins 'docker.io/library/postgres:14.6@sha256:" in result.detail


def test_check_images_match_deployment_sources_reads_the_dagster_postgres_registry(tmp_path: Path) -> None:
    postgres_dir = tmp_path / "infra/terraform/modules/storage/postgresql"
    postgres_dir.mkdir(parents=True)
    rds_dir = tmp_path / "infra/terraform/modules/storage/rds-postgresql"
    rds_dir.mkdir(parents=True)
    values_dir = tmp_path / "infra/helm/values/local"
    values_dir.mkdir(parents=True)
    postgres_ref = "postgres:16-alpine@sha256:" + "a" * 64
    for path in (postgres_dir / "workload.tf", postgres_dir / "bootstrap.tf", rds_dir / "main.tf"):
        path.write_text(f'image = "{postgres_ref}"\n')
    catalog = {"components": {"images": {"postgres": postgres_ref}}}

    def dagster_values(registry: str) -> None:
        (values_dir / "dagster.yaml").write_text(
            f"postgresql:\n  image:\n    registry: {registry}\n    repository: library/postgres\n"
            f'    tag: "16-alpine@sha256:{"a" * 64}"\n'
        )

    dagster_values("docker.io")
    assert "dagster.yaml" not in _readiness._check_images_match_deployment_sources(tmp_path, catalog).detail

    dagster_values("mirror.example.com")
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)
    assert not result.ok
    assert "mirror.example.com/library/postgres" in result.detail


def test_check_images_match_deployment_sources_flags_bootstrap_image_drift(tmp_path: Path) -> None:
    polaris_dir = tmp_path / "infra/terraform/modules/catalog/polaris"
    polaris_dir.mkdir(parents=True)
    openmetadata_dir = tmp_path / "infra/terraform/modules/governance/openmetadata"
    openmetadata_dir.mkdir(parents=True)
    bootstrap_ref = "alpine/k8s:1.30.0@sha256:" + "a" * 64
    stale_ref = "alpine/k8s:1.30.0@sha256:" + "b" * 64
    (polaris_dir / "variables.tf").write_text(f'variable "bootstrap_job_image" {{\n  default = "{bootstrap_ref}"\n}}\n')
    (openmetadata_dir / "variables.tf").write_text(
        f'variable "bootstrap_job_image" {{\n  default = "{stale_ref}"\n}}\n'
    )

    catalog = {"components": {"images": {"k8s_bootstrap": bootstrap_ref}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "k8s_bootstrap" in result.detail
    assert stale_ref in result.detail


def test_check_images_match_deployment_sources_flags_polaris_admin_tool_drift(tmp_path: Path) -> None:
    polaris_dir = tmp_path / "infra/terraform/modules/catalog/polaris"
    polaris_dir.mkdir(parents=True)
    catalog_ref = "apache/polaris-admin-tool:1.4.0@sha256:" + "a" * 64
    stale_ref = "apache/polaris-admin-tool:1.4.0@sha256:" + "b" * 64
    (polaris_dir / "variables.tf").write_text(
        f'variable "metastore_bootstrap_job_image" {{\n  default = "{stale_ref}"\n}}\n'
    )

    catalog = {"components": {"images": {"polaris_admin_tool": catalog_ref}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "polaris_admin_tool" in result.detail
    assert stale_ref in result.detail


def test_check_images_match_deployment_sources_flags_chart_managed_image_drift(
    tmp_path: Path,
) -> None:
    helm_values = tmp_path / "infra/helm/values/local"
    helm_values.mkdir(parents=True)
    opensearch_ref = "opensearchproject/opensearch:3.3.2@sha256:" + "a" * 64
    stale_redis_ref = "docker.io/redis:7.0.10@sha256:" + "b" * 64
    (helm_values / "openmetadata-deps.yaml").write_text(
        f'opensearch:\n  image:\n    repository: opensearchproject/opensearch\n    tag: "3.3.2@sha256:{"a" * 64}"\n'
    )
    (helm_values / "superset.yaml").write_text(
        "redis:\n  image:\n    registry: docker.io\n    repository: redis\n"
        f'    tag: "7.0.10@sha256:{"b" * 64}"\n'
        "initImage:\n  repository: apache/superset\n"
        f'  tag: "dockerize@sha256:{"c" * 64}"\n'
    )

    catalog = {
        "components": {
            "images": {
                "opensearch": opensearch_ref,
                "superset_redis": "docker.io/redis:7.0.10@sha256:" + "d" * 64,
                "superset_init": "apache/superset:dockerize@sha256:" + "c" * 64,
            }
        }
    }
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "superset_redis" in result.detail
    assert stale_redis_ref in result.detail


def test_check_images_match_deployment_sources_flags_aws_postgres_reference_drift(
    tmp_path: Path,
) -> None:
    postgres_dir = tmp_path / "infra/terraform/modules/storage/postgresql"
    postgres_dir.mkdir(parents=True)
    rds_dir = tmp_path / "infra/terraform/modules/storage/rds-postgresql"
    rds_dir.mkdir(parents=True)
    postgres_ref = "postgres:16-alpine@sha256:" + "a" * 64
    stale_ref = "postgres:16-alpine@sha256:" + "b" * 64
    (postgres_dir / "main.tf").write_text(f'image = "{postgres_ref}"\n')
    (rds_dir / "main.tf").write_text(f'image = "{stale_ref}"\n')

    catalog = {"components": {"images": {"postgres": postgres_ref}}}
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)

    assert not result.ok
    assert "rds-postgresql/main.tf" in result.detail
    assert stale_ref in result.detail


def test_check_images_match_deployment_sources_requires_every_registered_image_in_catalog(
    tmp_path: Path,
) -> None:
    result = _readiness._check_images_match_deployment_sources(tmp_path, {"components": {"images": {}}})

    assert not result.ok
    assert "trino: registered deployment image is missing from the component catalog" in result.detail


def _write_chart_module(tmp_path: Path, module_path: str, *, version: str, deps_version: str | None = None) -> None:
    module_dir = tmp_path / "infra/terraform/modules" / module_path
    module_dir.mkdir(parents=True)
    body = f'variable "chart_version" {{\n  default = "{version}"\n}}\n'
    if deps_version is not None:
        body += f'variable "deps_chart_version" {{\n  default = "{deps_version}"\n}}\n'
    (module_dir / "variables.tf").write_text(body)


def test_chart_versions_match_deployment_wrappers_flags_version_drift(tmp_path: Path) -> None:
    _write_chart_module(tmp_path, "query/trino", version="9.9.9")

    result = _readiness._check_chart_versions_match_deployment_wrappers(tmp_path)

    assert not result.ok
    assert "trino: CHART_DEFAULTS version=" in result.detail
    assert "9.9.9" in result.detail


def test_chart_versions_match_deployment_wrappers_flags_terraform_only_chart(tmp_path: Path) -> None:
    _write_chart_module(tmp_path, "query/trino", version="1.42.2")
    _write_chart_module(tmp_path, "storage/not-a-catalog-chart", version="1.0.0")

    result = _readiness._check_chart_versions_match_deployment_wrappers(tmp_path)

    assert not result.ok
    assert "not-a-catalog-chart" in result.detail
    assert "no CHART_DEFAULTS entry" in result.detail


def test_chart_versions_match_deployment_wrappers_passes_on_real_repo() -> None:
    result = _readiness._check_chart_versions_match_deployment_wrappers(ROOT)
    assert result.ok, result.detail


def test_check_dockerfiles_pinned_passes_on_real_repo() -> None:
    result = _readiness._check_dockerfiles_pinned(ROOT)
    assert result.ok, result.detail


def test_check_dockerfiles_pinned_flags_unpinned_from(tmp_path: Path) -> None:
    images_dir = tmp_path / "images" / "demo"
    images_dir.mkdir(parents=True)
    (images_dir / "Dockerfile").write_text("FROM python:3.12-slim\n")
    result = _readiness._check_dockerfiles_pinned(tmp_path)
    assert not result.ok
    assert "Dockerfile" in result.detail


def test_check_actions_sha_pinned_flags_unpinned_action(tmp_path: Path) -> None:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "demo.yml").write_text("jobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n")
    result = _readiness._check_actions_sha_pinned(tmp_path, {"components": {"actions": {}}})
    assert not result.ok
    assert "actions/checkout@v4" in result.detail


def test_check_actions_sha_pinned_flags_uncataloged_pinned_action(tmp_path: Path) -> None:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    sha = "a" * 40
    (workflows / "demo.yml").write_text(f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{sha}\n")
    result = _readiness._check_actions_sha_pinned(tmp_path, {"components": {"actions": {}}})
    assert not result.ok
    assert "checkout" in result.detail


def test_check_actions_flags_a_mismatch_masked_by_a_later_cataloged_occurrence(tmp_path: Path) -> None:
    """A stale ref in one workflow must not be hidden by a cataloged ref in another.

    Collapsing occurrences into a dict keyed by action name let the later file win:
    'checks.yml' sorts before 'release.yml', so release.yml's cataloged SHA
    overwrote checks.yml's stale one and the gate passed.
    """
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    stale, cataloged = "b" * 40, "c" * 40
    (workflows / "checks.yml").write_text(f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{stale}\n")
    (workflows / "release.yml").write_text(f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{cataloged}\n")

    result = _readiness._check_actions_sha_pinned(
        tmp_path, {"components": {"actions": {"actions/checkout": cataloged}}}
    )

    assert not result.ok
    assert "checks.yml" in result.detail
    assert stale in result.detail


def test_check_actions_passes_when_every_occurrence_matches_the_catalog(tmp_path: Path) -> None:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    sha = "d" * 40
    for name in ("checks.yml", "release.yml"):
        (workflows / name).write_text(f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{sha}\n")

    result = _readiness._check_actions_sha_pinned(tmp_path, {"components": {"actions": {"actions/checkout": sha}}})

    assert result.ok
    assert "2 action reference(s)" in result.detail


def test_check_actions_flags_unused_catalog_entry(tmp_path: Path) -> None:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    sha = "d" * 40
    (workflows / "release.yml").write_text(f"jobs:\n  a:\n    steps:\n      - uses: actions/checkout@{sha}\n")

    result = _readiness._check_actions_sha_pinned(
        tmp_path,
        {
            "components": {
                "actions": {
                    "actions/checkout": sha,
                    "actions/cache": "e" * 40,
                }
            }
        },
    )

    assert not result.ok
    assert "unused entries" in result.detail
    assert "actions/cache" in result.detail


def test_run_release_check_passes_on_real_repo_catalog() -> None:
    report = _readiness.run_release_check(ROOT, tag="v0.9.0")
    assert report.ok, report.render()


def test_run_release_check_fails_on_tag_mismatch() -> None:
    report = _readiness.run_release_check(ROOT, tag="v9.9.9-alpha.9")
    assert not report.ok
    assert any("tag" in result.name for result in report.results if not result.ok)


def test_run_release_check_without_tag_only_validates_catalog_shape() -> None:
    report = _readiness.run_release_check(ROOT)
    version_result = next(r for r in report.results if "valid release semver" in r.name)
    assert version_result.ok


@pytest.mark.parametrize(("version", "ok"), [("0.7.0-beta.1", True), ("0.6.0-alpha.3", True), ("0.7.0-rc.1", False)])
def test_version_check_without_tag_validates_alpha_or_beta(version: str, ok: bool) -> None:
    result = _readiness._check_version_matches_tag({"distribution": {"version": version}}, None)
    assert result.ok is ok, result.detail


def test_check_python_package_versions_expects_pep440_beta(tmp_path: Path) -> None:
    for directory, name in {
        "tools/olf": "openlakeforge",
        "packages/core": "openlakeforge-core",
        "packages/lakehouse-services": "openlakeforge-lakehouse-services",
        "packages/runtime": "openlakeforge-runtime",
        "images/project-code": "openlakeforge-project-code",
    }.items():
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "0.7.0b1"\n')

    result = _readiness._check_python_package_versions(tmp_path, {"distribution": {"version": "0.7.0-beta.1"}})

    assert result.ok, result.detail
    assert result.detail == "0.7.0b1"


def test_release_workflow_disables_redundant_matrix_sbom_uploads() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    sbom_step = next(
        step
        for step in workflow["jobs"]["build"]["steps"]
        if str(step.get("uses", "")).startswith("anchore/sbom-action@")
    )

    assert sbom_step["with"]["upload-artifact"] is False


def test_release_bundle_ships_the_catalog_the_payload_job_stamped() -> None:
    """The bundle job's own checkout holds the unstamped catalog; the release asset must be the stamped one."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
    uploaded = next(
        step["with"]
        for step in jobs["python-packages"]["steps"]
        if step.get("with", {}).get("path") == "release/component-catalog.yaml"
    )
    downloaded = next(
        step["with"] for step in jobs["bundle"]["steps"] if step.get("with", {}).get("name") == uploaded["name"]
    )
    assemble = next(step["run"] for step in jobs["bundle"]["steps"] if step.get("id") == "assemble")

    assert f'cp {downloaded["path"]}/component-catalog.yaml "${{bundle_dir}}/component-catalog.yaml"' in assemble
    assert "cp release/component-catalog.yaml" not in assemble
    assert assemble.count('--catalog "${bundle_dir}/component-catalog.yaml"') == 2  # manifest and compatibility matrix


def test_the_release_pins_every_image_it_builds_where_a_deploy_reads_it(tmp_path: Path) -> None:
    """0.9.0 nearly shipped a new Superset image that its own package did not deploy."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
    built = [entry["image"] for entry in jobs["build"]["strategy"]["matrix"]["include"]]
    steps = {step.get("name"): step.get("run", "") for step in jobs["python-packages"]["steps"]}
    script = steps["Pin the published images in the payload"].replace("${{ needs.prepare.outputs.version }}", "9.9.9")
    assert "stamp-superset" in steps["Pin the published Superset image in the payload"]
    for folder in ("infra", "images"):
        shutil.copytree(ROOT / folder, tmp_path / folder, ignore=shutil.ignore_patterns(".terraform", "*.tfstate*"))
    (tmp_path / "release").mkdir()
    shutil.copy(ROOT / "release/component-catalog.yaml", tmp_path / "release")
    (tmp_path / "artifacts").mkdir()
    digests = {image: f"sha256:{index:064x}" for index, image in enumerate(built, start=1)}
    for image, digest in digests.items():
        reference = f"ghcr.io/openlakeforge/openlakeforge/{image}@{digest}\n"
        (tmp_path / f"artifacts/{image}.digest.txt").write_text(reference)

    subprocess.run(["bash", "-c", script], cwd=tmp_path, check=True)
    stamp_superset_image(tmp_path, f"ghcr.io/openlakeforge/openlakeforge/superset:9.9.9@{digests['superset']}")

    catalog = load_catalog(tmp_path / "release/component-catalog.yaml")
    expected = load_catalog(ROOT / "release/component-catalog.yaml")
    for image, digest in digests.items():
        pinned = f"ghcr.io/openlakeforge/openlakeforge/{image}:9.9.9@{digest}"
        expected["components"]["images"][image.replace("-", "_")] = pinned
    assert catalog == expected  # nothing else moved: `image_sources` has a `superset` key too
    values = "infra/helm/values/local/superset.yaml"
    before, after = (yaml.safe_load((root / values).read_text()) for root in (ROOT, tmp_path))
    before["image"]["tag"] = f"9.9.9@{digests['superset']}"
    assert after == before
    result = _readiness._check_images_match_deployment_sources(tmp_path, catalog)
    assert result.ok, result.detail


def test_release_cli_exposes_bundle_building_without_a_shell_wrapper() -> None:
    from typer.testing import CliRunner

    from olf.cli import app

    result = CliRunner().invoke(app, ["release", "--help"])

    assert result.exit_code == 0
    assert "build-bundle" in result.output


def test_check_python_package_versions_passes_on_real_repo() -> None:
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    result = _readiness._check_python_package_versions(ROOT, catalog)
    assert result.ok, result.detail


def test_check_python_package_versions_names_every_drifted_distribution(tmp_path: Path) -> None:
    published = {
        "tools/olf": ("openlakeforge", "0.5.0a1"),
        "packages/core": ("openlakeforge-core", "0.5.0a1"),
        "packages/lakehouse-services": ("openlakeforge-lakehouse-services", "0.4.0a1"),
        "packages/runtime": ("openlakeforge-runtime", "0.5.0a1"),
        "images/project-code": ("openlakeforge-project-code", "0.3.0"),
    }
    for directory, (name, version) in published.items():
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "{version}"\n')

    result = _readiness._check_python_package_versions(tmp_path, {"distribution": {"version": "0.5.0-alpha.1"}})

    assert not result.ok
    assert result.detail == (
        "packages/lakehouse-services/pyproject.toml version '0.4.0a1', expected '0.5.0a1'; "
        "images/project-code/pyproject.toml version '0.3.0', expected '0.5.0a1'"
    )


_FLOE_CATALOG = {"components": {"floe": {"floe-python": "0.9.0", "dagster-floe": "0.5.0"}}}


def _floe_fixture(tmp_path: Path, *, pinned: str) -> None:
    (tmp_path / "images/project-code").mkdir(parents=True)
    (tmp_path / "images/project-code/pyproject.toml").write_text(
        '[project]\nname = "x"\n'
        f'dependencies = ["dagster-floe[floe]==0.5.0", "floe-python=={pinned}", "dagster==1.13.7"]\n'
    )


def test_check_floe_pins_passes_when_image_matches_catalog(tmp_path: Path) -> None:
    _floe_fixture(tmp_path, pinned="0.9.0")
    assert _readiness._check_floe_pins(tmp_path, _FLOE_CATALOG).ok


def test_check_floe_pins_fails_when_image_pins_another_version(tmp_path: Path) -> None:
    _floe_fixture(tmp_path, pinned="0.8.1")
    result = _readiness._check_floe_pins(tmp_path, _FLOE_CATALOG)
    assert not result.ok
    assert result.detail == "floe-python: catalog '0.9.0', images/project-code/pyproject.toml '0.8.1'"


@pytest.mark.parametrize("missing", ["floe-python", "dagster-floe"])
def test_check_floe_pins_requires_both_catalog_entries(tmp_path: Path, missing: str) -> None:
    _floe_fixture(tmp_path, pinned="0.9.0")
    catalog = {"components": {"floe": {k: v for k, v in _FLOE_CATALOG["components"]["floe"].items() if k != missing}}}

    result = _readiness._check_floe_pins(tmp_path, catalog)

    assert not result.ok
    assert f"components.floe.{missing} is missing" in result.detail


def test_runtime_contract_check_passes_on_real_repo_catalog() -> None:
    assert _readiness._check_runtime_contract(load_catalog(ROOT / "release" / "component-catalog.yaml")).ok


def test_runtime_contract_check_fails_when_the_binding_surface_changed_without_a_decision() -> None:
    catalog = load_catalog(ROOT / "release" / "component-catalog.yaml")
    catalog["distribution"]["runtime_contract"]["binding_fingerprint"] = "sha256:" + "0" * 64

    result = _readiness._check_runtime_contract(catalog)

    assert not result.ok
    assert "bump distribution.runtime_contract.version" in result.detail


def test_runtime_contract_check_requires_the_current_version_to_be_accepted() -> None:
    catalog = load_catalog(ROOT / "release" / "component-catalog.yaml")
    catalog["distribution"]["runtime_contract"].update(version=2, accepts=[1])

    assert not _readiness._check_runtime_contract(catalog).ok


def test_check_catalog_manifests_passes_on_real_repo_catalog() -> None:
    assert _readiness._check_catalog_manifests(load_catalog(ROOT / "release/component-catalog.yaml")).ok


def test_check_catalog_manifests_flags_a_bad_sha_and_a_controller_image_off_the_manifest_version() -> None:
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    manifest = catalog["components"]["manifests"]["agent-sandbox"]
    manifest["sha256"] = "not-a-digest"
    catalog["components"]["images"]["agent_sandbox_controller"] = "registry.k8s.io/x:v0.0.1@sha256:" + "a" * 64

    result = _readiness._check_catalog_manifests(catalog)

    assert not result.ok
    assert "sha256 is not a SHA-256" in result.detail
    assert f"not tagged {manifest['version']!r}" in result.detail


def test_check_catalog_manifests_fails_on_a_manifest_entry_that_is_not_a_mapping() -> None:
    catalog = load_catalog(ROOT / "release/component-catalog.yaml")
    catalog["components"]["manifests"]["agent-sandbox"] = "v1.0.15"

    result = _readiness._check_catalog_manifests(catalog)

    assert not result.ok
    assert "agent-sandbox must be a mapping" in result.detail
