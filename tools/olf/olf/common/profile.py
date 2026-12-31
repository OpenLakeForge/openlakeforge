"""Typed Deployment Profile (v1beta1) and the resolver into one effective topology.

The project-root ``openlakeforge.yaml`` describes product intent -- provider,
lifecycle stage, and preset -- never Terraform, Helm, or Kubernetes
implementation details (ADR 0011). ``DeploymentProfile`` models what the user
wrote; ``DeploymentTopology`` is the separately typed, deterministically
resolved effective shape. Neither type derives concrete endpoints,
namespaces, or Helm/Terraform inputs -- that mapping is the provider-contract
resolver and the stage-aware platform root.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, is_dataclass, replace
from dataclasses import field as dataclass_field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import yaml
from openlakeforge_core.maintenance import MAINTENANCE_LAYERS, MAINTENANCE_POLICY_FILE
from openlakeforge_core.stages import StageName

from olf.common import config
from olf.common.contract_validation import ProviderContractError, _oidc_issuer_url
from olf.common.distribution import RELEASE_VERSION_PATTERN

PROFILE_API_VERSION = "openlakeforge.io/v1beta1"
# The previous alpha version. It is not read: `olf project migrate` rewrites it (descriptor_migration.py).
LEGACY_PROFILE_API_VERSION = "openlakeforge.io/v1alpha1"
PROFILE_KIND = "DeploymentProfile"
# A profile name becomes a Kubernetes label value that teardown selects namespaces by, so it must end in an
# alphanumeric and be at most 63 characters, or the apply that creates the namespaces fails.
_IDENTIFIER_PATTERN_SOURCE = r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$"
_IDENTIFIER_PATTERN = re.compile(_IDENTIFIER_PATTERN_SOURCE)

_ENVELOPE_FIELDS = {"apiVersion", "kind", "metadata", "spec"}
_METADATA_FIELDS = {"name"}
_SPEC_FIELDS = {
    "platform",
    "provider",
    "preset",
    "stages",
    "access",
    "identity",
    "project",
    "query",
    "compute",
    "maintenance",
    "jobs",
    "storage",
    "cluster",
    "catalog",
    "metadata_database",
    "state",
    "observability",
}
_SIZE_BLOCK_FIELDS = {"size"}
_PLATFORM_FIELDS = {"version"}
_RELEASE_LINE_PATTERN = re.compile(r"^\d+\.\d+$")
_PROVIDER_FIELDS = {"type", "region", "cluster", "account", "tags"}
_ACCESS_FIELDS = {"base_domain", "tls", "trusted_proxies", "acme_email", "acme_dns01", "portal"}
_PORTAL_FIELDS = {"enabled"}
_ACME_DNS01_FIELDS = {"provider", "api_token_secret_ref"}
_ACME_DNS01_REF_FIELDS = {"name", "key"}
_TLS_MODES = ("none", "local-ca", "external", "acme")
# One address, no display name: the ACME account contact, which Let's Encrypt rejects when malformed.
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_IDENTITY_FIELDS = {"issuer", "issuer_url", "role_claim", "role_mapping", "client_ids", "github"}
_IDENTITY_ISSUERS = ("external", "github")
_GITHUB_FIELDS = {"organization", "teams", "oauth_app_secret_ref", "host"}
_GITHUB_REQUIRED = _GITHUB_FIELDS - {"host"}
_GITHUB_SECRET_REF_FIELDS = {"name", "client_id_key", "client_secret_key"}
_GITHUB_ORG = re.compile(r"[A-Za-z0-9-]+")
_GITHUB_SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_HOST_LABEL = r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME_PATTERN = re.compile(rf"{_HOST_LABEL}(\.{_HOST_LABEL})*")
# Kubernetes Secret metadata.name is a DNS subdomain (labels of at most 63
# characters) and a data key is `[-._a-zA-Z0-9]+`, both at most 253 characters.
_DNS_SUBDOMAIN = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
_SECRET_DATA_KEY = re.compile(r"[-._a-zA-Z0-9]+")
# `spec.storage.endpoint`, identical to the schema's pattern (a test keeps them so): the parser applies it first, so
# the two cannot disagree on what is a URL, and urlsplit then only has to catch an invalid bracketed address.
STORAGE_ENDPOINT_PATTERN = r"^https?://(\[(?=[0-9A-Fa-f:.]*:)[0-9A-Fa-f:.]+\]|[^/@:\s\[\]]+)(:[0-9]+)?(/.*)?$"
_STATE_STORE_FIELDS = frozenset({"endpoint", "bucket", "region"})
_BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_NAMESPACE_NAME = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
# A StorageClass name is a DNS-1123 subdomain (at most 253 characters).
_STORAGE_CLASS_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]*[a-z0-9])?")
# Dot-separated DNS labels; every route host is `<service>[.<stage>].<base_domain>`.
_BASE_DOMAIN_PATTERN = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
# spec.project (ADR 0011): a source URL (provenance) and an image repository, never a credential.
_PROJECT_FIELDS = {"repository", "image"}
_PROJECT_IMAGE_FIELDS = {"repository", "pull_secret_ref"}
_PULL_SECRET_REF_FIELDS = {"name"}
_REGISTRY_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
_REPOSITORY_NAME = r"[a-z0-9]+([._-][a-z0-9]+)*"
# `host[:port]/path`, no tag or digest. The registry host is mandatory: a bare `acme/code` means Docker Hub
# implicitly, and a profile that silently pulls from there is the ambiguity this contract rejects.
_IMAGE_REPOSITORY_PATTERN_SOURCE = (
    rf"((localhost|{_REGISTRY_LABEL}(\.{_REGISTRY_LABEL})+)(:[0-9]{{1,5}})?|{_REGISTRY_LABEL}:[0-9]{{1,5}})"
    rf"/{_REPOSITORY_NAME}(/{_REPOSITORY_NAME})*"
)
_IMAGE_REPOSITORY_PATTERN = re.compile(_IMAGE_REPOSITORY_PATTERN_SOURCE)
# The package the release publishes: `<IMAGE_NAMESPACE>/project-code` in release.yml, namespaced by the repository.
PUBLIC_EXAMPLE_IMAGE_REPOSITORY = "ghcr.io/openlakeforge/openlakeforge/project-code"
_STAGE_FIELDS = {"enabled", "capabilities", "source_egress", "query"}
_SOURCE_EGRESS_FIELDS = {"ports"}
_CAPABILITIES_FIELDS = {"analytics", "governance"}

# spec.observability (ADR 0011): capability switches, never a backend product. Retention is a day count
# because the archive and metrics adapters each map it onto their own store.
_OBSERVABILITY_FIELDS = {"logs", "metrics", "grafana", "alerts"}
_LOGS_FIELDS = {"archive", "search"}
_ARCHIVE_FIELDS = {"retention_days"}
_ENABLED_FIELDS = {"enabled"}
_METRICS_FIELDS = {"enabled", "retention_days"}
_ALERTS_FIELDS = {"receivers", "platform_receivers"}
_RECEIVER_FIELDS = {"name", "type", "secret_ref", "repository", "category", "stages"}
# The fields a receiver of each type must carry; every other type-specific field is rejected for it.
_RECEIVER_REQUIRED_FIELDS = {
    "webhook": {"name", "type", "secret_ref"},
    "github-discussions": {"name", "type", "repository", "category"},
}
_RECEIVER_TYPES = tuple(_RECEIVER_REQUIRED_FIELDS)
_RECEIVER_TYPE_FIELDS = {"secret_ref", "repository", "category"}
_RECEIVER_REPOSITORY_PATTERN_SOURCE = r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$"
_RECEIVER_REPOSITORY_PATTERN = re.compile(_RECEIVER_REPOSITORY_PATTERN_SOURCE)
_SECRET_REF_FIELDS = {"name", "key"}
DEFAULT_ARCHIVE_RETENTION_DAYS = 30
DEFAULT_METRICS_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 3650

_SHARED_SERVICES = ("catalog", "governance", "metadata_database", "query")
_STAGE_SERVICES = ("orchestration", "reporting")


class DeploymentProfileError(ValueError):
    """Raised when a Deployment Profile is invalid."""


# Bucket names are `<prefix>-<stage>-<layer>` (ADR 0004), capped at 63 characters by S3 and SeaweedFS; the
# prefix gets what remains after `-prod-bronze`. AWS UAT and PROD also append an 8-character `-<suffix>`
# (ADR 0004), so its budget is 9 shorter.
BUCKET_LAYERS = ("bronze", "silver", "gold")
_BUCKET_NAME_LIMIT = 63
_LONGEST_STAGE_LAYER = max(len(f"-{stage.value}-{layer}") for stage in StageName for layer in BUCKET_LAYERS)
AWS_BUCKET_SUFFIX_LENGTH = 8
BUCKET_PREFIX_MAX_LENGTH = _BUCKET_NAME_LIMIT - _LONGEST_STAGE_LAYER
AWS_BUCKET_PREFIX_MAX_LENGTH = BUCKET_PREFIX_MAX_LENGTH - len("-") - AWS_BUCKET_SUFFIX_LENGTH
# `deployment_name` of modules/storage/scaleway-object-storage names IAM applications and policies; it fails the
# platform apply, after the foundation exists, when longer.
SCALEWAY_NAME_MAX_LENGTH = 31


def bucket_name(prefix: str, stage: StageName | str, layer: str) -> str:
    """The one bucket naming rule: `<prefix>-<stage>-<layer>`. Every provider's Terraform root receives these names
    from the resolver rather than rebuilding them."""
    if layer not in BUCKET_LAYERS:
        raise ValueError(f"unknown bucket layer {layer!r}")
    return f"{prefix}-{StageName(stage).value}-{layer}"


def validate_bucket_prefix(prefix: str, *, field: str, source: str, provider: Provider | None = None) -> str:
    if provider == Provider.AWS and len(prefix) > AWS_BUCKET_PREFIX_MAX_LENGTH:
        longest = len(prefix) + _LONGEST_STAGE_LAYER + len("-") + AWS_BUCKET_SUFFIX_LENGTH
        raise DeploymentProfileError(
            f"{source}: {field} is {len(prefix)} characters; on provider 'aws' the longest bucket name "
            f"'{prefix}-prod-bronze-<{AWS_BUCKET_SUFFIX_LENGTH}-character suffix>' would be {longest} characters, "
            f"over the {_BUCKET_NAME_LIMIT} S3 allows, so it may be at most {AWS_BUCKET_PREFIX_MAX_LENGTH}"
        )
    if provider == Provider.SCALEWAY and len(prefix) > SCALEWAY_NAME_MAX_LENGTH:
        raise DeploymentProfileError(
            f"{source}: {field} is {len(prefix)} characters; on provider 'scaleway' it is also the deployment name "
            f"the object-storage module accepts, at most {SCALEWAY_NAME_MAX_LENGTH}"
        )
    if len(prefix) > BUCKET_PREFIX_MAX_LENGTH:
        raise DeploymentProfileError(
            f"{source}: {field} is {len(prefix)} characters; at most {BUCKET_PREFIX_MAX_LENGTH} so the longest "
            f"bucket name '{prefix}-prod-bronze' stays within {_BUCKET_NAME_LIMIT} characters"
        )
    if prefix.startswith("xn--"):
        raise DeploymentProfileError(f"{source}: {field} cannot start with 'xn--' (reserved in S3 bucket names)")
    return prefix


class Preset(StrEnum):
    SLIM = "slim"
    FULL = "full"


class Provider(StrEnum):
    LOCAL = "local"
    AWS = "aws"
    AZURE = "azure"
    ONPREM = "onprem"
    SCALEWAY = "scaleway"
    OVHCLOUD = "ovhcloud"


# Both run the local platform root on a cluster the operator can reach over loopback or their own network.
KUBERNETES_LATEST = "latest"
_KUBERNETES_MINOR_PATTERN = re.compile(r"1\.[0-9]{1,2}")
_KUBERNETES_PATCH_PATTERN = re.compile(r"1\.[0-9]{1,2}\.[0-9]+")
_LOCAL_LIKE = (Provider.LOCAL, Provider.ONPREM)
# Reach their stack through one forward of Traefik on *.localhost, plain HTTP; nothing is published.
_FORWARDED_CLOUDS = (Provider.SCALEWAY, Provider.OVHCLOUD)
# Where Gold is catalogued in Polaris, with credentials it vends or the stage's key (ADR 0019 D4).
# Where an in-pod Gold engine (polars, duckdb) can build: Polaris catalogs Gold and either vends each table's storage
# credentials or, on a store without STS, the profile uses the stage's own key (ADR 0019 D4).
_IN_POD_ENGINE_PROVIDERS = (*_LOCAL_LIKE, *_FORWARDED_CLOUDS)


@dataclass(frozen=True)
class CapabilityAdapters:
    cluster: str
    storage: str
    catalog: str
    metadata_database: str
    state: str = "local"


_DEFAULT_ADAPTERS = {
    Provider.LOCAL: CapabilityAdapters("kind", "seaweedfs", "polaris", "postgresql"),
    Provider.AWS: CapabilityAdapters("eks", "s3", "glue", "rds"),
    Provider.AZURE: CapabilityAdapters("aks", "seaweedfs", "polaris", "postgresql"),
    Provider.ONPREM: CapabilityAdapters("existing", "seaweedfs", "polaris", "postgresql"),
    Provider.SCALEWAY: CapabilityAdapters("kapsule", "s3_compatible", "polaris", "postgresql", state="s3"),
    Provider.OVHCLOUD: CapabilityAdapters("mks", "s3_compatible", "polaris", "postgresql", state="s3"),
}
# Every cloud provider needs a region in the profile; the error names an example, never a default.
_EXAMPLE_REGIONS = {
    Provider.AWS: "eu-west-1",
    Provider.AZURE: "westeurope",
    Provider.SCALEWAY: "fr-par",
    Provider.OVHCLOUD: "GRA11",
}
_ADAPTER_TRACKERS = {
    "cluster": "existing Kubernetes",
    "storage": "external S3-compatible storage",
    "catalog": "#681 (AWS Polaris)",
    "metadata_database": "#335 (external PostgreSQL)",
    "state": "Terraform backends",
}


DEFAULT_STORAGE_REGION = "us-east-1"


class Size(StrEnum):
    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"


class QueryEngine(StrEnum):
    """What answers SQL from people, Superset and OpenMetadata (`spec.query.engine`)."""

    TRINO = "trino"
    DUCKDB = "duckdb"  # experimental


class ComputeEngine(StrEnum):
    """What builds the Gold dbt models (`spec.compute.engine`)."""

    TRINO = "trino"
    POLARS = "polars"
    DUCKDB = "duckdb"
    SPARK = "spark"


class MaintenanceEngine(StrEnum):
    """What maintains the Silver and Gold Iceberg tables (`spec.maintenance.engine`)."""

    TRINO = "trino"  # the Trino the stack already runs
    BERGMAN = "bergman"  # a command line inside the job's own pod


# The one key `spec.provider.account` takes per provider: the cloud project a deployment lives in.
_ACCOUNT_FIELDS = {Provider.SCALEWAY: "project_id", Provider.OVHCLOUD: "service"}
# Azure's account is the resource group the cluster lives in, and whether Terraform creates it.
_AZURE_ACCOUNT_KEYS = {"resource_group", "create_resource_group"}
# `spec.provider.tags` follows the strictest of the four clouds. Scaleway writes a tag as `key=value`, so a key holds
# no `=` or `,`; Azure refuses `< > % & \ ? /` in a name; AWS caps a key at 128 characters and a value at 256.
_TAG_PROVIDERS = (Provider.AWS, Provider.AZURE, Provider.SCALEWAY, Provider.OVHCLOUD)
_TAG_KEY_FORBIDDEN = re.compile(r"[=,<>%&\\?/]")
_TAG_KEY_MAX = 128
_TAG_VALUE_MAX = 256
# Terraform reads `${` and `%{` in a `-var` map as a template, so neither may appear in a key or value.
_TAG_TEMPLATE = re.compile(r"[$%]\{")
# Their roots pass no `query_sizing` to modules/query/trino, so a larger size would be a silent no-op (ADR 0011).
_UNSIZED_QUERY_PROVIDERS = (Provider.AWS, Provider.AZURE)
# The providers whose root passes `job_sizing` on; anywhere else a larger jobs size would be a silent no-op.
_JOB_SIZED_PROVIDERS: tuple[Provider, ...] = (*_LOCAL_LIKE, Provider.SCALEWAY, Provider.OVHCLOUD)
# The `spec.cluster.nodes` keys each cloud provider's node pool takes; OVHcloud's disk is fixed per flavor.
NODE_KEYS = {
    Provider.AWS: ("type", "count", "min", "max", "disk_gb"),
    Provider.AZURE: ("type", "count", "disk_gb"),
    Provider.SCALEWAY: ("type", "count", "disk_gb"),
    Provider.OVHCLOUD: ("type", "count"),
}
MIN_NODE_DISK_GB = 20  # Scaleway Kapsule's minimum root disk, and EKS's default
MIN_AZURE_NODE_DISK_GB = 30  # AKS's minimum OS disk


@dataclass(frozen=True)
class NodesSpec:
    """`spec.cluster.nodes`: the node pool keys the profile sets; an absent key keeps the provider's default."""

    type: str | None = None
    count: int | None = None
    min: int | None = None
    max: int | None = None
    disk_gb: int | None = None


