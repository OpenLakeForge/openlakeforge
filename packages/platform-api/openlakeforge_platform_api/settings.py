"""Deployment settings, read once at startup from the JSON file Terraform mounts."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from openlakeforge_platform_api.permissions import SERVICE_CALLERS


class SettingsError(ValueError):
    """The settings file is missing a field or contradicts itself; the API refuses to start."""


@dataclass(frozen=True)
class LogArchiveSetting:
    """Where one stage's archiver writes, and the namespace it archives.

    The namespace is fixed here, never taken from a request: the stage in the
    path is what the permission matrix checks, so it alone decides what is read.
    """

    base_uri: str
    namespace: str


@dataclass(frozen=True)
class QueryEndpointSetting:
    """One stage's Trino: the statement endpoint and the catalog the API names in every query.

    The catalog is fixed here, never taken from a request: the stage in the path is what the permission matrix
    checks, so it alone decides which catalog a person's SQL reaches.
    """

    statement_url: str
    catalog: str


@dataclass(frozen=True)
class QueryGatewaySetting:
    """One stage's DuckDB query gateway, and the Polaris catalog the API lists schemas and tables from.

    The gateway has no listing routes, so the API asks Polaris's Iceberg REST API itself, as the person. Both URLs
    and the warehouse are fixed here, never taken from a request, like `QueryEndpointSetting.catalog`.
    """

    url: str
    catalog_url: str
    catalog: str


@dataclass(frozen=True)
class ServiceCallerSetting:
    """The one ServiceAccount a service principal may authenticate as (ADR 0021, decision 3)."""

    namespace: str
    service_account: str


@dataclass(frozen=True)
class Settings:
    """The identity.oidc fields the API validates tokens against (ADR 0014), the enabled stages, and service endpoints.

    `precedence` and `role_mapping` are the contract's, rendered from
    release/identity-roles.yaml and the profile; the API holds no copy of its own.
    Dagster runs one webserver per stage, so its GraphQL URL is keyed by stage,
    as is each stage's log archive; OpenMetadata is shared. A service with no
    endpoint here is answered as not configured rather than refusing the API's
    start. The object-store key comes from the environment (AWS_ACCESS_KEY_ID,
    AWS_SECRET_ACCESS_KEY), mounted from a Secret, never from this file.
    """

    issuer_url: str
    audiences: tuple[str, ...]
    role_claim: str
    role_mapping: Mapping[str, tuple[str, ...]]
    precedence: tuple[str, ...]
    stages: tuple[str, ...]
    ca_file: str | None = None
    # Where the issuer's keys are fetched from, in place of OIDC discovery at issuer_url. `iss` is still compared
    # with issuer_url as a string, so the issuer's public URL need not be reachable from the pod.
    jwks_url: str | None = None
    dagster_graphql_urls: Mapping[str, str] = field(default_factory=dict)
    openmetadata_url: str | None = None
    # Each stage's catalog database as OpenMetadata names it, `<service>.lakehouse_<stage>`: the root of the FQNs of
    # the stage's tables. A stage left out has no table lookup, and says so instead of guessing a service name.
    openmetadata_databases: Mapping[str, str] = field(default_factory=dict)
    log_archives: Mapping[str, LogArchiveSetting] = field(default_factory=dict)
    # The shared platform namespace's archive, under no stage; read with the same key. None: no platform logs here.
    platform_log_archive: LogArchiveSetting | None = None
    # The contract's logs.archive.retention_days when its `retention_supported` is true (ADR 0022, decision 6);
    # platform-wide, as in the profile. None: the provider applies no retention, so the API states none.
    log_archive_retention_days: int | None = None
    # Each stage's activation prefix, s3://<ops bucket>/activations/<stage>/, where its quality manifests are written
    # under run-artifacts/quality/. The key that reads them is per stage and comes from the environment.
    quality_manifests: Mapping[str, str] = field(default_factory=dict)
    # Each governed stage's publication summary, s3://<ops bucket>/activations/<stage>/quality-sync/summary.json,
    # written by its quality reconciler (ADR 0007) and read with the files key. A stage left out has no publisher.
    quality_sync_summaries: Mapping[str, str] = field(default_factory=dict)
    s3_endpoint_url: str | None = None
    s3_region: str = "us-east-1"
    # Where audit records are stored, s3://<bucket>/<prefix>/. The write-only key comes from the environment
    # (OPENLAKEFORGE_AUDIT_ACCESS_KEY_ID, OPENLAKEFORGE_AUDIT_SECRET_ACCESS_KEY). Without both, every operation
    # that changes state answers 503: it is never run unaudited.
    audit_base_uri: str | None = None
    # Each stage's Superset, and the service user the API signs in as there (ADR 0021, decision 3). The password
    # is read per stage from the environment (superset_password_env), mounted from the Secret its Job mints.
    superset_urls: Mapping[str, str] = field(default_factory=dict)
    superset_username: str | None = None
    # A stage whose catalog shares schemas with other stages prefixes its own (AWS Glue); none locally.
    superset_schema_prefixes: Mapping[str, str] = field(default_factory=dict)
    # The portal's origin (scheme://host[:port]), the only one the CSRF guard lets write. Unset, every request with an
    # Origin header is refused on a POST, PUT, PATCH or DELETE; a client that sends none (the CLI) is unaffected.
    public_origin: str | None = None
    # True only where Dex-backed identity runs (ADR 0019). False refuses every per-person query.
    person_query: bool = False
    # The engine behind a person's SQL, `trino` or the experimental `duckdb` (ADR 0026); the signed query ids name it.
    query_engine: str = "trino"
    # Each stage's Trino. A stage with no entry offers no query, and with none at all capabilities list no stage.
    query_endpoints: Mapping[str, QueryEndpointSetting] = field(default_factory=dict)
    # The same for `duckdb`: each stage's query gateway. The stage's key comes from the environment
    # (query_gateway_key_env); without it that stage's query routes answer 503.
    query_gateways: Mapping[str, QueryGatewaySetting] = field(default_factory=dict)
    # Bounds on a person's SQL. A response never carries more than `query_page_rows` rows; an export stops, and is
    # refused with 413, past `query_export_max_rows`.
    # `query_timeout_seconds` bounds each call to Trino, and `query_wait_seconds` how long one request keeps
    # following a query that has not produced rows yet.
    query_page_rows: int = 1000
    query_export_max_rows: int = 100_000
    query_timeout_seconds: float = 30.0
    query_wait_seconds: float = 5.0
    # The files explorer: each stage's buckets in display order, the ops bucket only a platform-admin sees, and the
    # largest upload accepted. The key comes from the environment (OPENLAKEFORGE_FILES_ACCESS_KEY_ID and
    # OPENLAKEFORGE_FILES_SECRET_ACCESS_KEY); without it or without buckets every files route answers 503.
    file_buckets: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    ops_bucket: str | None = None
    files_max_upload_bytes: int = 1_073_741_824
    # The service probes (ADR 0021, decision 7): each stage's namespace, which the Roles Terraform grants are bound
    # to, and its Trino coordinator's base URL (the probe appends /v1/info; query_endpoints holds the statement URL).
    # A stage with no namespace is not probed: without the namespace the pod has no token either.
    stage_namespaces: Mapping[str, str] = field(default_factory=dict)
    trino_urls: Mapping[str, str] = field(default_factory=dict)
    # Base URL of the log collector's spool probes, a headless Service with one address per collector pod (ADR 0022,
    # decision 2). Without it the spool signals are `disabled`.
    log_collector_probe_url: str | None = None
    # The catalog's management base URL; the health probe appends /q/health/ready and sends no credential. Without it
    # the Polaris signal is `disabled`.
    polaris_health_url: str | None = None
    # A pod's projected ServiceAccount token, checked with a TokenReview, authenticates a service principal. The token
    # must carry `service_audience`, and its ServiceAccount must be the one named here. None: no token but an issuer's
    # is accepted.
    service_callers: Mapping[str, ServiceCallerSetting] = field(default_factory=dict)
    service_audience: str = "openlakeforge-platform-api"
    # Authentication off (ADR 0021, decision 8): no issuer, and a caller with no token is served as this canonical
    # role. Only with a `public_origin` on `*.localhost`, the one place a profile may turn authentication off.
    anonymous_role: str | None = None
    # The metrics read path (ADR 0024, decision 4): the profile's resolved `metrics.enabled`, and the contract's
    # `query_url` and `retention_days`. Enabled with no URL is a provider with no metrics backend (`not_provided`);
    # not enabled is `disabled`. Either way no route answers with a number.
    metrics_enabled: bool = False
    metrics_url: str | None = None
    metrics_retention_days: int = 7
    # The alert evaluator's base, s3://<ops bucket>/alerts/, whose state/v1/state.json the incidents route reads (ADR
    # 0023, decision 3). The key, Read and List on its `state/` only, comes from the environment
    # (OPENLAKEFORGE_ALERTS_ACCESS_KEY_ID, OPENLAKEFORGE_ALERTS_SECRET_ACCESS_KEY). Without both the route answers
    # `not_provided`.
    alerts_state_base_uri: str | None = None
    # The alert runbook page a run quality answer and each alert incident link to, anchored by condition; the alert
    # evaluator is given the same URL. None: the answers name no runbook.
    runbook_base_url: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Settings:
        try:
            settings = cls(
                issuer_url=str(data.get("issuer_url") or ""),
                audiences=tuple(str(audience) for audience in data.get("audiences") or ()),
                role_claim=str(data.get("role_claim") or ""),
                role_mapping={
                    str(role): tuple(str(value) for value in values)
                    for role, values in (data.get("role_mapping") or {}).items()
                },
                precedence=tuple(str(role) for role in data["precedence"]),
                stages=tuple(str(stage) for stage in data.get("stages", ())),
                ca_file=data.get("ca_file"),
                jwks_url=data.get("jwks_url") or None,
                dagster_graphql_urls={
                    str(stage): str(url) for stage, url in (data.get("dagster_graphql_urls") or {}).items()
                },
                openmetadata_url=data.get("openmetadata_url") or None,
                openmetadata_databases={
                    str(stage): str(database) for stage, database in (data.get("openmetadata_databases") or {}).items()
                },
                log_archives={
                    str(stage): LogArchiveSetting(str(archive["base_uri"]), str(archive["namespace"]))
                    for stage, archive in (data.get("log_archives") or {}).items()
                },
                platform_log_archive=(
                    None
                    if data.get("platform_log_archive") is None
                    else LogArchiveSetting(
                        str(data["platform_log_archive"]["base_uri"]), str(data["platform_log_archive"]["namespace"])
                    )
                ),
                log_archive_retention_days=(
                    None if data.get("log_archive_retention_days") is None else int(data["log_archive_retention_days"])
                ),
                quality_manifests={str(s): str(uri) for s, uri in (data.get("quality_manifests") or {}).items()},
                quality_sync_summaries={
                    str(s): str(uri) for s, uri in (data.get("quality_sync_summaries") or {}).items()
                },
                s3_endpoint_url=data.get("s3_endpoint_url") or None,
                s3_region=str(data.get("s3_region") or "us-east-1"),
                audit_base_uri=data.get("audit_base_uri") or None,
                superset_urls={str(stage): str(url) for stage, url in (data.get("superset_urls") or {}).items()},
                superset_username=data.get("superset_username") or None,
                superset_schema_prefixes={
                    str(stage): str(prefix) for stage, prefix in (data.get("superset_schema_prefixes") or {}).items()
                },
                public_origin=data.get("public_origin") or None,
                person_query=data.get("person_query") is True,
                query_engine=str(data.get("query_engine", "trino")),
                query_endpoints={
                    str(stage): QueryEndpointSetting(str(endpoint["statement_url"]), str(endpoint["catalog"]))
                    for stage, endpoint in (data.get("query_endpoints") or {}).items()
                },
                query_gateways={
                    str(stage): QueryGatewaySetting(
                        str(gateway["url"]), str(gateway["catalog_url"]), str(gateway["catalog"])
                    )
                    for stage, gateway in (data.get("query_gateways") or {}).items()
                },
                query_page_rows=int(data.get("query_page_rows", 1000)),
                query_export_max_rows=int(data.get("query_export_max_rows", 100_000)),
                query_timeout_seconds=float(data.get("query_timeout_seconds", 30.0)),
                query_wait_seconds=float(data.get("query_wait_seconds", 5.0)),
                file_buckets={
                    str(stage): tuple(str(bucket) for bucket in buckets)
                    for stage, buckets in (data.get("file_buckets") or {}).items()
                },
                ops_bucket=data.get("ops_bucket") or None,
                files_max_upload_bytes=int(data.get("files_max_upload_bytes", 1_073_741_824)),
                stage_namespaces={str(stage): str(ns) for stage, ns in (data.get("stage_namespaces") or {}).items()},
                trino_urls={str(stage): str(url) for stage, url in (data.get("trino_urls") or {}).items()},
                log_collector_probe_url=data.get("log_collector_probe_url") or None,
                polaris_health_url=data.get("polaris_health_url") or None,
                service_callers={
                    str(name): ServiceCallerSetting(str(caller["namespace"]), str(caller["service_account"]))
                    for name, caller in (data.get("service_callers") or {}).items()
                },
                service_audience=str(data.get("service_audience") or "openlakeforge-platform-api"),
                anonymous_role=data.get("anonymous_role") or None,
                metrics_enabled=data.get("metrics_enabled") is True,
                metrics_url=data.get("metrics_url") or None,
                metrics_retention_days=int(data.get("metrics_retention_days", 7)),
                alerts_state_base_uri=data.get("alerts_state_base_uri") or None,
                runbook_base_url=data.get("runbook_base_url") or None,
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise SettingsError(f"platform API settings are incomplete: {exc!r}") from exc
        settings._validate()
        return settings

    @classmethod
    def from_file(cls, path: str | Path) -> Settings:
        return cls.from_mapping(json.loads(Path(path).read_text(encoding="utf-8")))

    def _validate(self) -> None:
        if not self.precedence or len(set(self.precedence)) != len(self.precedence):
            raise SettingsError("precedence must list each canonical role once")
        if self.anonymous_role is not None:
            self._validate_anonymous()
        elif not self.issuer_url:
            raise SettingsError("issuer_url is empty")
        # PyJWT treats an empty audience list as "accept any audience".
        elif not self.audiences or not all(self.audiences):
            raise SettingsError("audiences must list at least one non-empty client id")
        unknown = sorted(set(self.role_mapping) - set(self.precedence))
        if unknown:
            raise SettingsError(f"role_mapping names roles outside precedence: {', '.join(unknown)}")
        # A Dagster URL for a stage that is not enabled would be reachable by no
        # route, which means the rendering is wrong, not that the stage is off.
        stray = sorted(set(self.dagster_graphql_urls) - set(self.stages))
        if stray:
            raise SettingsError(f"dagster_graphql_urls names stages that are not enabled: {', '.join(stray)}")
        stray = sorted(set(self.log_archives) - set(self.stages))
        if stray:
            raise SettingsError(f"log_archives names stages that are not enabled: {', '.join(stray)}")
        if self.audit_base_uri is not None and not (
            self.audit_base_uri.startswith("s3://")
            and self.audit_base_uri.endswith("/")
            and urlsplit(self.audit_base_uri).netloc
        ):
            raise SettingsError("audit_base_uri must be s3://<bucket>/<prefix>/, ending in /")
        stray = sorted(set(self.superset_urls) - set(self.stages))
        if stray:
            raise SettingsError(f"superset_urls names stages that are not enabled: {', '.join(stray)}")
        if self.superset_urls and not self.superset_username:
            raise SettingsError("superset_urls needs superset_username, the service user the API signs in as")
        if self.public_origin is not None:
            parts = urlsplit(self.public_origin)
            if (
                parts.scheme not in ("http", "https")
                or not parts.netloc
                or self.public_origin != f"{parts.scheme}://{parts.netloc}"
            ):
                raise SettingsError("public_origin must be scheme://host[:port] with no path or trailing slash")
        stray = sorted(set(self.query_endpoints) - set(self.stages))
        if stray:
            raise SettingsError(f"query_endpoints names stages that are not enabled: {', '.join(stray)}")
        for stage, endpoint in self.query_endpoints.items():
            if urlsplit(endpoint.statement_url).scheme not in ("http", "https") or not endpoint.catalog:
                raise SettingsError(f"query_endpoints[{stage!r}] needs an http(s) statement_url and a catalog")
        stray = sorted(set(self.query_gateways) - set(self.stages))
        if stray:
            raise SettingsError(f"query_gateways names stages that are not enabled: {', '.join(stray)}")
        for stage, gateway in self.query_gateways.items():
            if (
                any(urlsplit(url).scheme not in ("http", "https") for url in (gateway.url, gateway.catalog_url))
                or not gateway.catalog
            ):
                raise SettingsError(f"query_gateways[{stage!r}] needs an http(s) url and catalog_url, and a catalog")
        if min(self.query_page_rows, self.query_export_max_rows) < 1 or self.query_timeout_seconds <= 0:
            raise SettingsError("query_page_rows, query_export_max_rows and query_timeout_seconds must be positive")
        if self.query_engine not in ("trino", "duckdb"):
            raise SettingsError(f"query_engine must be trino or duckdb, not {self.query_engine!r}")
        if self.query_engine == "duckdb" and self.query_page_rows > 10_000:
            raise SettingsError("query_page_rows cannot exceed 10000 with duckdb: the gateway pages at most that many")
        if self.query_wait_seconds < 0:
            raise SettingsError("query_wait_seconds cannot be negative")
        stray = sorted(set(self.file_buckets) - set(self.stages))
        if stray:
            raise SettingsError(f"file_buckets names stages that are not enabled: {', '.join(stray)}")
        if self.files_max_upload_bytes <= 0:
            raise SettingsError("files_max_upload_bytes must be positive")
        stray = sorted(set(self.stage_namespaces) - set(self.stages))
        if stray:
            raise SettingsError(f"stage_namespaces names stages that are not enabled: {', '.join(stray)}")
        if not all(self.stage_namespaces.values()):
            raise SettingsError("stage_namespaces must name a namespace for every stage it lists")
        stray = sorted(set(self.trino_urls) - set(self.stages))
        if stray:
            raise SettingsError(f"trino_urls names stages that are not enabled: {', '.join(stray)}")
        for stage, url in self.trino_urls.items():
            if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc:
                raise SettingsError(f"trino_urls[{stage!r}] must be an http(s) base URL")
        probe = urlsplit(self.log_collector_probe_url or "http://x:1")
        if probe.scheme != "http" or not probe.hostname or probe.port is None:
            raise SettingsError("log_collector_probe_url must be an http://<host>:<port> base URL")
        polaris = urlsplit(self.polaris_health_url or "http://x")
        if polaris.scheme not in ("http", "https") or not polaris.netloc:
            raise SettingsError("polaris_health_url must be an http(s) base URL")
        unknown = sorted(set(self.service_callers) - SERVICE_CALLERS)
        if unknown:
            raise SettingsError(f"service_callers names unknown service principals: {', '.join(unknown)}")
        if not all(c.namespace and c.service_account for c in self.service_callers.values()):
            raise SettingsError("service_callers needs a namespace and a service_account for each caller")
        stray = sorted(set(self.quality_manifests) - set(self.stages))
        if stray:
            raise SettingsError(f"quality_manifests names stages that are not enabled: {', '.join(stray)}")
        for stage, uri in self.quality_manifests.items():
            if urlsplit(uri).scheme != "s3" or not urlsplit(uri).netloc or not uri.endswith("/"):
                raise SettingsError(f"quality_manifests[{stage!r}] must be s3://<bucket>/<prefix>/, ending in /")
        stray = sorted(set(self.openmetadata_databases) - set(self.stages))
        if stray:
            raise SettingsError(f"openmetadata_databases names stages that are not enabled: {', '.join(stray)}")
        for stage, database in self.openmetadata_databases.items():
            if database.count(".") != 1 or not database.endswith(f".lakehouse_{stage}"):
                raise SettingsError(f"openmetadata_databases[{stage!r}] must be <service>.lakehouse_{stage}")
        stray = sorted(set(self.quality_sync_summaries) - set(self.stages))
        if stray:
            raise SettingsError(f"quality_sync_summaries names stages that are not enabled: {', '.join(stray)}")
        for stage, uri in self.quality_sync_summaries.items():
            parts = urlsplit(uri)
            if parts.scheme != "s3" or not parts.netloc or not parts.path.strip("/") or uri.endswith("/"):
                raise SettingsError(f"quality_sync_summaries[{stage!r}] must be s3://<bucket>/<key> of one object")
        if self.metrics_url is not None:
            metrics = urlsplit(self.metrics_url)
            if metrics.scheme not in ("http", "https") or not metrics.netloc:
                raise SettingsError("metrics_url must be an http(s) base URL")
            if not self.metrics_enabled:
                raise SettingsError("metrics_url is set but metrics_enabled is not")
        if self.metrics_retention_days < 1:
            raise SettingsError("metrics_retention_days must be positive")
        if self.alerts_state_base_uri is not None and not (
            urlsplit(self.alerts_state_base_uri).scheme == "s3"
            and urlsplit(self.alerts_state_base_uri).netloc
            and self.alerts_state_base_uri.endswith("/")
        ):
            raise SettingsError("alerts_state_base_uri must be s3://<bucket>/<prefix>/, ending in /")
        check_runbook_base_url(self.runbook_base_url, "runbook_base_url")
        if self.log_archive_retention_days is not None and self.log_archive_retention_days < 1:
            raise SettingsError("log_archive_retention_days must be positive")
        named = {f"log_archives[{stage!r}]": archive for stage, archive in self.log_archives.items()}
        if self.platform_log_archive is not None:
            named["platform_log_archive"] = self.platform_log_archive
        for name, archive in named.items():
            if not archive.base_uri.startswith("s3://") or not archive.namespace or "/" in archive.namespace:
                raise SettingsError(f"{name} needs an s3:// base_uri and a namespace")

    def _validate_anonymous(self) -> None:
        if self.issuer_url or self.audiences:
            raise SettingsError(
                "anonymous_role turns authentication off; it cannot be set beside issuer_url or audiences"
            )
        if self.anonymous_role not in self.precedence:
            raise SettingsError(f"anonymous_role {self.anonymous_role!r} is not in precedence")
        host = urlsplit(self.public_origin or "").hostname or ""
        if host != "localhost" and not host.endswith(".localhost"):
            raise SettingsError("anonymous_role needs a public_origin on *.localhost: authentication is off only there")


def check_runbook_base_url(url: str | None, name: str) -> None:
    """A runbook base is an https page the link appends `#<condition>` to, so it cannot carry a fragment of its own."""
    if url is None:
        return
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc or "#" in url:
        raise SettingsError(f"{name} must be an https URL without a fragment")


# The key that signs query ids and cursors, mounted from a Secret like the audit key and never read from the settings
# file. Unset or under 32 characters, query execution answers 503: an unsigned id would let one person name another's.
QUERY_SIGNING_KEY_ENV = "OPENLAKEFORGE_QUERY_SIGNING_KEY"


def superset_password_env(stage: str) -> str:
    """The variable holding `stage`'s Superset service-user password; Terraform names it the same way."""
    return "OPENLAKEFORGE_SUPERSET_PASSWORD_" + re.sub(r"[^A-Za-z0-9]", "_", stage).upper()


def query_gateway_key_env(stage: str) -> str:
    """The variable holding the key `stage`'s query gateway expects from the API; Terraform names it the same way."""
    return "OPENLAKEFORGE_QUERY_GATEWAY_KEY_" + re.sub(r"[^A-Za-z0-9]", "_", stage).upper()


def quality_key_envs(stage: str) -> tuple[str, str]:
    """The variables holding `stage`'s read-only quality key, access key id then secret; Terraform names them alike."""
    suffix = re.sub(r"[^A-Za-z0-9]", "_", stage).upper()
    return f"OPENLAKEFORGE_QUALITY_ACCESS_KEY_ID_{suffix}", f"OPENLAKEFORGE_QUALITY_SECRET_ACCESS_KEY_{suffix}"
