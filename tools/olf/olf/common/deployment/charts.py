"""Provider-neutral Helm chart cache management.

Kept out of `olf.common.deployment.local`
so the AWS/Azure providers reuse it - the Dagster chart
ships a `values.schema.json` that rejects the OpenLakeForge values overlay,
so the cached package is re-packed without it.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tarfile
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from olf.common import log
from olf.common.chart_pins import CHART_DEFAULTS
from olf.common.deployment.context import DeploymentPaths
from olf.common.deployment.env_settings import env as _env_lookup
from olf.common.tooling.helm import Helm
from olf.common.tooling.retry import RetryPolicy


@dataclass(frozen=True)
class ChartRequest:
    display_name: str
    repo_name: str
    repo_url: str
    chart_ref: str
    version: str
    package_path: Path
    sha256: str | None = None
    # Named by `<CHART>_CHART_PACKAGE_PATH`: used as given and never downloaded into. Filling it would make the next
    # run read a downloaded file as the operator's, and a file that vanished after resolution would be replaced
    # unpinned.
    supplied: bool = False


@dataclass(frozen=True)
class CatalogChart:
    """An immutable third-party chart declaration from the component catalog."""

    name: str
    repository: str
    reference: str
    version: str
    sha256: str

    @classmethod
    def load(cls, catalog_path: Path, name: str) -> CatalogChart:
        try:
            catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
            value = catalog["components"]["helm"]["charts"][name]
        except (KeyError, OSError, TypeError, yaml.YAMLError) as exc:
            raise ValueError(f"chart {name!r} is not declared in {catalog_path}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"chart {name!r} in {catalog_path} must be a mapping")
        fields: dict[str, str] = {}
        for field in ("repository", "reference", "version", "sha256"):
            item = value.get(field)
            if not isinstance(item, str) or not item:
                raise ValueError(f"chart {name!r} in {catalog_path} has incomplete immutable metadata")
            fields[field] = item
        digest = fields["sha256"]
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError(f"chart {name!r} in {catalog_path} has an invalid SHA-256")
        return cls(name=name, **fields)

    def request(self, *, cache_root: Path, variant: str | None = None) -> ChartRequest:
        """`variant` disambiguates a chart's cached package name when the
        cache holds more than one derivative of the same upstream archive -
        Dagster's schema-stripped repack lives beside (never overwrites) a
        cache keyed only by the pristine upstream digest.
        """
        filename = f"{self.sha256}-{variant}.tgz" if variant else f"{self.sha256}.tgz"
        return ChartRequest(
            display_name=self.name,
            repo_name=self.reference.split("/", 1)[0],
            repo_url=self.repository,
            chart_ref=self.reference,
            version=self.version,
            package_path=cache_root / "helm" / filename,
            sha256=self.sha256,
        )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextlib.contextmanager
def _chart_cache_lock(request: ChartRequest) -> Iterator[None]:
    """Serialize one chart's shared-cache lifecycle across providers.

    Installed local, AWS, and Azure deployments deliberately share
    ``OLF_HOME/cache/helm``. Helm writes its downloaded archive with a
    chart/version filename before OpenLakeForge verifies and activates the
    content-addressed package, so locking only the final rename would still
    leave concurrent pulls and repacks racing. The per-package lock covers
    cache validation, download, verification, and publication while allowing
    unrelated charts to prepare concurrently.
    """
    import fcntl

    if request.supplied:
        # The operator's archive is read, never written; its directory may be read-only.
        yield
        return
    request.package_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = request.package_path.with_name(f".{request.package_path.name}.lock")
    with lock_path.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def prepare_cached_chart(
    request: ChartRequest,
    *,
    helm: Helm,
    paths: DeploymentPaths,
    env: Mapping[str, str],
    retry_policy: RetryPolicy,
) -> Path:
    with _chart_cache_lock(request):
        return _prepare_cached_chart(request, helm=helm, paths=paths, env=env, retry_policy=retry_policy)


def _prepare_cached_chart(
    request: ChartRequest,
    *,
    helm: Helm,
    paths: DeploymentPaths,
    env: Mapping[str, str],
    retry_policy: RetryPolicy,
) -> Path:
    repository_config = paths.helm_repository_config
    repository_cache = paths.helm_repository_cache
    if request.supplied:
        return _supplied_chart(request, helm=helm, paths=paths, env=env)

    cache_has_expected_digest = request.package_path.is_file() and (
        request.sha256 is None or _digest(request.package_path) == request.sha256
    )
    cache_has_valid_chart = (
        cache_has_expected_digest
        and helm.show_chart(
            request.package_path,
            repository_config=repository_config,
            repository_cache=repository_cache,
            env=env,
        ).ok
    )
    if cache_has_valid_chart:
        log.step(f"Using cached {request.display_name} Helm chart: {request.package_path}")
        return request.package_path

    request.package_path.unlink(missing_ok=True)

    log.step(f"Downloading {request.display_name} Helm chart {request.version} into local cache...")
    helm.repo_add(
        request.repo_name,
        request.repo_url,
        force_update=True,
        repository_config=repository_config,
        repository_cache=repository_cache,
        env=env,
        retry_policy=retry_policy,
    )
    helm.repo_update(
        repository_config=repository_config,
        repository_cache=repository_cache,
        env=env,
        retry_policy=retry_policy,
    )
    helm.pull(
        request.chart_ref,
        version=request.version,
        destination=paths.helm_cache_dir,
        repository_config=repository_config,
        repository_cache=repository_cache,
        env=env,
        retry_policy=retry_policy,
    )
    chart_name = request.chart_ref.rsplit("/", 1)[-1]
    downloaded = paths.helm_cache_dir / f"{chart_name}-{request.version}.tgz"
    if request.sha256 is not None and (not downloaded.is_file() or _digest(downloaded) != request.sha256):
        downloaded.unlink(missing_ok=True)
        raise ValueError(f"{request.display_name} chart digest does not match the component catalog")
    # `helm pull` names the archive after the chart; a content-addressed or overridden package path is elsewhere.
    if downloaded != request.package_path:
        request.package_path.parent.mkdir(parents=True, exist_ok=True)
        staged = request.package_path.with_name(f".{request.package_path.name}.{os.getpid()}.tmp")
        downloaded.replace(staged)
        os.replace(staged, request.package_path)
    return request.package_path


def _supplied_chart(request: ChartRequest, *, helm: Helm, paths: DeploymentPaths, env: Mapping[str, str]) -> Path:
    variable = f"{_env_slug(request.display_name)}_CHART_PACKAGE_PATH"
    readable = (
        request.package_path.is_file()
        and helm.show_chart(
            request.package_path,
            repository_config=paths.helm_repository_config,
            repository_cache=paths.helm_repository_cache,
            env=env,
        ).ok
    )
    if not readable:
        raise ValueError(
            f"{variable} names {request.package_path}, which is not a Helm chart archive. Put the chart there, "
            f"or unset {variable} to use the catalog's pinned chart."
        )
    log.step(f"Using the {request.display_name} Helm chart {variable} names: {request.package_path}")
    return request.package_path


def _derivative_digest_sidecar(package_path: Path) -> Path:
    return package_path.with_name(package_path.name + ".sha256")


def _cached_derivative_is_trustworthy(package_path: Path, upstream_sha256: str) -> bool:
    """A repacked derivative's own digest can never match the catalog pin
    (its content changed by stripping the schema), so cache-hit integrity
    is checked against a digest sidecar this function itself wrote when it
    created the file - not the catalog pin. Without this, a corrupted or
    replaced-but-still-Helm-parseable cached file in the writable shared
    cache would be reused indefinitely, since `helm show chart` only checks
    structural validity, not content.

    The sidecar also records the upstream digest the derivative was built
    from. A checkout's derivative path carries only the chart version, so a
    catalog pin that changes without a version change would otherwise reuse
    a derivative of the archive the catalog no longer names.
    """
    sidecar = _derivative_digest_sidecar(package_path)
    try:
        recorded = sidecar.read_text().split()
    except (OSError, UnicodeError):
        return False
    return recorded == [_digest(package_path), upstream_sha256]


def prepare_cached_dagster_chart_no_schema(
    request: ChartRequest,
    *,
    helm: Helm,
    paths: DeploymentPaths,
    env: Mapping[str, str],
    retry_policy: RetryPolicy,
) -> Path:
    with _chart_cache_lock(request):
        return _prepare_cached_dagster_chart_no_schema(
            request, helm=helm, paths=paths, env=env, retry_policy=retry_policy
        )


def _prepare_cached_dagster_chart_no_schema(
    request: ChartRequest,
    *,
    helm: Helm,
    paths: DeploymentPaths,
    env: Mapping[str, str],
    retry_policy: RetryPolicy,
) -> Path:
    """Cache the Dagster Helm chart with `values.schema.json` stripped.

    The upstream Dagster chart ships a schema that rejects the OpenLakeForge
    values overlay, so the cached package is untarred, has every
    `values.schema.json` deleted, and is re-packaged under `request.
    package_path` (distinct from the plain `helm pull` output name, since
    that name collides with `prepare_cached_chart`'s Dagster-less callers).

    When `request.sha256` is set (the catalog-pinned chart, in either run
    mode), the downloaded archive is verified against it *before* being
    unpacked and re-packaged - the repacked artifact's own digest can never
    match the catalog pin (its content changed), so this is the only point
    where the upstream chart's integrity can be checked at all. The
    transformed package itself is then re-verified on every future cache hit
    against a digest sidecar recorded when it was created (see
    `_cached_derivative_is_trustworthy`).
    """
    repository_config = paths.helm_repository_config
    repository_cache = paths.helm_repository_cache
    if request.supplied:
        return _supplied_chart(request, helm=helm, paths=paths, env=env)
    digest_sidecar = _derivative_digest_sidecar(request.package_path)

    cache_is_trustworthy = (
        request.package_path.is_file()
        and (request.sha256 is None or _cached_derivative_is_trustworthy(request.package_path, request.sha256))
        and helm.show_chart(
            request.package_path, repository_config=repository_config, repository_cache=repository_cache, env=env
        ).ok
    )
    if cache_is_trustworthy:
        log.step(f"Using cached Dagster Helm chart: {request.package_path}")
        return request.package_path

    request.package_path.unlink(missing_ok=True)
    digest_sidecar.unlink(missing_ok=True)

    chart_name = request.chart_ref.rsplit("/", 1)[-1]
    paths.work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dagster-chart.", dir=paths.work_root) as work_dir_str:
        work_dir = Path(work_dir_str)

        log.step(f"Downloading Dagster Helm chart {request.version} into local cache...")
        helm.repo_add(
            request.repo_name,
            request.repo_url,
            force_update=True,
            repository_config=repository_config,
            repository_cache=repository_cache,
            env=env,
            retry_policy=retry_policy,
        )
        helm.repo_update(
            repository_config=repository_config,
            repository_cache=repository_cache,
            env=env,
            retry_policy=retry_policy,
        )
        helm.pull(
            request.chart_ref,
            version=request.version,
            destination=work_dir,
            repository_config=repository_config,
            repository_cache=repository_cache,
            env=env,
            retry_policy=retry_policy,
        )

        downloaded = work_dir / f"{chart_name}-{request.version}.tgz"
        if request.sha256 is not None and (not downloaded.is_file() or _digest(downloaded) != request.sha256):
            raise ValueError(f"{request.display_name} chart digest does not match the component catalog")

        chart_dir = work_dir / chart_name
        with tarfile.open(downloaded, "r:gz") as bundle:
            bundle.extractall(work_dir, filter="data")
        for schema_file in chart_dir.rglob("values.schema.json"):
            schema_file.unlink()

        paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
        helm.package(chart_dir, destination=paths.helm_cache_dir, env=env)
        packaged_path = paths.helm_cache_dir / f"{chart_name}-{request.version}.tgz"
        request.package_path.parent.mkdir(parents=True, exist_ok=True)
        packaged_path.rename(request.package_path)
        if request.sha256 is not None:
            digest_sidecar.write_text(f"{_digest(request.package_path)} {request.sha256}\n")

    return request.package_path


def _env_slug(name: str) -> str:
    return name.upper().replace("-", "_")


TERRAFORM_VARIABLE_KEY: Mapping[str, str] = {
    "trino": "trino_chart_package_path",
    "dagster": "dagster_chart_package_path",
    "seaweedfs": "seaweedfs_chart_package_path",
    "polaris": "polaris_chart_package_path",
    "openmetadata": "openmetadata_chart_package_path",
    "openmetadata-dependencies": "openmetadata_deps_chart_package_path",
    "superset": "superset_chart_package_path",
    "traefik": "traefik_chart_package_path",
    "cert-manager": "cert_manager_chart_package_path",
}
"""Maps a catalog chart name to the Terraform variable each environment root
declares for it. `openmetadata-dependencies` breaks the `<name>_chart_package_path`
pattern because its Terraform module variable is `deps_chart_package_path`
(paired with the module's existing `deps_chart_version`, see
`modules/governance/openmetadata/variables.tf`), not a name derived from the
catalog key.
"""


def chart_version_variables(settings: Iterable[ChartSetting]) -> dict[str, str]:
    """`<name>_chart_version` for the releases that set `upgrade_install`, which must configure their version.

    Read from the archive: a version override or a supplied package decides it, not the module's default.
    """
    variables: dict[str, str] = {}
    for setting in settings:
        if setting.name not in ("openmetadata", "superset") or not setting.package_path.is_file():
            continue
        with tarfile.open(setting.package_path, "r:gz") as archive:
            # `<chart>/Chart.yaml`; a subchart's sits deeper.
            member = next(m for m in archive if m.name.count("/") == 1 and m.name.endswith("/Chart.yaml"))
            metadata = yaml.safe_load(archive.extractfile(member).read())  # type: ignore[union-attr]  # a file member
        variables[f"{setting.name}_chart_version"] = str(metadata["version"])
    return variables


@dataclass(frozen=True)
class ChartSetting:
    """A resolved, provider-agnostic chart ready for `prepare_chart`."""

    name: str
    repository_url: str
    chart_ref: str
    version: str
    package_path: Path
    sha256: str | None
    repack: bool
    variant: str | None
    supplied: bool = False

    def request(self) -> ChartRequest:
        return ChartRequest(
            display_name=self.name,
            repo_name=self.chart_ref.split("/", 1)[0],
            repo_url=self.repository_url,
            chart_ref=self.chart_ref,
            version=self.version,
            package_path=self.package_path,
            sha256=self.sha256,
            supplied=self.supplied,
        )


def resolve_chart_setting(
    name: str,
    environ: Mapping[str, str],
    *,
    helm_cache_dir: Path,
    cache_root: Path,
    catalog_path: Path,
    installed: bool,
) -> ChartSetting:
    """Resolve one catalog chart's settings, mirroring the `${VAR:-default}`
    fallback chain `local.config.ChartSettings`/`cloud.config.CloudChartSettings`
    each duplicated per chart before this helper existed.
    """
    default = CHART_DEFAULTS[name]
    slug = _env_slug(name)
    catalog_chart = CatalogChart.load(catalog_path, name) if catalog_path.is_file() else None
    version = _env_lookup(environ, f"{slug}_CHART_VERSION", catalog_chart.version if catalog_chart else default.version)
    fallback_filename = f"{name}-{version}-{default.variant}.tgz" if default.variant else f"{name}-{version}.tgz"
    # A version override has no catalog-addressed package: the pinned digest names the catalog version's archive,
    # so a cache hit there would deploy that version instead of failing verification for the requested one.
    default_package_path = (
        catalog_chart.request(cache_root=cache_root, variant=default.variant).package_path
        if installed and catalog_chart is not None and version == catalog_chart.version
        else helm_cache_dir / fallback_filename
    )
    fallback_repository = catalog_chart.repository if catalog_chart is not None else default.repository
    package_override = environ.get(f"{slug}_CHART_PACKAGE_PATH")
    return ChartSetting(
        name=name,
        repository_url=_env_lookup(environ, f"{slug}_CHART_REPOSITORY", fallback_repository),
        chart_ref=default.chart_ref,
        version=version,
        package_path=Path(package_override or default_package_path),
        # Verified in both run modes: a checkout is how CI and contributors deploy, so an unverified chart there
        # reaches a cluster just the same. Only a package the operator supplies is theirs to vouch for.
        sha256=catalog_chart.sha256 if catalog_chart is not None and not package_override else None,
        repack=default.repack,
        variant=default.variant,
        supplied=bool(package_override),
    )


def resolve_chart_settings(
    names: Iterable[str],
    environ: Mapping[str, str],
    *,
    helm_cache_dir: Path,
    cache_root: Path,
    catalog_path: Path,
    installed: bool,
) -> dict[str, ChartSetting]:
    return {
        name: resolve_chart_setting(
            name,
            environ,
            helm_cache_dir=helm_cache_dir,
            cache_root=cache_root,
            catalog_path=catalog_path,
            installed=installed,
        )
        for name in names
    }


def prepare_chart(
    setting: ChartSetting,
    *,
    helm: Helm,
    paths: DeploymentPaths,
    env: Mapping[str, str],
    retry_policy: RetryPolicy,
) -> Path:
    """Cache and verify one resolved chart, dispatching to the schema-stripping
    repack only for charts that declare it (currently Dagster alone)."""
    request = setting.request()
    if setting.repack:
        return prepare_cached_dagster_chart_no_schema(
            request, helm=helm, paths=paths, env=env, retry_policy=retry_policy
        )
    return prepare_cached_chart(request, helm=helm, paths=paths, env=env, retry_policy=retry_policy)