@dataclass(frozen=True)
class ProviderSpec:
    type: Provider
    region: str | None = None
    cluster_context: str | None = None
    # The cloud project (Scaleway project ID, OVHcloud Public Cloud project), set only when the profile names it.
    account: str | None = None
    # The Azure resource group (`account.resource_group`) and whether Terraform creates it; None: none named.
    resource_group: str | None = None
    create_resource_group: bool = False
    # Cloud tags for every resource that takes them (aws, azure, scaleway, ovhcloud); empty renders as before.
    tags: Mapping[str, str] = dataclass_field(default_factory=dict)


@dataclass(frozen=True)
class AcmeDns01Spec:
    """ACME DNS-01 through Cloudflare. Names the Secret holding the API token, created out-of-band in the shared
    namespace (cert-manager's cluster resource namespace); the profile never carries the token."""

    secret_name: str
    secret_key: str = "api-token"
    provider: str = "cloudflare"


@dataclass(frozen=True)
class AccessSpec:
    """Where user-facing services are published (ADR 0013). Declaring the block
    turns the ingress on; the defaults are the local install: `*.olf.localhost`
    names over plain HTTP. Without the block there is no ingress at all."""

    base_domain: str = "olf.localhost"
    tls: str = "none"
    # The customer's edge as Traefik sees it (`tls: external` only): the one peer whose
    # X-Forwarded-Proto and -Host are believed. A deployment setting, so it lives in the profile.
    trusted_proxies: tuple[str, ...] = ()
    # The ACME account's contact (`tls: acme` only): a deployment setting, so it lives in the profile.
    acme_email: str | None = None
    # `tls: acme` only: solve with DNS-01 instead of HTTP-01.
    acme_dns01: AcmeDns01Spec | None = None
    # spec.access.portal.enabled: false serves bare signed-out and root pages in the portal's place.
    portal_enabled: bool = True


def is_secret_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 253
        and _DNS_SUBDOMAIN.fullmatch(value) is not None
        and all(len(label) <= 63 for label in value.split("."))
    )


def is_secret_key(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 253
        and _SECRET_DATA_KEY.fullmatch(value) is not None
        and value not in (".", "..")
    )


@dataclass(frozen=True)
class GitHubOAuthRef:
    """The Secret holding the GitHub OAuth App's client id and secret, created
    out-of-band. The profile names it and never carries a value."""

    name: str
    client_id_key: str = "client-id"
    client_secret_key: str = "client-secret"


@dataclass(frozen=True)
class GitHubSpec:
    """People and roles live in a GitHub organisation (ADR 0014); the profile only
    says which team holds which canonical role."""

    organization: str
    teams: Mapping[str, tuple[str, ...]]
    oauth_app_secret_ref: GitHubOAuthRef
    host: str | None = None  # GitHub Enterprise Server hostname; None is github.com


def github_api_base(host: str) -> str:
    return "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"


@dataclass(frozen=True)
class IdentitySpec:
    """Which OIDC issuer signs people in (ADR 0014 D2). `github` is the
    Dex adapter OpenLakeForge deploys; `external` points at an existing
    issuer and must say how its claims map to canonical roles. Credentials never
    appear here: client secrets are Secret references in the provider contract."""

    issuer: str
    issuer_url: str | None = None
    role_claim: str | None = None
    role_mapping: Mapping[str, tuple[str, ...]] | None = None
    # Issuer-assigned client ids (Cognito, Entra), by consumer; absent = the consumer name.
    client_ids: Mapping[str, str] | None = None
    # For issuer `github`, role_claim and role_mapping above are derived from this, never written.
    github: GitHubSpec | None = None


@dataclass(frozen=True)
class ProjectImageSpec:
    """Where the customer's project-code image lives. `pull_secret_name` names a
    Kubernetes `kubernetes.io/dockerconfigjson` Secret created out-of-band; the
    profile never carries the credential."""

    repository: str
    pull_secret_name: str | None = None


@dataclass(frozen=True)
class ProjectSpec:
    """The customer's project, declared (ADR 0011). `repository` is provenance
    only: `olf` builds the checked-out directory, never a fetched ref."""

    repository: str | None = None
    image: ProjectImageSpec | None = None


@dataclass(frozen=True)
class ResolvedProject:
    """Where the project-code image comes from. `source` is the precedence tier
    that won; `image_repository is None` means the provider registry (ECR/ACR),
    known only once the foundation exists."""

    source: str  # profile | environment | provider-default | public-example
    repository: str | None
    image_repository: str | None
    pull_secret_name: str | None = None


@dataclass(frozen=True)
class StageCapabilities:
    analytics: bool = False
    governance: bool = False


@dataclass(frozen=True)
class StageSpec:
    """One stage as the user wrote it. ``capabilities is None`` means the
    user said nothing -- distinct from writing ``false`` -- so preset
    defaults apply only to the former in `resolve_topology`."""

    name: StageName
    enabled: bool = True
    capabilities: StageCapabilities | None = None
    source_egress_ports: tuple[int, ...] = ()
    # None: the stage inherits `spec.query.size`.
    query_size: Size | None = None


@dataclass(frozen=True)
class SecretRef:
    """A key in a Kubernetes Secret created out-of-band; the profile never holds the value."""

    name: str
    key: str


@dataclass(frozen=True)
class AlertReceiver:
    name: str
    type: str
    # `webhook` only; a `github-discussions` receiver uses the GitHub App credentials instead.
    secret_ref: SecretRef | None = None
    # `github-discussions` only: `owner/name` of the repository and the name of its discussion category.
    repository: str | None = None
    category: str | None = None
    # None as written means every enabled stage; resolution replaces it with the effective list.
    stages: tuple[StageName, ...] | None = None


@dataclass(frozen=True)
class ObservabilitySpec:
    """`spec.observability` as written. `None` means unstated, which is not the same as a value the user chose:
    `metrics_enabled` follows the preset only while it is `None`."""

    archive_retention_days: int | None = None
    search_enabled: bool = False
    metrics_enabled: bool | None = None
    metrics_retention_days: int | None = None
    grafana_enabled: bool = False
    alert_receivers: tuple[AlertReceiver, ...] = ()
    # The receivers told about platform conditions; `None` (omitted) means every receiver.
    alert_platform_receivers: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ResolvedObservability:
    """Platform-wide, not per stage: shared observability services run once where enabled."""

    archive_retention_days: int = DEFAULT_ARCHIVE_RETENTION_DAYS
    search_enabled: bool = False
    metrics_enabled: bool = False
    metrics_retention_days: int = DEFAULT_METRICS_RETENTION_DAYS
    grafana_enabled: bool = False
    alert_receivers: tuple[AlertReceiver, ...] = ()
    # Always explicit once resolved: every receiver's name when the profile omitted the field.
    alert_platform_receivers: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "logs": {
                "archive": {"retention_days": self.archive_retention_days},
                "search": {"enabled": self.search_enabled},
            },
            "metrics": {"enabled": self.metrics_enabled, "retention_days": self.metrics_retention_days},
            "grafana": {"enabled": self.grafana_enabled},
            "alerts": {
                "receivers": [
                    {
                        "name": r.name,
                        "type": r.type,
                        **({"secret_ref": vars(r.secret_ref)} if r.secret_ref is not None else {}),
                        **({"repository": r.repository} if r.repository is not None else {}),
                        **({"category": r.category} if r.category is not None else {}),
                        "stages": [stage.value for stage in r.stages or ()],
                    }
                    for r in self.alert_receivers
                ],
                "platform_receivers": list(self.alert_platform_receivers),
            },
        }


@dataclass(frozen=True)
class StateStore:
    """`spec.state: {backend: s3}` of an onprem profile: a customer-owned bucket holding the platform state."""

    endpoint: str
    bucket: str
    region: str = DEFAULT_STORAGE_REGION


@dataclass(frozen=True)
class DeploymentProfile:
    name: str
    provider: ProviderSpec
    preset: Preset
    stages: tuple[StageSpec, ...]
    access: AccessSpec | None = None
    identity: IdentitySpec | None = None
    project: ProjectSpec | None = None
    query_engine: QueryEngine = QueryEngine.TRINO
    compute_engine: ComputeEngine = ComputeEngine.TRINO
    maintenance_engine: MaintenanceEngine = MaintenanceEngine.BERGMAN
    query_size: Size = Size.SMALL
    storage_size: Size = Size.SMALL
    jobs_size: Size = Size.SMALL
    observability: ObservabilitySpec | None = None
    storage_endpoint: str | None = None
    storage_region: str = DEFAULT_STORAGE_REGION
    # `spec.storage.storage_class`, onprem only: an existing StorageClass for every PVC olf creates.
    storage_class: str | None = None
    # `spec.state: {backend: kubernetes, namespace}`, onprem only: the customer's namespace holding the state Secret.
    state_namespace: str | None = None
    # `spec.state: {backend: s3, endpoint, bucket}`, onprem only.
    state_store: StateStore | None = None
    # `spec.platform.version`: the olf release line (`0.9`) or exact release (`0.9.2`) this profile deploys with.
    platform_version: str | None = None
    # `spec.cluster.kubernetes_version` (cloud providers): `latest` or a minor such as `1.32`.
    kubernetes_version: str = KUBERNETES_LATEST
    # `spec.cluster.api_access_cidrs` (cloud providers): who may reach the Kubernetes API; empty passes nothing.
    api_access_cidrs: tuple[str, ...] = ()
    # `spec.cluster.nodes` (cloud providers); None: no key set.
    nodes: NodesSpec | None = None

    def stage(self, name: StageName) -> StageSpec | None:
        return next((stage for stage in self.stages if stage.name == name), None)


@dataclass(frozen=True)
class ResolvedStage:
    name: StageName
    enabled: bool
    capabilities: StageCapabilities
    # TCP ports the stage's run pods may open to hosts outside the cluster (ADR 0017 F34); empty is closed.
    source_egress_ports: tuple[int, ...] = ()
    query_size: Size = Size.SMALL

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name.value,
            "enabled": self.enabled,
            "capabilities": {
                "analytics": self.capabilities.analytics,
                "governance": self.capabilities.governance,
            },
            "source_egress": {"ports": list(self.source_egress_ports)},
            "query": {"size": self.query_size.value},
        }


@dataclass(frozen=True)
class DeploymentTopology:
    """One effective, fully resolved topology. Always a separate object from
    the `DeploymentProfile` it was resolved from -- never mutated in place."""

    profile_name: str
    provider: Provider
    region: str | None
    preset: Preset
    stages: tuple[ResolvedStage, ...]
    shared_services: tuple[str, ...] = _SHARED_SERVICES
    stage_services: tuple[str, ...] = _STAGE_SERVICES
    access: AccessSpec | None = None
    identity: IdentitySpec | None = None
    project: ProjectSpec | None = None
    query_engine: QueryEngine = QueryEngine.TRINO
    compute_engine: ComputeEngine = ComputeEngine.TRINO
    maintenance_engine: MaintenanceEngine = MaintenanceEngine.BERGMAN
    # The largest enabled stage's size, which picks the Scaleway and OVHcloud node pool.
    query_size: Size = Size.SMALL
    storage_size: Size = Size.SMALL
    jobs_size: Size = Size.SMALL
    observability: ResolvedObservability = ResolvedObservability()
    # The kubeconfig context of the operator's own cluster; set only for provider 'onprem'.
    cluster_context: str | None = None
    # The cloud project the profile pins (scaleway, ovhcloud); None leaves it to the environment.
    account: str | None = None
    # The Azure resource group the profile names, and whether Terraform creates it; None means the profile names none.
    resource_group: str | None = None
    create_resource_group: bool = False
    # The cloud tags the profile sets; empty leaves every resource untagged by olf.
    tags: Mapping[str, str] = dataclass_field(default_factory=dict)
    # The customer's S3-compatible store (onprem only); None means the in-cluster SeaweedFS.
    storage_endpoint: str | None = None
    storage_region: str = DEFAULT_STORAGE_REGION
    storage_class: str | None = None
    # The customer-owned namespace of the Kubernetes state backend; set only for onprem `state.backend: kubernetes`.
    state_namespace: str | None = None
    # The customer-owned bucket of onprem `state.backend: s3`.
    state_store: StateStore | None = None
    platform_version: str | None = None
    kubernetes_version: str = KUBERNETES_LATEST
    api_access_cidrs: tuple[str, ...] = ()
    # `spec.cluster.nodes` (cloud providers); None: no key set.
    nodes: NodesSpec | None = None

    @property
    def remote_state(self) -> bool:
        """Onprem keeps the platform state outside the work directory: in the cluster or in the customer's bucket."""
        return self.state_namespace is not None or self.state_store is not None

    @property
    def trino_required(self) -> bool:
        """False when a stage deploys no Trino: a Slim stack with analytics and governance off whose query and
        compute engines are not Trino. Superset and OpenMetadata read through Trino, so either one keeps it. Only
        local-like providers can leave it out: DuckDB query is refused elsewhere (`_query_engine`), so that is the
        whole set today."""
        return not (
            self.preset is Preset.SLIM
            and self.provider in _LOCAL_LIKE
            and self.query_engine is not QueryEngine.TRINO
            and self.compute_engine is not ComputeEngine.TRINO
            and not any(
                stage.capabilities.analytics or stage.capabilities.governance for stage in self.stages if stage.enabled
            )
        )

    def stage(self, name: StageName) -> ResolvedStage | None:
        return next((stage for stage in self.stages if stage.name == name), None)

    def bucket_names(self) -> dict[str, dict[str, str]]:
        """Stage name to layer to bucket name, for every enabled stage."""
        return {
            stage.name.value: {layer: bucket_name(self.profile_name, stage.name, layer) for layer in BUCKET_LAYERS}
            for stage in self.stages
            if stage.enabled
        }

    def ops_bucket_name(self) -> str:
        return f"{self.profile_name}-ops"

    def _cluster_json(self) -> dict[str, object]:
        cluster: dict[str, object] = {"kubernetes_version": self.kubernetes_version}
        if self.api_access_cidrs:
            cluster["api_access_cidrs"] = list(self.api_access_cidrs)
        return cluster

    def render_json(self) -> str:
        return json.dumps(
            {
                "schema_version": 1,
                "profile_name": self.profile_name,
                "provider": self.provider.value,
                "region": self.region,
                **({"cluster_context": self.cluster_context} if self.cluster_context else {}),
                **({"account": self.account} if self.account else {}),
                **(
                    {"resource_group": self.resource_group, "create_resource_group": self.create_resource_group}
                    if self.resource_group
                    else {}
                ),
                **({"tags": dict(self.tags)} if self.tags else {}),
                "platform_version": self.platform_version,
                **({} if self.provider in _LOCAL_LIKE else {"cluster": self._cluster_json()}),
                **({"state_namespace": self.state_namespace} if self.state_namespace else {}),
                **({"state_store": vars(self.state_store)} if self.state_store else {}),
                "preset": self.preset.value,
                "stages": [stage.as_dict() for stage in self.stages],
                "shared_services": list(self.shared_services),
                "stage_services": list(self.stage_services),
                "access": None if self.access is None else vars(self.access),
                "identity": None if self.identity is None else vars(self.identity),
                "query": {"engine": self.query_engine.value, "size": self.query_size.value},
                "compute": {"engine": self.compute_engine.value},
                "maintenance": {"engine": self.maintenance_engine.value},
                "jobs": {"size": self.jobs_size.value},
                "storage": {"size": self.storage_size.value}
                | ({} if self.storage_class is None else {"storage_class": self.storage_class})
                | (
                    {}
                    if self.storage_endpoint is None
                    else {"endpoint": self.storage_endpoint, "region": self.storage_region}
                ),
                "observability": self.observability.as_dict(),
                "adapters": vars(_DEFAULT_ADAPTERS[self.provider])
                | ({} if self.storage_endpoint is None else {"storage": "s3_compatible"})
                | ({"state": "kubernetes"} if self.state_namespace else {})
                | ({"state": "s3"} if self.state_store else {}),
            },
            sort_keys=True,
            default=_json_default,
        )


def _json_default(value: Any) -> Any:
    # json recurses into the result, so a shallow view suffices; asdict would deepcopy a read-only MappingProxyType.
    return vars(value) if is_dataclass(value) and not isinstance(value, type) else dict(value)


def _identifier(value: object, *, field: str, source: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_PATTERN.fullmatch(value):
        raise DeploymentProfileError(f"{source}: {field} must match '{_IDENTIFIER_PATTERN_SOURCE}'")
    return value


def _bool(value: object, *, field: str, source: str) -> bool:
    if not isinstance(value, bool):
        raise DeploymentProfileError(f"{source}: {field} must be a boolean")
    return value


def _forbid_unexpected(document: Mapping[str, Any], allowed: set[str], *, where: str) -> None:
    unexpected = set(document) - allowed
    if unexpected:
        raise DeploymentProfileError(f"{where}: must not contain {sorted(unexpected)!r}")


def _validate_capabilities(document: object, *, field: str, source: str) -> StageCapabilities:
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: {field} must be an object")
    _forbid_unexpected(document, _CAPABILITIES_FIELDS, where=f"{source}: {field}")
    analytics = _bool(document.get("analytics", False), field=f"{field}.analytics", source=source)
    governance = _bool(document.get("governance", False), field=f"{field}.governance", source=source)
    return StageCapabilities(analytics=analytics, governance=governance)


def _validate_source_egress(document: object, *, field: str, source: str) -> tuple[int, ...]:
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: {field} must be an object")
    _forbid_unexpected(document, _SOURCE_EGRESS_FIELDS, where=f"{source}: {field}")
    ports = document.get("ports")
    if (
        not isinstance(ports, list)
        or not ports
        or not all(isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536 for p in ports)
    ):
        raise DeploymentProfileError(f"{source}: {field}.ports must be a non-empty list of port numbers (1-65535)")
    if len(set(ports)) != len(ports):
        raise DeploymentProfileError(f"{source}: {field}.ports must not repeat a port")
    return tuple(sorted(ports))


def _validate_stage(name: str, document: object, *, source: str) -> StageSpec:
    try:
        stage_name = StageName(name)
    except ValueError as exc:
        raise DeploymentProfileError(
            f"{source}: spec.stages: unknown stage {name!r} "
            f"(expected one of {[member.value for member in StageName]!r})"
        ) from exc
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: spec.stages.{name} must be an object")
    _forbid_unexpected(document, _STAGE_FIELDS, where=f"{source}: spec.stages.{name}")
    enabled = _bool(document.get("enabled", True), field=f"spec.stages.{name}.enabled", source=source)
    capabilities = None
    if "capabilities" in document:
        capabilities = _validate_capabilities(
            document["capabilities"], field=f"spec.stages.{name}.capabilities", source=source
        )
    source_egress_ports: tuple[int, ...] = ()
    if "source_egress" in document:
        source_egress_ports = _validate_source_egress(
            document["source_egress"], field=f"spec.stages.{name}.source_egress", source=source
        )
    query_size = (
        _size_block(document["query"], where=f"{source}: spec.stages.{name}.query") if "query" in document else None
    )
    return StageSpec(
        name=stage_name,
        enabled=enabled,
        capabilities=capabilities,
        source_egress_ports=source_egress_ports,
        query_size=query_size,
    )


def _validate_account(document: Mapping[str, Any], provider: Provider, *, source: str) -> str | None:
    if "account" not in document:
        return None
    key = _ACCOUNT_FIELDS.get(provider)
    if key is None:
        raise DeploymentProfileError(
            f"{source}: spec.provider.account is only valid when spec.provider.type is 'scaleway' or 'ovhcloud'"
        )
    account = document["account"]
    if not isinstance(account, Mapping):
        raise DeploymentProfileError(f"{source}: spec.provider.account must be an object with '{key}'")
    _forbid_unexpected(account, {key}, where=f"{source}: spec.provider.account")
    value = account.get(key)
    if not isinstance(value, str) or not value:
        raise DeploymentProfileError(f"{source}: spec.provider.account.{key} must be a non-empty string")
    return value


def _validate_azure_account(document: Mapping[str, Any], provider: Provider, *, source: str) -> tuple[str | None, bool]:
    """`spec.provider.account` on azure: the resource group, and whether Terraform creates it (default false)."""
    if provider is not Provider.AZURE or "account" not in document:
        return None, False
    where = f"{source}: spec.provider.account"
    account = document["account"]
    if not isinstance(account, Mapping):
        raise DeploymentProfileError(f"{where} must be an object with 'resource_group'")
    _forbid_unexpected(account, _AZURE_ACCOUNT_KEYS, where=where)
    group = account.get("resource_group")
    if not isinstance(group, str) or not group:
        raise DeploymentProfileError(f"{where}.resource_group must be a non-empty string")
    create = account.get("create_resource_group", False)
    if not isinstance(create, bool):
        raise DeploymentProfileError(f"{where}.create_resource_group must be true or false")
    return group, create


def _validate_tags(document: Mapping[str, Any], provider: Provider, *, source: str) -> Mapping[str, str]:
    if "tags" not in document:
        return {}
    where = f"{source}: spec.provider.tags"
    if provider not in _TAG_PROVIDERS:
        raise DeploymentProfileError(
            f"{where} is only valid when spec.provider.type is 'aws', 'azure', 'scaleway' or 'ovhcloud'"
        )
    tags = document["tags"]
    if not isinstance(tags, Mapping) or not tags:
        raise DeploymentProfileError(f"{where} must be a non-empty map of string keys to string values")
    for key, value in tags.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise DeploymentProfileError(f"{where}: {key!r} must have a string key and a string value (quote numbers)")
        if _TAG_TEMPLATE.search(key) or _TAG_TEMPLATE.search(value):
            raise DeploymentProfileError(
                f"{where}: {key!r} must not contain `${{` or `%{{`: Terraform would read it as a template"
            )
        if not key or len(key) > _TAG_KEY_MAX or key != key.strip() or _TAG_KEY_FORBIDDEN.search(key):
            raise DeploymentProfileError(
                f"{where}: key {key!r} must be 1-{_TAG_KEY_MAX} characters, with no edge spaces "
                "and none of = , < > % & \\ ? /"
            )
        if not value or len(value) > _TAG_VALUE_MAX:
            raise DeploymentProfileError(f"{where}: the value of {key!r} must be 1-{_TAG_VALUE_MAX} characters")
    return dict(tags)


def _validate_platform(document: object, *, source: str) -> str:
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: spec.platform must be an object with 'version'")
    _forbid_unexpected(document, _PLATFORM_FIELDS, where=f"{source}: spec.platform")
    version = document.get("version")
    if not isinstance(version, str) or not (
        _RELEASE_LINE_PATTERN.fullmatch(version) or RELEASE_VERSION_PATTERN.fullmatch(version)
    ):
        raise DeploymentProfileError(
            f"{source}: spec.platform.version must be a release line like '0.9' or a release like '0.9.2' "
            "(a pre-release reads '0.9.0-beta.1')"
        )
    return version


def _validate_provider(document: object, *, source: str) -> ProviderSpec:
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: spec.provider must be an object")
    _forbid_unexpected(document, _PROVIDER_FIELDS, where=f"{source}: spec.provider")
    if "type" not in document:
        raise DeploymentProfileError(f"{source}: spec.provider: missing required field 'type'")
    try:
        provider = Provider(document["type"])
    except ValueError as exc:
        raise DeploymentProfileError(
            f"{source}: spec.provider.type must be one of {[member.value for member in Provider]!r}"
        ) from exc
    region = document.get("region")
    if region is not None and not isinstance(region, str):
        raise DeploymentProfileError(f"{source}: spec.provider.region must be a string")
    if provider in _LOCAL_LIKE and region is not None:
        raise DeploymentProfileError(
            f"{source}: spec.provider.region must not be set when spec.provider.type is '{provider.value}'"
        )
    if provider in _EXAMPLE_REGIONS and not region:
        raise DeploymentProfileError(
            f"{source}: spec.provider.region is required for {provider.value} (e.g. {_EXAMPLE_REGIONS[provider]})"
        )
    resource_group, create_resource_group = _validate_azure_account(document, provider, source=source)
    account = None if provider is Provider.AZURE else _validate_account(document, provider, source=source)
    tags = _validate_tags(document, provider, source=source)
    cluster = document.get("cluster")
    if provider != Provider.ONPREM:
        if "cluster" in document:
            raise DeploymentProfileError(
                f"{source}: spec.provider.cluster is only valid when spec.provider.type is 'onprem'"
            )
        return ProviderSpec(
            type=provider,
            region=region,
            account=account,
            resource_group=resource_group,
            create_resource_group=create_resource_group,
            tags=tags,
        )
    if not isinstance(cluster, Mapping):
        raise DeploymentProfileError(f"{source}: spec.provider.cluster must be an object with a 'context'")
    _forbid_unexpected(cluster, {"context"}, where=f"{source}: spec.provider.cluster")
    context = cluster.get("context")
    if not isinstance(context, str) or not context:
        raise DeploymentProfileError(f"{source}: spec.provider.cluster.context must be a non-empty string")
    return ProviderSpec(type=provider, region=region, cluster_context=context)


def _validate_size(spec: Mapping[str, Any], block: str, *, source: str) -> Size:
    """`spec.query.size` / `spec.storage.size`: optional, `small` by default."""
    if block not in spec:
        return Size.SMALL
    document = spec[block]
    if block == "query" and isinstance(document, Mapping):
        # `_engine` validates it; a stage's own query block has no engine, so `_size_block` refuses it there.
        document = {key: value for key, value in document.items() if key != "engine"}
    if block == "storage" and isinstance(document, Mapping):
        # The adapter block is validated separately; only size reaches the sizing parser.
        document = {
            key: value
            for key, value in document.items()
            if key not in ("adapter", "endpoint", "region", "storage_class")
        }
    return _size_block(document, where=f"{source}: spec.{block}") or Size.SMALL


def _kubernetes_version(spec: Mapping[str, Any], provider: Provider, *, source: str) -> str:
    """`spec.cluster.kubernetes_version`: `latest` (the default) or a minor version; cloud providers only."""
    cluster = spec.get("cluster")
    if not isinstance(cluster, Mapping) or "kubernetes_version" not in cluster:
        return KUBERNETES_LATEST
    where = f"{source}: spec.cluster.kubernetes_version"
    if provider is Provider.LOCAL:
        raise DeploymentProfileError(f"{where} is not accepted on provider 'local': kind pins its node image")
    if provider is Provider.ONPREM:
        raise DeploymentProfileError(f"{where} is not accepted on provider 'onprem': the cluster is not olf's")
    version = cluster["kubernetes_version"]
    if isinstance(version, str) and _KUBERNETES_PATCH_PATTERN.fullmatch(version):
        raise DeploymentProfileError(f"{where} takes a minor version like '1.32', not a patch version ({version!r})")
    if not isinstance(version, str) or not (
        version == KUBERNETES_LATEST or _KUBERNETES_MINOR_PATTERN.fullmatch(version)
    ):
        raise DeploymentProfileError(f"{where} must be 'latest' or a minor version like '1.32'")
    return version


def _api_access_cidrs(spec: Mapping[str, Any], provider: Provider, *, source: str) -> tuple[str, ...]:
    """`spec.cluster.api_access_cidrs`: the IPv4 CIDR blocks allowed to reach the cloud cluster's Kubernetes API."""
    cluster = spec.get("cluster")
    if not isinstance(cluster, Mapping) or "api_access_cidrs" not in cluster:
        return ()
    where = f"{source}: spec.cluster.api_access_cidrs"
    if provider in _LOCAL_LIKE:
        raise DeploymentProfileError(
            f"{where} is not accepted on provider {provider.value!r}: the cluster is not olf's"
        )
    value = cluster["api_access_cidrs"]
    if not isinstance(value, list) or not value:
        raise DeploymentProfileError(f"{where} must be a non-empty list of CIDR blocks such as 203.0.113.0/24")
    networks: list[str] = []
    for entry in value:
        try:
            network = ipaddress.ip_network(entry, strict=True) if isinstance(entry, str) else None
        except ValueError:
            network = None
        if network is None:
            raise DeploymentProfileError(f"{where} entries must be CIDR blocks such as 203.0.113.0/24, got {entry!r}")
        if network.prefixlen == 0:
            raise DeploymentProfileError(f"{where} may not allow every address ({entry!r})")
        if network.version != 4:
            raise DeploymentProfileError(
                f"{where} takes IPv4 CIDR blocks: the {provider.value} Kubernetes API allowlist is IPv4 ({entry!r})"
            )
        networks.append(str(network))
    return tuple(networks)


def _nodes(
    spec: Mapping[str, Any], provider: Provider, *, source: str, distribution_root: Path | None
) -> NodesSpec | None:
    """`spec.cluster.nodes`: the node pool keys of a cloud provider; `type` must be in `release/node-sizes.yaml`."""
    cluster = spec.get("cluster")
    if not isinstance(cluster, Mapping) or "nodes" not in cluster:
        return None
    where = f"{source}: spec.cluster.nodes"
    if provider in _LOCAL_LIKE:
        raise DeploymentProfileError(
            f"{where} is not accepted on provider {provider.value!r}: the cluster is not olf's"
        )
    value = cluster["nodes"]
    if not isinstance(value, Mapping) or not value:
        raise DeploymentProfileError(f"{where} must be a non-empty object")
    if provider is Provider.OVHCLOUD and "disk_gb" in value:
        raise DeploymentProfileError(f"{where}.disk_gb is not accepted on provider 'ovhcloud': the flavor fixes it")
    _forbid_unexpected(value, set(NODE_KEYS[provider]), where=where)
    disk_minimum = MIN_AZURE_NODE_DISK_GB if provider is Provider.AZURE else MIN_NODE_DISK_GB
    for key, minimum in (("count", 1), ("min", 1), ("max", 1), ("disk_gb", disk_minimum)):
        if key in value and (type(value[key]) is not int or value[key] < minimum):
            raise DeploymentProfileError(f"{where}.{key} must be an integer of at least {minimum}")
    if ("min" in value) != ("max" in value):
        raise DeploymentProfileError(f"{where}: set 'min' and 'max' together")
    if "min" in value:
        if "count" in value:
            raise DeploymentProfileError(f"{where}: set 'count', or 'min' and 'max', not both")
        if value["min"] > value["max"]:
            raise DeploymentProfileError(f"{where}.min may not exceed max")
    if "type" in value:
        catalogue = (distribution_root or config.distribution_root()) / "release/node-sizes.yaml"
        try:
            types = yaml.safe_load(catalogue.read_text("utf-8"))["types"][provider.value]
        except (OSError, yaml.YAMLError, KeyError, TypeError) as exc:
            raise DeploymentProfileError(
                f"{where}.type: cannot read the {provider.value} types in {catalogue}"
            ) from exc
        if not isinstance(value["type"], str) or value["type"] not in types:
            raise DeploymentProfileError(
                f"{where}.type {value['type']!r} is not a {provider.value} type listed in {catalogue}"
            )
    return NodesSpec(**value)


def _validate_adapters(spec: Mapping[str, Any], provider: Provider, *, source: str) -> None:
    for capability, default in vars(_DEFAULT_ADAPTERS[provider]).items():
        if capability not in spec:
            continue
        document = spec[capability]
        field = "backend" if capability == "state" else "adapter"
        where = f"{source}: spec.{capability}"
        if not isinstance(document, Mapping):
            raise DeploymentProfileError(f"{where} must be an object")
        allowed = {field, "size"} if capability == "storage" else {field}
        external = capability == "storage" and provider is Provider.ONPREM
        if external:
            allowed |= {"endpoint", "region", "storage_class"}
        if capability == "cluster":
            allowed |= {"kubernetes_version", "api_access_cidrs", "nodes"}
        kubernetes_state = capability == "state" and provider == Provider.ONPREM
        if kubernetes_state:
            allowed |= {"namespace", *_STATE_STORE_FIELDS}
        _forbid_unexpected(document, allowed, where=where)
        value = document.get(field, default)
        if kubernetes_state:
            store_fields = sorted(_STATE_STORE_FIELDS & document.keys())
            if value == "s3" and "namespace" not in document:
                continue
            if value == "kubernetes" and not store_fields:
                continue
            if value != "s3" and store_fields:
                raise DeploymentProfileError(f"{where}.{store_fields[0]} is only valid with {field} 's3'")
            if "namespace" in document and value != "kubernetes":
                raise DeploymentProfileError(f"{where}.namespace is only valid with {field} 'kubernetes'")
        if value != default and not (external and value == "s3_compatible"):
            raise DeploymentProfileError(
                f"{where}.{field} {value!r} has no implementation on provider {provider.value!r}; "
                f"use {default!r} until {_ADAPTER_TRACKERS[capability]} lands"
            )


def _endpoint(endpoint: object, *, field: str, source: str) -> str:
    """An http(s) store URL without credentials."""
    parts = None
    if isinstance(endpoint, str) and re.fullmatch(STORAGE_ENDPOINT_PATTERN, endpoint):
        try:
            parts = urlsplit(endpoint)
        except ValueError:  # an invalid bracketed address
            parts = None
    if parts is None or parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise DeploymentProfileError(
            f"{source}: {field} must be an http(s) URL without credentials, e.g. https://s3.example.internal:9000"
        )
    return str(endpoint)


def _external_storage(spec: Mapping[str, Any], *, source: str) -> tuple[str | None, str]:
    """`spec.storage` of an onprem profile: the customer's store endpoint and region, or (None, default).

    The access key is never a profile field; it comes from the environment at deploy time."""
    document = spec.get("storage", {})
    named = {key for key in ("endpoint", "region") if key in document}
    if document.get("adapter") != "s3_compatible":
        if named:
            raise DeploymentProfileError(
                f"{source}: spec.storage.{sorted(named)[0]} needs spec.storage.adapter 's3_compatible'"
            )
        return None, DEFAULT_STORAGE_REGION
    endpoint = _endpoint(document.get("endpoint"), field="spec.storage.endpoint", source=source)
    region = document.get("region", DEFAULT_STORAGE_REGION)
    if not isinstance(region, str) or not region:
        raise DeploymentProfileError(f"{source}: spec.storage.region must be a non-empty string")
    return endpoint, region


def _storage_class(spec: Mapping[str, Any], *, source: str) -> str | None:
    """`spec.storage.storage_class` (onprem only; `_validate_adapters` refuses it elsewhere)."""
    name = spec.get("storage", {}).get("storage_class")
    if name is None:
        return None
    if not isinstance(name, str) or len(name) > 253 or not _STORAGE_CLASS_NAME.fullmatch(name):
        raise DeploymentProfileError(
            f"{source}: spec.storage.storage_class must be a StorageClass name (lowercase letters, digits, '-' and "
            "'.', at most 253 characters)"
        )
    return name


def _state_store(spec: Mapping[str, Any], *, source: str) -> StateStore | None:
    """The bucket of onprem's `state.backend: s3`; `_validate_adapters` has checked the block's shape. The access key
    is never a profile field: it comes from the environment at deploy time."""
    state = spec.get("state")
    if not isinstance(state, Mapping) or state.get("backend") != "s3":
        return None
    endpoint = _endpoint(state.get("endpoint"), field="spec.state.endpoint", source=source)
    bucket = state.get("bucket")
    if not isinstance(bucket, str) or not _BUCKET_NAME.fullmatch(bucket) or ".." in bucket:
        raise DeploymentProfileError(
            f"{source}: spec.state.bucket is required with backend 's3' and must be an S3 bucket name "
            "(3 to 63 lowercase letters, digits, '.' and '-', starting and ending with a letter or digit)"
        )
    region = state.get("region", DEFAULT_STORAGE_REGION)
    if not isinstance(region, str) or not region:
        raise DeploymentProfileError(f"{source}: spec.state.region must be a non-empty string")
    return StateStore(endpoint=endpoint, bucket=bucket, region=region)


def _state_namespace(spec: Mapping[str, Any], *, source: str) -> str | None:
    """The namespace of onprem's `state.backend: kubernetes`; `_validate_adapters` has checked the block's shape."""
    state = spec.get("state")
    if not isinstance(state, Mapping) or state.get("backend") != "kubernetes":
        return None
    namespace = state.get("namespace")
    if not isinstance(namespace, str) or not _NAMESPACE_NAME.fullmatch(namespace):
        raise DeploymentProfileError(
            f"{source}: spec.state.namespace is required with backend 'kubernetes' and must be a namespace name "
            "(lowercase letters, digits and '-', at most 63 characters)"
        )
    from olf.common.deployment.context import SHARED_NAMESPACE, stage_namespace

    # Terraform adopts and destroys these; every stage name counts, so enabling a stage later cannot collide.
    if namespace in {SHARED_NAMESPACE, *(stage_namespace(stage) for stage in StageName)}:
        raise DeploymentProfileError(
            f"{source}: spec.state.namespace {namespace!r} is a namespace olf manages; the state namespace must be "
            "outside the namespaces olf manages"
        )
    return namespace


def _engine[E: (QueryEngine, ComputeEngine, MaintenanceEngine)](
    spec: Mapping[str, Any], block: str, engines: type[E], *, source: str, default: str = "trino"
) -> E:
    """An optional `spec.<block>.engine`."""
    document = spec.get(block, {})
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: spec.{block} must be an object")
    try:
        return engines(document.get("engine", default))
    except ValueError as exc:
        raise DeploymentProfileError(
            f"{source}: spec.{block}.engine must be one of {[member.value for member in engines]!r}"
        ) from exc


def _query_engine(spec: Mapping[str, Any], provider: Provider, preset: Preset, *, source: str) -> QueryEngine:
    engine = _engine(spec, "query", QueryEngine, source=source)
    if engine is QueryEngine.DUCKDB and (preset is not Preset.SLIM or provider not in _LOCAL_LIKE):
        # Trino stays deployed beside it for Superset and OpenMetadata, so DuckDB only fits the Slim stack on a
        # local-like root. That every enabled stage's store vends credentials is known only from the stage contracts,
        # so activation checks it (require_vended_storage).
        raise DeploymentProfileError(
            f"{source}: spec.query.engine 'duckdb' is experimental and runs only on the 'slim' preset on providers "
            f"{', '.join(repr(p.value) for p in _LOCAL_LIKE)}; use 'trino'"
        )
    return engine


def _compute_engine(spec: Mapping[str, Any], provider: Provider, *, source: str) -> ComputeEngine:
    if "compute" in spec and isinstance(spec["compute"], Mapping):
        _forbid_unexpected(spec["compute"], {"engine"}, where=f"{source}: spec.compute")
    engine = _engine(spec, "compute", ComputeEngine, source=source)
    if engine is not ComputeEngine.TRINO and provider not in _IN_POD_ENGINE_PROVIDERS:
        # AWS catalogs Gold in Glue, which no in-pod engine's profile writes through; Azure has not run them.
        raise DeploymentProfileError(
            f"{source}: spec.compute.engine '{engine.value}' runs only on providers "
            f"{', '.join(repr(p.value) for p in _IN_POD_ENGINE_PROVIDERS)}; use 'trino'"
        )
    return engine


def _maintenance_engine(spec: Mapping[str, Any], provider: Provider, *, source: str) -> MaintenanceEngine:
    if isinstance(document := spec.get("maintenance"), Mapping):
        if moved := [layer for layer in MAINTENANCE_LAYERS if layer in document]:
            raise DeploymentProfileError(
                f"{source}: spec.maintenance no longer holds {' or '.join(moved)}: move it, unchanged, to the top "
                f"level of the project's lakehouse_code/{MAINTENANCE_POLICY_FILE}"
            )
        _forbid_unexpected(document, {"engine"}, where=f"{source}: spec.maintenance")
    in_pod = provider in _IN_POD_ENGINE_PROVIDERS
    default = MaintenanceEngine.BERGMAN if in_pod else MaintenanceEngine.TRINO
    engine = _engine(spec, "maintenance", MaintenanceEngine, source=source, default=default)
    if engine is MaintenanceEngine.BERGMAN and not in_pod:
        # AWS catalogs its tables in Glue, and Azure has not run it.
        raise DeploymentProfileError(
            f"{source}: spec.maintenance.engine 'bergman' runs only on providers "
            f"{', '.join(repr(p.value) for p in _IN_POD_ENGINE_PROVIDERS)}; use 'trino'"
        )
    return engine


def _size_block(document: object, *, where: str) -> Size | None:
    """One `{size}` object; None when it names no size, so a stage can fall back to `spec.query.size`."""
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{where} must be an object")
    _forbid_unexpected(document, _SIZE_BLOCK_FIELDS, where=where)
    if "size" not in document:
        return None
    try:
        size = Size(document["size"])
    except ValueError as exc:
        raise DeploymentProfileError(f"{where}.size must be one of {[member.value for member in Size]!r}") from exc
    return size


def _validate_access(document: object, *, source: str, provider: Provider) -> AccessSpec:
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: spec.access must be an object")
    if "issuer" in document:
        raise DeploymentProfileError(
            f"{source}: spec.access.issuer was renamed spec.access.tls in v1beta1; rename the key "
            "(`olf project migrate` does it)"
        )
    _forbid_unexpected(document, _ACCESS_FIELDS, where=f"{source}: spec.access")
    defaults = AccessSpec()
    base_domain = document.get("base_domain", defaults.base_domain)
    if not isinstance(base_domain, str) or not _BASE_DOMAIN_PATTERN.fullmatch(base_domain):
        raise DeploymentProfileError(f"{source}: spec.access.base_domain must be a lowercase DNS name with a dot")
    # Plain HTTP is only valid on the local provider, and on a cloud reached through a forward, so the other
    # providers (whose roots do not read the block) default to the mode a real install would name.
    localhost = base_domain.endswith(".localhost")
    if localhost and provider == Provider.ONPREM:
        # No CoreDNS rewrite on onprem (the customer's cluster DNS is untouched), so pods cannot resolve it.
        raise DeploymentProfileError(
            f"{source}: spec.access.base_domain '{base_domain}' ends in '.localhost', which provider 'onprem' "
            "cannot resolve from pods; use a DNS name your cluster resolves"
        )
    plain = provider == Provider.LOCAL or (provider in _FORWARDED_CLOUDS and localhost)
    default_tls = defaults.tls if plain else ("acme" if provider in _FORWARDED_CLOUDS else "local-ca")
    tls = document.get("tls", default_tls)
    if tls not in _TLS_MODES:
        raise DeploymentProfileError(f"{source}: spec.access.tls must be one of {list(_TLS_MODES)!r}, got {tls!r}")
    if provider in _FORWARDED_CLOUDS and tls != ("none" if localhost else "acme"):
        raise DeploymentProfileError(
            f"{source}: provider '{provider}' needs spec.access.tls 'none' with a base_domain ending in '.localhost' "
            "(reached through `olf infra forward`), or tls 'acme' with a public base_domain (published, ADR 0013 D9)"
        )
    if tls == "acme" and provider not in _FORWARDED_CLOUDS:
        raise DeploymentProfileError(f"{source}: spec.access.tls 'acme' is only built for scaleway and ovhcloud")
    acme_email = document.get("acme_email")
    if tls == "acme" and (not isinstance(acme_email, str) or not _EMAIL_PATTERN.fullmatch(acme_email)):
        raise DeploymentProfileError(
            f"{source}: spec.access.acme_email is required with tls 'acme' and must be an email address"
        )
    if tls != "acme" and acme_email is not None:
        raise DeploymentProfileError(f"{source}: spec.access.acme_email is only valid with tls 'acme', got tls {tls!r}")
    acme_dns01 = _validate_acme_dns01(document.get("acme_dns01"), tls=tls, source=source)
    # Plain HTTP is safe only where the browser treats the host as loopback and a
    # secure context: *.localhost, on the local kind cluster or behind a forward (ADR 0013).
    if tls == "none" and (provider not in (*_LOCAL_LIKE, *_FORWARDED_CLOUDS) or not localhost):
        raise DeploymentProfileError(
            f"{source}: spec.access.tls 'none' (plain HTTP) requires provider 'local', 'scaleway' or 'ovhcloud' "
            "and a base_domain ending in '.localhost'"
        )
    # The customer's edge terminates HTTPS for a public name; nothing upstream can do that for *.localhost.
    if tls == "external" and base_domain.endswith(".localhost"):
        raise DeploymentProfileError(
            f"{source}: spec.access.tls 'external' needs a public base_domain; "
            f"'{base_domain}' ends in '.localhost', where no upstream proxy can terminate TLS"
        )
    # Without the CoreDNS rewrite, pods (Superset OIDC discovery) reach the issuer through the customer's edge,
    # which no egress policy admits.
    if tls == "external" and provider == Provider.ONPREM:
        raise DeploymentProfileError(
            f"{source}: spec.access.tls 'external' is not supported on provider 'onprem' yet; use 'local-ca'"
        )
    proxies = _validate_trusted_proxies(document.get("trusted_proxies"), tls=tls, source=source)
    return AccessSpec(
        base_domain=base_domain,
        tls=tls,
        trusted_proxies=proxies,
        acme_email=acme_email,
        acme_dns01=acme_dns01,
        portal_enabled=_validate_portal(document.get("portal"), source=source),
    )


def _validate_portal(value: object, *, source: str) -> bool:
    where = f"{source}: spec.access.portal"
    if value is None:
        return True
    if not isinstance(value, Mapping):
        raise DeploymentProfileError(f"{where} must be an object")
    _forbid_unexpected(value, _PORTAL_FIELDS, where=where)
    return _bool(value.get("enabled", True), field="spec.access.portal.enabled", source=source)


def _validate_acme_dns01(value: object, *, tls: str, source: str) -> AcmeDns01Spec | None:
    where = f"{source}: spec.access.acme_dns01"
    if value is None:
        return None
    if tls != "acme":
        raise DeploymentProfileError(f"{where} is only valid with tls 'acme', got tls {tls!r}")
    if not isinstance(value, Mapping):
        raise DeploymentProfileError(f"{where} must be an object")
    _forbid_unexpected(value, _ACME_DNS01_FIELDS, where=where)
    if value.get("provider") != "cloudflare":
        raise DeploymentProfileError(f"{where}.provider is required and must be 'cloudflare'")
    ref = value.get("api_token_secret_ref")
    ref_where = f"{where}.api_token_secret_ref"
    if not isinstance(ref, Mapping):
        raise DeploymentProfileError(f"{ref_where} is required and must be an object")
    _forbid_unexpected(ref, _ACME_DNS01_REF_FIELDS, where=ref_where)
    if "name" not in ref:
        raise DeploymentProfileError(f"{ref_where}: missing required field 'name'")
    spec = AcmeDns01Spec(secret_name=ref["name"], **({"secret_key": ref["key"]} if "key" in ref else {}))
    if not is_secret_name(spec.secret_name):
        raise DeploymentProfileError(f"{ref_where}.name is not a valid Kubernetes Secret name")
    if not is_secret_key(spec.secret_key):
        raise DeploymentProfileError(f"{ref_where}.key is not a valid Kubernetes Secret key")
    return spec


def _validate_trusted_proxies(value: object, *, tls: str, source: str) -> tuple[str, ...]:
    where = f"{source}: spec.access.trusted_proxies"
    if tls != "external":
        if value is not None:
            raise DeploymentProfileError(f"{where} is only valid with tls 'external', got tls {tls!r}")
        return ()
    if not isinstance(value, list) or not value:
        raise DeploymentProfileError(
            f"{where} is required with tls 'external': list the CIDR blocks of your proxy or load balancer, "
            "the only peers whose X-Forwarded-Proto and X-Forwarded-Host are trusted"
        )
    networks: list[str] = []
    for entry in value:
        try:
            network = ipaddress.ip_network(entry, strict=True) if isinstance(entry, str) else None
        except ValueError:
            network = None
        if network is None:
            raise DeploymentProfileError(f"{where} entries must be CIDR blocks such as 203.0.113.0/24, got {entry!r}")
        if network.prefixlen == 0:
            raise DeploymentProfileError(f"{where} may not trust every address ({entry!r})")
        networks.append(str(network))
    return tuple(networks)


def _known_roles(*, where: str, distribution_root: Path | None) -> list[str]:
    # Fail closed on a role the product does not define (release/identity-roles.yaml).
    roles_file = (distribution_root or config.distribution_root()) / "release/identity-roles.yaml"
    try:
        return list(yaml.safe_load(roles_file.read_text("utf-8"))["precedence"])
    except OSError as exc:
        raise DeploymentProfileError(f"{where}: cannot read {roles_file}: {exc.strerror}") from exc


def _validate_github(document: object, *, where: str, distribution_root: Path | None) -> GitHubSpec:
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{where} must be an object")
    _forbid_unexpected(document, _GITHUB_FIELDS, where=where)
    missing = sorted(_GITHUB_REQUIRED - set(document))
    if missing:
        raise DeploymentProfileError(f"{where}: missing required field(s) {missing!r}")
    org = document["organization"]
    if not isinstance(org, str) or not _GITHUB_ORG.fullmatch(org):
        raise DeploymentProfileError(f"{where}.organization must be a GitHub organisation name")
    # Kept as written: GitHub preserves the case of an organisation login and
    # Dex compares a team's organization.login with this value exactly, so a
    # case variant refuses every member ("user in org but no teams"). Slugs,
    # by contrast, are always lowercase on GitHub and are lowercased below.
    raw = document["teams"]
    if not isinstance(raw, Mapping) or not raw:
        raise DeploymentProfileError(f"{where}.teams must be a non-empty object")
    roles = _known_roles(where=f"{where}.teams", distribution_root=distribution_root)
    lowered: dict[str, list[str]] = {}
    for role, slugs in raw.items():
        if role not in roles:
            raise DeploymentProfileError(f"{where}.teams names unknown role {role!r}")
        if not isinstance(slugs, list) or not slugs or not all(isinstance(s, str) for s in slugs):
            raise DeploymentProfileError(f"{where}.teams.{role} must be a non-empty list of team slugs")
        slugs = [s.lower() for s in slugs]
        bad = [s for s in slugs if not _GITHUB_SLUG.fullmatch(s)]
        if bad:
            raise DeploymentProfileError(
                f"{where}.teams.{role}: {bad!r} is not a team slug; use the slug as GitHub shows it in the team URL"
            )
        lowered[role] = slugs
        if len(set(slugs)) != len(slugs):
            raise DeploymentProfileError(f"{where}.teams.{role} must not repeat a team slug")
    every = [s for slugs in lowered.values() for s in slugs]
    if len(set(every)) != len(every):
        raise DeploymentProfileError(f"{where}.teams must not map one team to more than one role")
    ref = document["oauth_app_secret_ref"]
    ref_where = f"{where}.oauth_app_secret_ref"
    if not isinstance(ref, Mapping):
        raise DeploymentProfileError(f"{ref_where} must be an object")
    _forbid_unexpected(ref, _GITHUB_SECRET_REF_FIELDS, where=ref_where)
    if "name" not in ref:
        raise DeploymentProfileError(f"{ref_where}: missing required field 'name'")
    oauth = GitHubOAuthRef(**ref)
    checks = (("name", is_secret_name), ("client_id_key", is_secret_key), ("client_secret_key", is_secret_key))
    for field, valid in checks:
        if not valid(getattr(oauth, field)):
            raise DeploymentProfileError(f"{ref_where}.{field} is not a valid Kubernetes Secret {field.split('_')[-1]}")
    if oauth.client_id_key == oauth.client_secret_key:
        raise DeploymentProfileError(f"{ref_where}: client_id_key and client_secret_key must differ")
    host = document.get("host")
    if host is not None and (not isinstance(host, str) or len(host) > 253 or not _HOSTNAME_PATTERN.fullmatch(host)):
        raise DeploymentProfileError(f"{where}.host must be a hostname, without a scheme or path")
    teams = MappingProxyType({role: tuple(slugs) for role, slugs in lowered.items()})
    return GitHubSpec(organization=org, teams=teams, oauth_app_secret_ref=oauth, host=host)


def _image_repository(value: object, *, where: str) -> str:
    if not isinstance(value, str) or len(value) > 255 or not _IMAGE_REPOSITORY_PATTERN.fullmatch(value):
        raise DeploymentProfileError(
            f"{where} must be a registry repository such as ghcr.io/acme/lakehouse-code: "
            "host first, lowercase, no tag, digest or credentials"
        )
    return value


def _validate_project(document: object, *, source: str, provider: Provider) -> ProjectSpec:
    where = f"{source}: spec.project"
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{where} must be an object")
    _forbid_unexpected(document, _PROJECT_FIELDS, where=where)
    if not document:
        raise DeploymentProfileError(f"{where} must declare 'repository' or 'image'; omit the block for the example")
    repository = document.get("repository")
    if "repository" in document:
        try:
            parts = urlsplit(repository) if isinstance(repository, str) else None
        except ValueError:
            parts = None
        # No userinfo over https, and never a password: a token in a URL is a credential in the profile.
        if (
            parts is None
            or parts.scheme not in ("https", "ssh")
            or not parts.hostname
            or parts.password is not None
            or (parts.scheme == "https" and parts.username is not None)
            or parts.query
            or parts.fragment
            or not parts.path.strip("/")
            or re.search(r"\s", str(repository))
        ):
            raise DeploymentProfileError(
                f"{where}.repository must be an https:// or ssh:// URL without credentials, query or fragment"
            )
    image = None
    if "image" in document:
        raw = document["image"]
        if not isinstance(raw, Mapping):
            raise DeploymentProfileError(f"{where}.image must be an object")
        _forbid_unexpected(raw, _PROJECT_IMAGE_FIELDS, where=f"{where}.image")
        if "repository" not in raw:
            raise DeploymentProfileError(f"{where}.image: missing required field 'repository'")
        pull_secret_name = None
        if "pull_secret_ref" in raw:
            ref = raw["pull_secret_ref"]
            if not isinstance(ref, Mapping):
                raise DeploymentProfileError(f"{where}.image.pull_secret_ref must be an object")
            _forbid_unexpected(ref, _PULL_SECRET_REF_FIELDS, where=f"{where}.image.pull_secret_ref")
            if not is_secret_name(ref.get("name")):
                raise DeploymentProfileError(
                    f"{where}.image.pull_secret_ref.name is not a valid Kubernetes Secret name"
                )
            pull_secret_name = ref["name"]
        image = ProjectImageSpec(
            repository=_image_repository(raw["repository"], where=f"{where}.image.repository"),
            pull_secret_name=pull_secret_name,
        )
    # AWS and Azure have a registry of their own to default to; kind, an operator's cluster and the
    # S3-compatible clouds (Scaleway, OVHcloud) have none.
    if provider in (*_LOCAL_LIKE, Provider.SCALEWAY, Provider.OVHCLOUD) and image is None:
        raise DeploymentProfileError(
            f"{where}.image is required on provider '{provider.value}' (there is no default registry)"
        )
    return ProjectSpec(repository=repository, image=image)


def _validate_identity(document: object, *, source: str, distribution_root: Path | None = None) -> IdentitySpec:
    where = f"{source}: spec.identity"
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{where} must be an object")
    _forbid_unexpected(document, _IDENTITY_FIELDS, where=where)
    issuer = document.get("issuer")
    if issuer not in _IDENTITY_ISSUERS:
        raise DeploymentProfileError(f"{where}.issuer must be one of {list(_IDENTITY_ISSUERS)!r}")
    if issuer == "external":
        missing = sorted({"issuer_url", "role_claim", "role_mapping"} - set(document))
        if missing:
            raise DeploymentProfileError(f"{where}: issuer 'external' requires {missing!r}")
    github = None
    if issuer == "github":
        if "github" not in document:
            raise DeploymentProfileError(f"{where}: issuer 'github' requires 'github'")
        # The mapping is derived from `github`, so a second source could only disagree with it.
        applicable = sorted({"issuer_url", "role_claim", "role_mapping"} & set(document))
        if applicable:
            raise DeploymentProfileError(f"{where}: issuer 'github' derives its claims; remove {applicable!r}")
        github = _validate_github(document["github"], where=f"{where}.github", distribution_root=distribution_root)
    elif "github" in document:
        raise DeploymentProfileError(f"{where}.github requires issuer 'github'")
    issuer_url = document.get("issuer_url")
    if "issuer_url" in document:  # by key: an explicit null is invalid, not omitted
        try:
            _oidc_issuer_url(issuer_url, where=f"{where}.issuer_url")
        except ProviderContractError as exc:
            raise DeploymentProfileError(str(exc)) from exc
    role_claim = document.get("role_claim")
    if "role_claim" in document and (not isinstance(role_claim, str) or not role_claim):
        raise DeploymentProfileError(f"{where}.role_claim must be a non-empty string")
    mapping = None
    if "role_mapping" in document:
        raw = document["role_mapping"]
        if not isinstance(raw, Mapping) or not raw:
            raise DeploymentProfileError(f"{where}.role_mapping must be a non-empty object")
        roles = _known_roles(where=f"{where}.role_mapping", distribution_root=distribution_root)
        for role, values in raw.items():
            if role not in roles:
                raise DeploymentProfileError(f"{where}.role_mapping names unknown role {role!r}")
            if not isinstance(values, list) or not values or not all(isinstance(v, str) and v for v in values):
                raise DeploymentProfileError(f"{where}.role_mapping.{role} must be a non-empty list of strings")
            if len(set(values)) != len(values):
                raise DeploymentProfileError(f"{where}.role_mapping.{role} must not repeat a claim value")
        claims = [v for values in raw.values() for v in values]
        if len(set(claims)) != len(claims):
            raise DeploymentProfileError(f"{where}.role_mapping must not map one claim value to more than one role")
        mapping = MappingProxyType({role: tuple(values) for role, values in raw.items()})
    client_ids = document.get("client_ids")
    if "client_ids" in document:
        if issuer != "external":
            raise DeploymentProfileError(f"{where}.client_ids requires issuer 'external'")
        consumers = {"perimeter", "superset", "openmetadata", "olf-cli"}
        if not isinstance(client_ids, Mapping) or not client_ids or set(client_ids) - consumers:
            raise DeploymentProfileError(f"{where}.client_ids must be a non-empty object keyed by {sorted(consumers)}")
        if not all(isinstance(v, str) and v for v in client_ids.values()):
            raise DeploymentProfileError(f"{where}.client_ids values must be non-empty strings")
        client_ids = MappingProxyType(dict(client_ids))
    if github is not None:
        role_claim = "groups"
        mapping = MappingProxyType(
            {role: tuple(f"{github.organization}:{slug}" for slug in slugs) for role, slugs in github.teams.items()}
        )
    return IdentitySpec(
        issuer=issuer,
        issuer_url=issuer_url,
        role_claim=role_claim,
        role_mapping=mapping,
        client_ids=client_ids,
        github=github,
    )


def _object(document: object, allowed: set[str], *, where: str) -> Mapping[str, Any]:
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{where} must be an object")
    _forbid_unexpected(document, allowed, where=where)
    return document


def _require(document: Mapping[str, Any], required: set[str], *, where: str) -> None:
    missing = sorted(required - set(document))
    if missing:
        raise DeploymentProfileError(f"{where}: missing required field {missing[0]!r}")


def _optional_flag(document: Mapping[str, Any], *, where: str) -> bool | None:
    if "enabled" not in document:
        return None
    return _bool(document["enabled"], field=f"{where}.enabled", source=where.split(": ", 1)[0])


def _retention_days(document: Mapping[str, Any], *, where: str) -> int | None:
    if "retention_days" not in document:
        return None
    value = document["retention_days"]
    # bool is an int subclass; `retention_days: true` must not read as one day.
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_RETENTION_DAYS:
        raise DeploymentProfileError(f"{where}.retention_days must be an integer from 1 to {MAX_RETENTION_DAYS}")
    return value


def _validate_alert_receiver(document: object, *, where: str, enabled_stages: tuple[StageName, ...]) -> AlertReceiver:
    receiver = _object(document, _RECEIVER_FIELDS, where=where)
    _require(receiver, {"name", "type"}, where=where)
    name = receiver["name"]
    if not isinstance(name, str) or not _IDENTIFIER_PATTERN.fullmatch(name):
        raise DeploymentProfileError(f"{where}.name must match '{_IDENTIFIER_PATTERN_SOURCE}'")
    receiver_type = receiver["type"]
    if receiver_type not in _RECEIVER_TYPES:
        raise DeploymentProfileError(f"{where}.type must be one of {list(_RECEIVER_TYPES)!r}")
    required = _RECEIVER_REQUIRED_FIELDS[receiver_type]
    for field in sorted(_RECEIVER_TYPE_FIELDS - required):
        if field in receiver:
            raise DeploymentProfileError(f"{where}.{field} is not allowed on a {receiver_type!r} receiver")
    _require(receiver, required, where=where)
    secret_ref: SecretRef | None = None
    repository: str | None = None
    category: str | None = None
    if receiver_type == "webhook":
        ref = _object(receiver["secret_ref"], _SECRET_REF_FIELDS, where=f"{where}.secret_ref")
        _require(ref, _SECRET_REF_FIELDS, where=f"{where}.secret_ref")
        if not is_secret_name(ref["name"]):
            raise DeploymentProfileError(f"{where}.secret_ref.name must be a Kubernetes Secret name")
        if not is_secret_key(ref["key"]):
            raise DeploymentProfileError(f"{where}.secret_ref.key must be a Kubernetes Secret data key")
        secret_ref = SecretRef(name=ref["name"], key=ref["key"])
    else:
        repository = receiver["repository"]
        if not isinstance(repository, str) or not _RECEIVER_REPOSITORY_PATTERN.fullmatch(repository):
            raise DeploymentProfileError(
                f"{where}.repository must be 'owner/name' and match '{_RECEIVER_REPOSITORY_PATTERN_SOURCE}'"
            )
        category = receiver["category"]
        if not isinstance(category, str) or not category.strip():
            raise DeploymentProfileError(f"{where}.category must be a non-empty string")
    return AlertReceiver(
        name=name,
        type=receiver_type,
        secret_ref=secret_ref,
        repository=repository,
        category=category,
        stages=_receiver_stages(receiver["stages"], where=f"{where}.stages", enabled_stages=enabled_stages)
        if "stages" in receiver
        else None,
    )


def _receiver_stages(document: object, *, where: str, enabled_stages: tuple[StageName, ...]) -> tuple[StageName, ...]:
    enabled = [stage.value for stage in enabled_stages]
    if not isinstance(document, list) or not document:
        raise DeploymentProfileError(f"{where} must be a non-empty list of enabled stages {enabled!r}")
    for index, name in enumerate(document):
        if name not in enabled:
            raise DeploymentProfileError(f"{where}[{index}] must be an enabled stage, one of {enabled!r}")
    if len(set(document)) != len(document):
        raise DeploymentProfileError(f"{where} must not repeat a stage")
    return tuple(StageName(name) for name in document)


def _validate_observability(
    document: object, *, source: str, enabled_stages: tuple[StageName, ...]
) -> ObservabilitySpec:
    where = f"{source}: spec.observability"
    block = _object(document, _OBSERVABILITY_FIELDS, where=where)

    logs = _object(block.get("logs", {}), _LOGS_FIELDS, where=f"{where}.logs")
    archive_document = logs.get("archive", {})
    # `enabled` was never released and had one legal value (the archive is always on), so it fails instead of
    # lingering as a deprecated no-op; the message says what to delete.
    if isinstance(archive_document, Mapping) and "enabled" in archive_document:
        raise DeploymentProfileError(
            f"{where}.logs.archive.enabled was removed: the log archive is always on, so delete the field; "
            "logs.archive.retention_days sets how long it keeps logs"
        )
    archive = _object(archive_document, _ARCHIVE_FIELDS, where=f"{where}.logs.archive")
    search = _object(logs.get("search", {}), _ENABLED_FIELDS, where=f"{where}.logs.search")
    metrics = _object(block.get("metrics", {}), _METRICS_FIELDS, where=f"{where}.metrics")
    grafana = _object(block.get("grafana", {}), _ENABLED_FIELDS, where=f"{where}.grafana")
    alerts = _object(block.get("alerts", {}), _ALERTS_FIELDS, where=f"{where}.alerts")
    receivers = alerts.get("receivers", [])
    if not isinstance(receivers, list):
        raise DeploymentProfileError(f"{where}.alerts.receivers must be a list")
    parsed = tuple(
        _validate_alert_receiver(receiver, where=f"{where}.alerts.receivers[{index}]", enabled_stages=enabled_stages)
        for index, receiver in enumerate(receivers)
    )
    names = [receiver.name for receiver in parsed]
    if len(set(names)) != len(names):
        raise DeploymentProfileError(f"{where}.alerts.receivers must not repeat a name")
    platform = _platform_receivers(
        alerts.get("platform_receivers"), where=f"{where}.alerts.platform_receivers", declared=names
    )

    return ObservabilitySpec(
        archive_retention_days=_retention_days(archive, where=f"{where}.logs.archive"),
        search_enabled=bool(_optional_flag(search, where=f"{where}.logs.search")),
        metrics_enabled=_optional_flag(metrics, where=f"{where}.metrics"),
        metrics_retention_days=_retention_days(metrics, where=f"{where}.metrics"),
        grafana_enabled=bool(_optional_flag(grafana, where=f"{where}.grafana")),
        alert_receivers=parsed,
        alert_platform_receivers=platform,
    )


def _platform_receivers(document: object, *, where: str, declared: list[str]) -> tuple[str, ...] | None:
    if document is None:
        return None
    if not isinstance(document, list) or not document:
        raise DeploymentProfileError(f"{where} must be a non-empty list of receiver names {declared!r}")
    for index, name in enumerate(document):
        if name not in declared:
            raise DeploymentProfileError(f"{where}[{index}] must name a declared receiver, one of {declared!r}")
    if len(set(document)) != len(document):
        raise DeploymentProfileError(f"{where} must not repeat a receiver")
    return tuple(document)


def validate_deployment_profile(
    document: Mapping[str, Any], *, source: str = "openlakeforge.yaml", distribution_root: Path | None = None
) -> DeploymentProfile:
    """Validate a Deployment Profile envelope and build its typed
    model. Every rejection is fail-closed: unknown fields at any level,
    unknown stage names, an unsupported apiVersion/kind/preset/provider type,
    no stage enabled at all, and a UAT/PROD stage enabled while DEV is
    disabled (every promotion in the v0.3 model sources from DEV)."""
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: profile must contain a YAML object")
    _forbid_unexpected(document, _ENVELOPE_FIELDS, where=source)
    if document.get("apiVersion") == LEGACY_PROFILE_API_VERSION:
        raise DeploymentProfileError(
            f"{source}: apiVersion {LEGACY_PROFILE_API_VERSION!r} is no longer read; run `olf project migrate` "
            f"to rewrite the file to {PROFILE_API_VERSION!r}"
        )
    if document.get("apiVersion") != PROFILE_API_VERSION:
        raise DeploymentProfileError(
            f"{source}: unsupported apiVersion {document.get('apiVersion')!r}; expected {PROFILE_API_VERSION!r}"
        )
    if document.get("kind") != PROFILE_KIND:
        raise DeploymentProfileError(f"{source}: kind must be {PROFILE_KIND!r}")
    for field in ("metadata", "spec"):
        if field not in document:
            raise DeploymentProfileError(f"{source}: missing required field {field!r}")

    metadata = document["metadata"]
    if not isinstance(metadata, Mapping):
        raise DeploymentProfileError(f"{source}: metadata must be an object")
    _forbid_unexpected(metadata, _METADATA_FIELDS, where=f"{source}: metadata")
    if "name" not in metadata:
        raise DeploymentProfileError(f"{source}: metadata: missing required field 'name'")
    name = _identifier(metadata["name"], field="metadata.name", source=source)
    validate_bucket_prefix(name, field="metadata.name", source=source)

    spec = document["spec"]
    if not isinstance(spec, Mapping):
        raise DeploymentProfileError(f"{source}: spec must be an object")
    _forbid_unexpected(spec, _SPEC_FIELDS, where=f"{source}: spec")
    for field in ("provider", "preset", "stages"):
        if field not in spec:
            raise DeploymentProfileError(f"{source}: spec: missing required field {field!r}")

    provider = _validate_provider(spec["provider"], source=source)
    validate_bucket_prefix(name, field="metadata.name", source=source, provider=provider.type)
    _validate_adapters(spec, provider.type, source=source)

    try:
        preset = Preset(spec["preset"])
    except ValueError as exc:
        raise DeploymentProfileError(
            f"{source}: spec.preset must be one of {[member.value for member in Preset]!r}"
        ) from exc

    stages_document = spec["stages"]
    if not isinstance(stages_document, Mapping) or not stages_document:
        raise DeploymentProfileError(f"{source}: spec.stages must be a non-empty object")
    stages = tuple(
        _validate_stage(stage_name, stage_document, source=source)
        for stage_name, stage_document in stages_document.items()
    )

    if not any(stage.enabled for stage in stages):
        raise DeploymentProfileError(f"{source}: spec.stages: at least one stage must be enabled")
    dev = next((stage for stage in stages if stage.name == StageName.DEV), None)
    dev_enabled = dev is not None and dev.enabled
    for stage in stages:
        if stage.enabled and stage.name != StageName.DEV and not dev_enabled:
            raise DeploymentProfileError(
                f"{source}: spec.stages.{stage.name.value} cannot be enabled while 'dev' is disabled "
                "(every promotion sources from DEV)"
            )

    # Block presence is the switch (ADR 0013): `access: {}` is a valid way to ask for the defaults.
    access = _validate_access(spec["access"], source=source, provider=provider.type) if "access" in spec else None
    identity = (
        _validate_identity(spec["identity"], source=source, distribution_root=distribution_root)
        if "identity" in spec
        else None
    )
    if (
        provider.type in _FORWARDED_CLOUDS
        and access is not None
        and identity is not None
        and access.base_domain.endswith(".localhost")
    ):
        # The root signs people in on the public route hostnames; an unpublished *.localhost access has none.
        raise DeploymentProfileError(
            f"{source}: spec.identity on {provider.type} needs a published spec.access "
            "(a public base_domain with tls 'acme'); remove it to use the unpublished *.localhost access"
        )
    project = _validate_project(spec["project"], source=source, provider=provider.type) if "project" in spec else None
    if provider.type in _LOCAL_LIKE and identity is not None and access is None:
        raise DeploymentProfileError(
            f"{source}: spec.identity requires spec.access on the local provider (sign-in needs the route hostnames)"
        )
    # No identity block means authentication off (ADR 0014): admin on every
    # service, so it is allowed only where nothing is reachable beyond the
    # operator's machine. The AWS and Azure roots publish no routes, so
    # without spec.access they are reached only through `olf infra forward`; a
    # cloud spec.access asks for routes and so needs identity first.
    published = access is not None and (
        provider.type not in (Provider.LOCAL, *_FORWARDED_CLOUDS) or not access.base_domain.endswith(".localhost")
    )
    if identity is None and published:
        raise DeploymentProfileError(
            f"{source}: a profile without spec.identity (authentication off) publishes nothing beyond this machine: "
            "use no spec.access, or on provider 'local', 'scaleway' or 'ovhcloud' a base_domain ending in '.localhost'"
            " (on 'onprem' any spec.access is published: Traefik is reachable from the network)"
        )
    observability = (
        _validate_observability(
            spec["observability"],
            source=source,
            enabled_stages=tuple(stage.name for stage in stages if stage.enabled),
        )
        if "observability" in spec
        else None
    )
    for index, receiver in enumerate(observability.alert_receivers if observability else ()):
        if receiver.type == "github-discussions" and (identity is None or identity.issuer != "github"):
            raise DeploymentProfileError(
                f"{source}: spec.observability.alerts.receivers[{index}] ({receiver.name!r}) is a "
                "'github-discussions' receiver, which posts as the GitHub App: it requires "
                "spec.identity.issuer 'github'"
            )
    if (
        provider.type in (Provider.AWS, Provider.SCALEWAY, Provider.OVHCLOUD)
        and "storage" in spec
        and "size" in spec["storage"]
    ):
        raise DeploymentProfileError(
            f"{source}: spec.storage is not available on provider '{provider.type.value}': object storage is "
            "managed there, so there is no self-hosted volume to size; remove spec.storage"
        )
    query_size = _validate_size(spec, "query", source=source)
    if provider.type in _UNSIZED_QUERY_PROVIDERS and any(
        size not in (None, Size.SMALL) for size in (query_size, *(stage.query_size for stage in stages))
    ):
        raise DeploymentProfileError(
            f"{source}: query.size above 'small' is not available on provider '{provider.type.value}' yet: its "
            "Terraform root does not size Trino from the profile, so the size would be ignored"
        )
    jobs_size = _validate_size(spec, "jobs", source=source)
    if provider.type not in _JOB_SIZED_PROVIDERS and jobs_size is not Size.SMALL:
        raise DeploymentProfileError(
            f"{source}: spec.jobs.size above 'small' is not available on provider '{provider.type.value}' yet: its "
            "Terraform root does not size the Floe Job or the run pods from the profile, so the size would be ignored"
        )
    storage_endpoint, storage_region = (
        _external_storage(spec, source=source) if provider.type is Provider.ONPREM else (None, DEFAULT_STORAGE_REGION)
    )
    return DeploymentProfile(
        name=name,
        provider=provider,
        preset=preset,
        stages=stages,
        access=access,
        identity=identity,
        project=project,
        query_engine=_query_engine(spec, provider.type, preset, source=source),
        compute_engine=_compute_engine(spec, provider.type, source=source),
        maintenance_engine=_maintenance_engine(spec, provider.type, source=source),
        query_size=query_size,
        storage_size=_validate_size(spec, "storage", source=source),
        jobs_size=jobs_size,
        observability=observability,
        storage_endpoint=storage_endpoint,
        storage_region=storage_region,
        storage_class=_storage_class(spec, source=source),
        state_namespace=_state_namespace(spec, source=source),
        state_store=_state_store(spec, source=source) if provider.type is Provider.ONPREM else None,
        platform_version=_validate_platform(spec["platform"], source=source) if "platform" in spec else None,
        kubernetes_version=_kubernetes_version(spec, provider.type, source=source),
        api_access_cidrs=_api_access_cidrs(spec, provider.type, source=source),
        nodes=_nodes(spec, provider.type, source=source, distribution_root=distribution_root),
    )


def load_deployment_profile(path: str | Path, *, distribution_root: Path | None = None) -> DeploymentProfile:
    """Load and validate the Deployment Profile at ``path``."""
    source = str(path)
    with Path(path).open(encoding="utf-8") as handle:
        document = yaml.safe_load(handle)
    if not isinstance(document, Mapping):
        raise DeploymentProfileError(f"{source}: profile must contain a YAML object")
    return validate_deployment_profile(document, source=source, distribution_root=distribution_root)


def _preset_defaults(preset: Preset) -> StageCapabilities:
    enabled = preset == Preset.FULL
    return StageCapabilities(analytics=enabled, governance=enabled)


def _resolve_observability(profile: DeploymentProfile) -> ResolvedObservability:
    written = profile.observability or ObservabilitySpec()
    every_enabled_stage = tuple(name for name in StageName if (stage := profile.stage(name)) and stage.enabled)
    return ResolvedObservability(
        archive_retention_days=written.archive_retention_days or DEFAULT_ARCHIVE_RETENTION_DAYS,
        search_enabled=written.search_enabled,
        # Metrics are the one capability whose default follows the preset; an explicit value always wins.
        metrics_enabled=profile.preset == Preset.FULL if written.metrics_enabled is None else written.metrics_enabled,
        metrics_retention_days=written.metrics_retention_days or DEFAULT_METRICS_RETENTION_DAYS,
        grafana_enabled=written.grafana_enabled,
        alert_receivers=tuple(
            replace(receiver, stages=receiver.stages or every_enabled_stage) for receiver in written.alert_receivers
        ),
        alert_platform_receivers=written.alert_platform_receivers
        if written.alert_platform_receivers is not None
        else tuple(receiver.name for receiver in written.alert_receivers),
    )


def resolve_topology(profile: DeploymentProfile) -> DeploymentTopology:
    """Resolve a `DeploymentProfile` into one effective `DeploymentTopology`.

    A missing stage is disabled -- PROD is never created implicitly. An
    enabled stage without explicit `capabilities` takes the preset default;
    an explicit value always wins over the preset. A disabled stage always
    resolves both capabilities to `False`, regardless of what was written."""
    defaults = _preset_defaults(profile.preset)
    resolved: list[ResolvedStage] = []
    for stage_name in StageName:
        stage = profile.stage(stage_name)
        if stage is None or not stage.enabled:
            resolved.append(ResolvedStage(name=stage_name, enabled=False, capabilities=StageCapabilities()))
            continue
        capabilities = stage.capabilities if stage.capabilities is not None else defaults
        resolved.append(
            ResolvedStage(
                name=stage_name,
                enabled=True,
                capabilities=capabilities,
                source_egress_ports=stage.source_egress_ports,
                query_size=stage.query_size or profile.query_size,
            )
        )

    topology = DeploymentTopology(
        profile_name=profile.name,
        provider=profile.provider.type,
        region=profile.provider.region,
        preset=profile.preset,
        stages=tuple(resolved),
        access=profile.access,
        identity=profile.identity,
        project=profile.project,
        query_engine=profile.query_engine,
        compute_engine=profile.compute_engine,
        maintenance_engine=profile.maintenance_engine,
        query_size=max((stage.query_size for stage in resolved if stage.enabled), key=list(Size).index),
        storage_size=profile.storage_size,
        jobs_size=profile.jobs_size,
        observability=_resolve_observability(profile),
        cluster_context=profile.provider.cluster_context,
        account=profile.provider.account,
        resource_group=profile.provider.resource_group,
        create_resource_group=profile.provider.create_resource_group,
        tags=profile.provider.tags,
        storage_endpoint=profile.storage_endpoint,
        storage_region=profile.storage_region,
        storage_class=profile.storage_class,
        state_namespace=profile.state_namespace,
        state_store=profile.state_store,
        platform_version=profile.platform_version,
        kubernetes_version=profile.kubernetes_version,
        api_access_cidrs=profile.api_access_cidrs,
        nodes=profile.nodes,
    )
    if topology.maintenance_engine is MaintenanceEngine.TRINO and not topology.trino_required:
        raise DeploymentProfileError(
            "spec.maintenance.engine 'trino' reuses the stack's Trino, and this profile deploys none: use 'bergman', "
            "or set spec.query.engine or spec.compute.engine to 'trino'"
        )
    return topology


def resolve_project(profile: DeploymentProfile, environ: Mapping[str, str] | None = None) -> ResolvedProject:
    return resolve_declared_project(profile.project, profile.provider.type, environ)


def resolve_declared_project(
    project: ProjectSpec | None, provider: Provider, environ: Mapping[str, str] | None = None
) -> ResolvedProject:
    """Where the project-code image comes from, in precedence order: the profile's
    `spec.project.image`, then `PROJECT_CODE_IMAGE_REPOSITORY` (or its
    `<PROVIDER>_` alias), then the provider registry for a project declared
    without an image, and the public example only when nothing was declared. A
    declared project therefore never resolves to the example."""
    repository = project.repository if project else None
    if project and project.image:
        return ResolvedProject("profile", repository, project.image.repository, project.image.pull_secret_name)
    prefix = provider.value.upper()
    env = (environ or {}).get("PROJECT_CODE_IMAGE_REPOSITORY") or (environ or {}).get(
        f"{prefix}_PROJECT_CODE_IMAGE_REPOSITORY"
    )
    if env:
        return ResolvedProject("environment", repository, _image_repository(env, where="PROJECT_CODE_IMAGE_REPOSITORY"))
    if project:
        return ResolvedProject("provider-default", repository, None)
    return ResolvedProject("public-example", None, PUBLIC_EXAMPLE_IMAGE_REPOSITORY)


def legacy_single_stage_topology(
    *,
    provider: Provider,
    preset: Preset,
    cluster_context: str | None = None,
    region: str | None = None,
    account: str | None = None,
    resource_group: str | None = None,
    create_resource_group: bool = False,
) -> DeploymentTopology:
    """The v0.2 compatibility path: `olf infra deploy --provider <provider>
    --profile <preset>` resolves to one enabled DEV stage using the preset's
    capability defaults. `DeploymentContext` resolves every run through this
    model, so the deprecated shorthand is literally the single-DEV-stage case
    rather than a second code path."""
    profile = DeploymentProfile(
        name="legacy",
        provider=ProviderSpec(
            type=provider,
            cluster_context=cluster_context,
            region=region,
            account=account,
            resource_group=resource_group,
            create_resource_group=create_resource_group,
        ),
        preset=preset,
        stages=(StageSpec(name=StageName.DEV),),
        maintenance_engine=_maintenance_engine({}, provider, source="legacy"),
    )
    return resolve_topology(profile)
