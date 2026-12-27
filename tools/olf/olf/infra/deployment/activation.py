"""Stage activation of a verified ProjectRevision."""

from __future__ import annotations

import base64
import hashlib
import json
import shlex
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from openlakeforge_core import load_lakehouse_inventory
from openlakeforge_core.alert_policy import parse_alert_policy
from openlakeforge_core.descriptors import LakehouseDescriptorError
from openlakeforge_core.job_profiles import JOB_SIZES_ENV, job_parts, load_job_profiles
from openlakeforge_core.log_archive import V1_LOOKBACK_SECONDS
from openlakeforge_core.maintenance import MAINTENANCE_SETTINGS_ENV
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.dagster import DagsterClient

from olf.common import contract_state
from olf.common.deployment.charts import prepare_chart
from olf.common.deployment.errors import DeploymentPreconditionError, ToolingError
from olf.common.distribution import distribution_version_at
from olf.common.job_sizing import load_size_catalog
from olf.common.profile import ComputeEngine, DeploymentTopology, Provider, QueryEngine, StageName
from olf.common.provider_contracts import CodeLocation, ProviderContractError, StageContract, parse_provider_contracts
from olf.common.provider_contracts._validation import GENERIC_S3_STORAGE
from olf.common.runtime_contract import RUNTIME_ALIASES as _RUNTIME_ALIASES
from olf.common.runtime_contract import RUNTIME_ENV as _RUNTIME_ENV
from olf.common.runtime_contract import RuntimeContractError, runtime_contract_at
from olf.common.storage_sizes import quantity_bytes
from olf.common.tooling import docker as docker_tooling
from olf.common.tooling.helm import DEFAULT_ATOMIC_TIMEOUT
from olf.infra import k8s
from olf.infra.artifact_store import ArtifactStoreError, RevisionStore
from olf.infra.deployment import contract_env
from olf.infra.deployment.artifact_steps import deploy_optional_layer_artifacts, sync_catalog_namespaces
from olf.infra.deployment.engine import DeploymentProvider, is_cloud_provider, is_local_provider
from olf.infra.deployment.source_bindings import source_binding_status
from olf.infra.project_activation import ProjectActivation, ProjectActivationError, commit_active
from olf.infra.project_activation import active as active_activation
from olf.infra.project_activation import publish as publish_activation
from olf.infra.project_revision import ProjectRevisionError, is_local_image, materialize, revision_prefix, verify

_RELEASE = "openlakeforge-project"
# What `helm status` prints for a release that does not exist; any other failure is not an answer.
_RELEASE_NOT_FOUND = "release: not found"
_LOG_ARCHIVE = "openlakeforge-k8s-log-archive"
_PLATFORM_RELEASE = "dagster"
_ACTIVATION_LABEL = "openlakeforge.io/activation-revision"
# Everything `openlakeforge_runtime.k8s_log_archive` reads, directly or through
# `openlakeforge_runtime.s3_artifacts.s3_client`, and nothing else. Handing it the code server's
# environment would give a log-processing container the governance JWT and the
# catalog settings it has no use for.
_ARCHIVE_ENV = (
    "OPENLAKEFORGE_LOG_BASE_URI",
    "AWS_ENDPOINT_URL_S3",
    "AWS_ENDPOINT_URL",
    "AWS_S3_FORCE_PATH_STYLE",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "AWS_REQUEST_CHECKSUM_CALCULATION",
    "AWS_RESPONSE_CHECKSUM_VALIDATION",
)
_LOG_ARCHIVE_SCHEDULE = "*/15 * * * *"


def runs_node_collector(provider: DeploymentProvider) -> bool:
    """Whether the provider's platform root deploys the log collector DaemonSet (ADR 0022)."""
    return provider.context.provider in (Provider.LOCAL, Provider.ONPREM, Provider.SCALEWAY, Provider.OVHCLOUD)


# The gRPC port the platform's workspace entries expect on every code-location
# host (modules/orchestration/dagster/main.tf, local.workspace_servers).
_CODE_SERVER_PORT = 3030
# The code server's readiness probe asks its gRPC health service for `DagsterApi` with grpc alone. The chart's default
# runs `dagster api grpc-health-check`, which imports all of Dagster on every check and timed out at 10 s on busy
# shared-vCPU nodes, dropping the server from its Service. The chart renders only exec probes, not `grpc`.
CODE_SERVER_HEALTH_CHECK = (
    "import sys, grpc; from grpc_health.v1 import health_pb2 as h, health_pb2_grpc as g; "
    f"r = g.HealthStub(grpc.insecure_channel('localhost:{_CODE_SERVER_PORT}'))"
    ".Check(h.HealthCheckRequest(service='DagsterApi'), timeout=5); "
    "sys.exit(r.status != h.HealthCheckResponse.SERVING)"
)
# The UID/GID images/project-code/Dockerfile creates; runAsNonRoot needs a
# numeric user, since the kubelet cannot prove a named one is not root.
PROJECT_CODE_UID = 10001
# Pod level (user and group) and container level (privileges) are separate
# schemas in Kubernetes, and the Dagster chart takes each for the code server.
# Run pods get the pod level through includeConfigInLaunchedRuns but not the
# container level, which modules/orchestration/dagster/release.tf sets.
PROJECT_CODE_POD_SECURITY_CONTEXT: dict[str, Any] = {
    "runAsNonRoot": True,
    "runAsUser": PROJECT_CODE_UID,
    "runAsGroup": PROJECT_CODE_UID,
    "seccompProfile": {"type": "RuntimeDefault"},
}
PROJECT_CODE_CONTAINER_SECURITY_CONTEXT: dict[str, Any] = {
    "runAsNonRoot": True,
    "runAsUser": PROJECT_CODE_UID,
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
}
_PULL_SECRET_TYPE = "kubernetes.io/dockerconfigjson"
# The platform release's webserver Service (modules/orchestration/dagster has
# no `release_name` override; each stage's namespace tells them apart).
_WEBSERVER_SERVICE = f"{_PLATFORM_RELEASE}-dagster-webserver"
# Long enough for the webserver to reconnect to a code server that has only
# just passed readiness and load its definitions; short enough that a
# webserver stuck on another image fails the deploy rather than hanging it.
_LOCATION_RELOAD_TIMEOUT_SECONDS = 180.0
_LOCATION_RELOAD_DELAY_SECONDS = 5.0


class ActivationError(DeploymentPreconditionError):
    """A revision cannot be activated while preserving the current release."""


def _plain(value: Any) -> Any:
    """Convert a parsed contract into plain JSON types, by value.

    Parsed contracts freeze nested objects as `MappingProxyType`, which `json`
    does not recognise as a mapping. Serializing with `default=list` therefore
    reduced every nested binding to a list of its field *names*: renaming a
    bucket, moving an endpoint, or repointing a catalog left this digest
    byte-identical, so the no-op gate skipped a rollout the platform needed and
    code servers kept reading the previous storage binding.

    No `default` fallback: an unexpected type must fail loudly here rather than
    hash to something that silently does not distinguish two bindings.
    """
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(item) for item in value)
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _selected_stage(
    raw_contract: Mapping[str, Any], *, topology, stage: StageName, distribution_root: Path | None = None
) -> tuple[Mapping[str, Any], StageContract]:
    """The stage's parsed bindings, refusing a platform activation cannot serve."""
    parsed = parse_provider_contracts(raw_contract, topology, distribution_root=distribution_root)
    return parsed.deployment, parsed.for_stage(stage)


def _binding_digest(deployment: Mapping[str, Any], selected: StageContract, topology: DeploymentTopology) -> str:
    payload = {
        "deployment": dict(deployment),
        # Not contract bindings, but the pods read them: without them, changing only an engine would roll out nothing.
        "compute_engine": topology.compute_engine.value,
        "maintenance_engine": topology.maintenance_engine.value,
        **({"maintenance_settings": topology.maintenance_settings} if topology.maintenance_settings else {}),
        # The size a job of `jobs.yml` starts from (OPENLAKEFORGE_JOB_SIZES); the catalog changes only with the
        # distribution, which already rolls a stage out again.
        "jobs_size": topology.jobs_size.value,
        "shared": {
            "ops_storage": dict(selected.shared.values["ops_storage"]),
            "identity": dict(selected.shared.values["identity"]),
        },
        "stage": {
            "name": selected.name.value,
            "namespace": selected.namespace,
            "storage": dict(selected.storage),
            "catalog": dict(selected.catalog),
            "query": dict(selected.query),
            "orchestration": dict(selected.orchestration),
            "activation": dict(selected.activation),
            "endpoints": dict(selected.endpoints),
            "runtime_identity": dict(selected.runtime_identity),
            "reporting": None if selected.reporting is None else dict(selected.reporting),
            "governance": None if selected.governance is None else dict(selected.governance),
        },
    }
    rendered = json.dumps(_plain(payload), sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(rendered).hexdigest()


def stage_code_locations(
    raw_contract: Mapping[str, Any],
    *,
    topology,
    stage: StageName,
    distribution_root: Path | None = None,
) -> tuple[CodeLocation, ...]:
    """The stage's contracted code locations, for callers comparing a release
    against the set it is supposed to be running."""
    selected = _selected_stage(raw_contract, topology=topology, stage=stage, distribution_root=distribution_root)
    return tuple(selected[1].code_locations)


def provider_binding_digest(raw_contract: Mapping[str, Any], *, topology, stage: StageName) -> str:
    """Hash the selected non-secret provider contract binding deterministically."""
    selected = _selected_stage(raw_contract, topology=topology, stage=stage)
    return _binding_digest(*selected, topology)


def _pull_policy(image: str) -> str:
    # A local image exists only on the kind nodes, so any pull would fail.
    return "Never" if is_local_image(image) else "IfNotPresent"


def _image_parts(image: str) -> tuple[str, str]:
    repository, digest = image.split("@", 1)
    return repository, digest


def storage_credentials_mode(contract_environ: Mapping[str, str]) -> str:
    """`vended` where Polaris issues each table's storage credentials, `keyed` where its store has no STS and engines
    use the stage's key (ADR 0019 D4). The rule is Trino's: a Polaris catalog without `sts_endpoint`, which the
    contract allows only on the generic adapter. The in-pod engines' profiles read it to choose their output."""
    keyed = (
        contract_environ.get("OPENLAKEFORGE_CATALOG_TYPE", "rest") != "glue"
        and contract_environ.get("OPENLAKEFORGE_STORAGE_IMPLEMENTATION") == GENERIC_S3_STORAGE
        and not contract_environ.get("OPENLAKEFORGE_STORAGE_STS_ENDPOINT")
    )
    return "keyed" if keyed else "vended"


# The runtime contract whose project-code image first carries the keyed profiles of the in-pod Gold engines.
# An older image's profile asks Polaris to vend credentials, which a store without STS refuses: its Gold build would
# fail after the activation looked healthy.
_KEYED_PROFILE_CONTRACT = 2


def require_keyed_profile(
    runtime_contract_version: int | None,
    *,
    revision: str,
    compute_engine: ComputeEngine,
    contract_environ: Mapping[str, str],
) -> None:
    if (
        compute_engine is not ComputeEngine.TRINO
        and storage_credentials_mode(contract_environ) == "keyed"
        and (runtime_contract_version or 1) < _KEYED_PROFILE_CONTRACT
    ):
        raise ActivationError(
            f"revision {revision} was built for runtime contract {runtime_contract_version or 1}, whose image has no "
            f"{compute_engine.value} profile for a store without STS (contract {_KEYED_PROFILE_CONTRACT}). "
            "Rebuild the revision (olf infra project build) and promote it, or set spec.compute.engine to 'trino' "
            "for this stage."
        )


def require_vended_storage(query_engine: QueryEngine, *, stage: str, contract_environ: Mapping[str, str]) -> None:
    """DuckDB reads Iceberg with credentials Polaris vends; a stage whose store has no `sts_endpoint` cannot."""
    if query_engine is QueryEngine.DUCKDB and storage_credentials_mode(contract_environ) == "keyed":
        raise ActivationError(
            f"spec.query.engine 'duckdb' needs every enabled stage's storage to vend credentials (sts_endpoint), and "
            f"stage '{stage}' has none (#1630). Use an object store with STS, or set spec.query.engine to 'trino'."
        )


def require_vended_storage_in_profile(topology: DeploymentTopology) -> None:
    """`require_vended_storage` from the profile, before any provider step: a customer's own S3 store
    (`spec.storage.endpoint`) is deployed keyed, with no STS (ADR 0019 D4), and every other store the local roots
    deploy names one. Activation repeats the check against the applied contract."""
    contract_environ = {"OPENLAKEFORGE_STORAGE_IMPLEMENTATION": GENERIC_S3_STORAGE} if topology.storage_endpoint else {}
    for stage in topology.stages:
        if stage.enabled:
            require_vended_storage(topology.query_engine, stage=stage.name.value, contract_environ=contract_environ)


def _archive_env(contract_environ: Mapping[str, str], *, namespace: str) -> list[dict[str, str]]:
    env = [{"name": name, "value": contract_environ[name]} for name in _ARCHIVE_ENV if contract_environ.get(name)]
    env.append({"name": "OPENLAKEFORGE_KUBE_NAMESPACE", "value": namespace})
    env.append({"name": "OPENLAKEFORGE_LOG_ARCHIVE_SINCE_SECONDS", "value": str(V1_LOOKBACK_SECONDS)})
    return env


def _log_archive_manifest(
    activation: ProjectActivation,
    *,
    namespace: str,
    env: list[dict[str, str]],
    secrets: list[str],
    pull_secret: str | None = None,
) -> dict[str, object]:
    """The compute-log archiver, rendered into the activation release.

    It runs `openlakeforge_runtime.k8s_log_archive`, which only exists inside the project-code
    image, so ADR 0002 puts it here rather than in a platform apply. Riding the
    activation release also keeps it on the digest the stage actually runs
    instead of whatever tag a platform apply last captured.
    """
    labels = {
        "app.kubernetes.io/name": _LOG_ARCHIVE,
        "openlakeforge.io/component": "observability",
    }
    return {
        "apiVersion": "batch/v1",
        "kind": "CronJob",
        "metadata": {"name": _LOG_ARCHIVE, "namespace": namespace, "labels": labels},
        "spec": {
            "schedule": _LOG_ARCHIVE_SCHEDULE,
            "concurrencyPolicy": "Forbid",
            "successfulJobsHistoryLimit": 1,
            "failedJobsHistoryLimit": 3,
            "jobTemplate": {
                "metadata": {"labels": labels},
                "spec": {
                    "backoffLimit": 1,
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "serviceAccountName": "dagster",
                            "automountServiceAccountToken": True,
                            "restartPolicy": "Never",
                            "securityContext": dict(PROJECT_CODE_POD_SECURITY_CONTEXT),
                            **({"imagePullSecrets": [{"name": pull_secret}]} if pull_secret else {}),
                            "containers": [
                                {
                                    "name": "archive-k8s-logs",
                                    "image": activation.project_code_image,
                                    "imagePullPolicy": _pull_policy(activation.project_code_image),
                                    "command": ["python", "-m", "openlakeforge_runtime.k8s_log_archive"],
                                    "env": env,
                                    "envFrom": [{"secretRef": {"name": secret}} for secret in secrets],
                                    "securityContext": dict(PROJECT_CODE_CONTAINER_SECURITY_CONTEXT),
                                }
                            ],
                        },
                    },
                },
            },
        },
    }


def _maintenance_settings_json(topology: DeploymentTopology) -> str:
    settings = topology.maintenance_settings
    return json.dumps(settings, sort_keys=True) if settings else ""


def _user_values(
    activation: ProjectActivation,
    *,
    contract_environ: Mapping[str, str],
    namespace: str,
    platform_globals: Mapping[str, Any],
    code_locations: Sequence[CodeLocation],
    compute_engine: ComputeEngine = ComputeEngine.TRINO,
    maintenance_engine: str = "",
    maintenance_settings: str = "",
    job_sizes: str = "",
    image: str | None = None,
    pull_secret: str | None = None,
    node_collector: bool = False,
) -> dict[str, object]:
    # `node_collector` is true where the log collector DaemonSet runs (ADR 0022): it already archives every pod's
    # output, so the polling CronJob is not rendered. Without a collector it stays the only pod-log capture.
    # `image` overrides the activation's own only on the rollback path, where
    # the target is the release that was running rather than the one the
    # pointer names. Image and modules must come from the same place: a
    # digest that never shipped a module cannot load it.
    deployed_image = image or activation.project_code_image
    repository, digest = _image_parts(deployed_image)
    # Annotated rather than inferred: the initializer is all plain string
    # values, but the OPENLINEAGE_API_KEY entry below carries a nested
    # `valueFrom.secretKeyRef`, which a `dict[str, str]` inference rejects.
    env: list[dict[str, Any]] = [
        {"name": "OPENLAKEFORGE_PROJECT_REVISION", "value": activation.project_revision},
    ]
    # Each domain's Floe Job runs on this same image in this namespace
    # (openlakeforge_runtime/floe_profile.py); the contract's namespace default is a
    # single-stage leftover, so the activation's own stage wins. The stage
    # gates PROD-only schedules (openlakeforge_runtime/product_dagster.py), so it comes from
    # the activation record rather than whatever the operator's shell held.
    stage_env = {
        "OPENLAKEFORGE_KUBE_NAMESPACE": namespace,
        "OPENLAKEFORGE_PROJECT_CODE_IMAGE": f"{repository}@{digest}",
        "OPENLAKEFORGE_STAGE": activation.stage.value,
        "OPENLAKEFORGE_COMPUTE_ENGINE": compute_engine.value,
        **({"OPENLAKEFORGE_MAINTENANCE_ENGINE": maintenance_engine} if maintenance_engine else {}),
        **({MAINTENANCE_SETTINGS_ENV: maintenance_settings} if maintenance_settings else {}),
        # The sizes `jobs.yml` picks from: the image holds the project's jobs.yml but not the platform's catalog.
        **({JOB_SIZES_ENV: job_sizes} if job_sizes else {}),
        "OPENLAKEFORGE_STORAGE_CREDENTIALS_MODE": storage_credentials_mode(contract_environ),
    }
    env.extend({"name": name, "value": contract_environ[name]} for name in _RUNTIME_ENV if name in contract_environ)
    env.extend({"name": name, "value": value} for name, value in stage_env.items())
    for name in _RUNTIME_ALIASES:
        value = contract_environ.get(name)
        if value:
            env.append({"name": name, "value": value})
    # The chart puts a list-form `env` straight onto the container, so a
    # secretKeyRef survives; a map would be flattened into a ConfigMap. The
    # ingestion-bot Secret stores its JWT under its own key name, and mounting
    # the whole Secret would expose only that name -- OpenLineage reads
    # OPENLINEAGE_API_KEY, so Terraform mapped the two explicitly and so must
    # this, or authenticated lineage silently stops working.
    jwt_secret = contract_environ.get("OPENLAKEFORGE_GOVERNANCE_INGESTION_BOT_SECRET_NAME", "")
    jwt_key = contract_environ.get("OPENLAKEFORGE_GOVERNANCE_INGESTION_BOT_JWT_KEY", "")
    if activation.capabilities.get("governance") and jwt_secret and jwt_key:
        env.append({"name": "OPENLINEAGE_API_KEY", "valueFrom": {"secretKeyRef": {"name": jwt_secret, "key": jwt_key}}})
    storage_secret = contract_environ.get("OPENLAKEFORGE_STORAGE_CREDENTIALS_SECRET_NAME", "")
    secrets = sorted(
        {
            storage_secret,
            contract_environ.get("OPENLAKEFORGE_CATALOG_FLOE_CREDENTIALS_SECRET_NAME", ""),
            jwt_secret,
        }
        - {""}
    )
    return {
        "global": dict(platform_globals),
        "extraManifests": []
        if node_collector
        else [
            _log_archive_manifest(
                activation,
                namespace=namespace,
                env=_archive_env(contract_environ, namespace=namespace),
                # `openlakeforge_runtime.k8s_log_archive` reads the object store and nothing
                # else, and the Terraform CronJob it replaces mounted only
                # this Secret. Handing it catalog and governance credentials
                # would widen what a compromised log container reaches.
                secrets=[storage_secret] if storage_secret else [],
                pull_secret=pull_secret,
            )
        ],
        # The subchart puts this on every code server and, through the
        # container context of includeConfigInLaunchedRuns, on the run pods.
        **({"imagePullSecrets": [{"name": pull_secret}]} if pull_secret else {}),
        "serviceAccount": {"create": False, "name": "dagster"},
        # One deployment per contracted location, never a literal: the platform
        # renders the webserver's workspace from the same list, and
        # dagster-user-deployments names each Service after its deployment, so
        # a second copy of the set here would point the workspace at hosts
        # nothing creates. Every location runs the same revision on the same
        # port -- each is its own Service, so the shared port does not collide.
        "deployments": [
            {
                "name": location.name,
                "image": {"repository": repository, "digest": digest, "pullPolicy": _pull_policy(deployed_image)},
                "dagsterApiGrpcArgs": ["--module-name", location.definitions_module],
                "port": _CODE_SERVER_PORT,
                "includeConfigInLaunchedRuns": {"enabled": True},
                # The chart's own thresholds; only the command changes.
                "readinessProbe": {
                    "exec": {"command": ["python", "-c", CODE_SERVER_HEALTH_CHECK]},
                    "periodSeconds": 20,
                    "timeoutSeconds": 10,
                    "successThreshold": 1,
                    "failureThreshold": 15,
                },
                # Measured 410m on average and 830m at peak in a Scaleway full e2e; with no request the pod was
                # BestEffort and got only the CPU the node had left.
                "resources": {"requests": {"cpu": "500m", "memory": "384Mi"}},
                "podSecurityContext": dict(PROJECT_CODE_POD_SECURITY_CONTEXT),
                "securityContext": dict(PROJECT_CODE_CONTAINER_SECURITY_CONTEXT),
                "env": env,
                "envSecrets": [{"name": secret} for secret in secrets],
                "deploymentLabels": {
                    "openlakeforge.io/project-revision": activation.project_revision,
                    _ACTIVATION_LABEL: activation.activation_revision,
                },
            }
            for location in code_locations
        ],
    }


def _require_source_bindings(
    provider: DeploymentProvider, *, root: Path, namespace: str, env: Mapping[str, str]
) -> None:
    sources = load_lakehouse_inventory(root / "lakehouse_code").sources
    bound = [source for source in sources if source.runtime_config or source.runtime_secrets]
    if not bound:
        return
    statuses = source_binding_status(
        bound,
        kubectl=provider.tools.kubectl,
        namespace=namespace,
        context=_kube_context(provider),
        kubeconfig=provider.context.paths.kubeconfig_path,
        env=env,
    )
    problems = [status.problem for status in statuses if status.problem]
    if problems:
        commands = [
            f"olf infra source bind {source.name} --stage {provider.context.stage.value} -f <profile>"
            for source in bound
            if any(status.problem and status.source == source.name for status in statuses)
        ]
        raise ActivationError(
            "the revision's sources need stage bindings this stage does not have; "
            "bind them, then redeploy:\n  "
            + "\n  ".join(problems)
            + "\nRun these commands with --set KEY=VALUE and --secret-from-env KEY=VAR as declared by each source:\n  "
            + "\n  ".join(commands)
        )


_NODE_FIT_PROVIDERS = (Provider.SCALEWAY, Provider.OVHCLOUD)


def _require_job_sizes_fit_a_node(provider: DeploymentProvider, *, root: Path, env: Mapping[str, str]) -> None:
    """Refuse a job part whose request no node of the pool can hold: its pod would stay Pending with no error.

    Capacity is read from the live nodes (`status.allocatable`), so there is no table of node types to keep. The
    scheduler places by request, so the limit is not compared. A node is taken empty: a part that fits can still wait
    while other pods fill the nodes.
    """
    context = provider.context
    if context.provider not in _NODE_FIT_PROVIDERS:
        return
    stage = context.stage.value
    inventory = load_lakehouse_inventory(root / "lakehouse_code")
    catalog = load_size_catalog(context.paths.distribution_root, context.topology.jobs_size)
    try:
        profiles = load_job_profiles(root / "lakehouse_code", inventory)
    except LakehouseDescriptorError as exc:
        raise ActivationError(f"the revision's jobs.yml cannot be read, so its sizes cannot be checked: {exc}") from exc
    result = provider.tools.kubectl.get(
        "nodes",
        context=_kube_context(provider),
        kubeconfig=context.paths.kubeconfig_path,
        output="json",
        env=env,
        check=False,
    )
    try:
        if not result.ok:
            raise ValueError(result.stderr.strip() or "kubectl get nodes failed")
        nodes = [
            (_millicores(node["status"]["allocatable"]["cpu"]), quantity_bytes(node["status"]["allocatable"]["memory"]))
            for node in json.loads(result.stdout)["items"]
        ]
        if not nodes:
            raise ValueError("the cluster has no node")
    except (ValueError, KeyError, TypeError) as exc:
        raise ActivationError(f"the node capacity cannot be read, so the job sizes cannot be checked: {exc}") from exc
    biggest_cpu, biggest_memory = max(nodes, key=lambda node: (node[1], node[0]))
    problems = []
    for job, parts in job_parts(inventory).items():
        size = profiles.size(job, stage, catalog)
        entry_sets_it = size is not None
        size = size or catalog.sizes[catalog.default]
        for part in parts:
            if part == "dbt" and context.topology.compute_engine == ComputeEngine.TRINO:
                continue
            resources = getattr(size, part)
            cpu, memory = _millicores(resources.cpu), resources.memory_mb * 2**20
            if any(cpu <= node_cpu and memory <= node_memory for node_cpu, node_memory in nodes):
                continue
            fix = (
                f"pipelines.{job}.stages.{stage}.{part} in lakehouse_code/jobs.yml"
                if entry_sets_it
                else "spec.jobs.size in openlakeforge.yaml"
            )
            problems.append(
                f"{job} on {stage}, {part}: requests {resources.cpu} CPU and {resources.memory_mb} MiB; the largest "
                f"node allows {biggest_cpu / 1000:g} CPU and {biggest_memory // 2**20} MiB (lower {fix})"
            )
    if problems:
        raise ActivationError(
            "a job size does not fit on one node of the pool, so its pod would stay Pending:\n  "
            + "\n  ".join(problems)
            + "\nLower the size as shown, or use a larger node pool (it follows spec.query.size)."
        )


def _millicores(quantity: str) -> float:
    """A Kubernetes CPU quantity ("4", "3920m", "0.5") in millicores."""
    text = quantity.strip()
    return float(text[:-1]) if text.endswith("m") else float(text) * 1000


def _require_alert_receivers(provider: DeploymentProvider, *, store: RevisionStore, revision: str) -> None:
    """A route of the revision's `alerts.yml` names a receiver the profile declares (ADR 0023, decision 4).

    Skipped when the profile declares no receiver: no evaluator exists then, nothing reads the policy, and a
    project template that ships an `alerts.yml` must still activate. `olf check contracts` cannot make this check,
    it has no profile. It runs before the no-op fast path because the binding digest leaves the receivers out: a
    profile that drops a receiver changes nothing else, and the active revision would keep routing to it.
    """
    declared = {receiver.name for receiver in provider.context.topology.observability.alert_receivers}
    if not declared:
        return
    key = f"{revision_prefix(revision)}/descriptors/lakehouse_code/alerts.yml"
    try:
        content = store.read(key)
        if content is None:
            return
        document = yaml.safe_load(content.decode("utf-8"))
        if not isinstance(document, dict):
            raise LakehouseDescriptorError("alerts.yml must contain a YAML object")
        policy = parse_alert_policy(document)
    except (LakehouseDescriptorError, yaml.YAMLError, UnicodeDecodeError, ArtifactStoreError) as exc:
        raise ActivationError(
            f"the revision's alerts.yml cannot be read, so its routes cannot be checked: {exc}"
        ) from exc
    missing = sorted({receiver for receiver in policy.routes.values() if receiver not in declared})
    if missing:
        routes = ", ".join(
            f"{route} -> {receiver}" for route, receiver in sorted(policy.routes.items()) if receiver in missing
        )
        raise ActivationError(
            f"alerts.yml routes to receivers the profile does not declare ({routes}); declared receivers: "
            f"{', '.join(sorted(declared))}. Declare them under spec.observability.alerts.receivers in "
            "openlakeforge.yaml, or change the route in alerts.yml and rebuild the revision."
        )


_USER_SUBCHART = "charts/dagster-user-deployments/"


def _user_chart(chart: Path, work_root: Path) -> Path:
    """Extract the pinned user-deployments subchart from the cached Dagster chart.

    The subchart travels unpacked inside the parent archive -- `prepare_chart`
    repackages a `helm pull --untar` tree to strip values schemas, so there is
    no nested `dagster-user-deployments-<version>.tgz` to lift out. Helm
    installs a chart directory as readily as an archive, so rebuild the
    subtree rather than re-tarring it.
    """
    destination = work_root / "dagster-user-deployments"
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(chart) as parent:
        for member in parent.getmembers():
            head, separator, relative = member.name.partition(_USER_SUBCHART)
            if not separator or "/" in head.rstrip("/") or not relative:
                continue
            target = (destination / relative).resolve()
            if not target.is_relative_to(destination.resolve()):
                raise ActivationError(f"pinned Dagster chart {chart} contains an unsafe member {member.name!r}.")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            handle = parent.extractfile(member)
            if handle is None:
                raise ActivationError(f"could not read {member.name} from {chart}.")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(handle.read())
    if not (destination / "Chart.yaml").is_file():
        raise ActivationError(f"pinned Dagster chart {chart} does not contain dagster-user-deployments.")
    return destination


def _registry_host(repository: str) -> str:
    """The registry a repository reference points at, or "" for Docker Hub."""
    head = repository.split("/", 1)[0]
    return head if ("." in head or ":" in head or head == "localhost") else ""


def _ensure_image(provider: DeploymentProvider, image: str, *, env: Mapping[str, str]) -> None:
    if is_local_provider(provider) and not provider.context.has_foundation:
        # The cluster pulls from the registry itself; there is no kind to load into.
        if is_local_image(image):
            raise ActivationError(
                f"revision image {image} was built locally and exists only on a kind cluster. "
                "Set spec.project.image.repository to a registry the cluster can pull from and deploy again."
            )
        return
    if is_local_image(image) and is_local_provider(provider):
        # Built on this machine and never pushed: there is nothing to pull, only to put back on the nodes.
        from olf.infra.deployment.local.images import load_digest_image_into_kind

        load_digest_image_into_kind(image, provider.config, provider.tools, env=env)
        return
    platform = None
    # A revision can legitimately live outside the provider's registry -- GHCR
    # or Docker Hub, which is what the local workflow documents, or another
    # provider's registry after a move. Only the provider's own registry can be
    # authenticated here; for anything else the scoped Docker config holds no
    # credentials at all, so the pull has to use the caller's own.
    pull_env = docker_tooling.ambient_registry_env(env)
    if is_cloud_provider(provider):
        facts = provider.foundation_facts
        repository = _image_parts(image)[0]
        if _registry_host(repository) == _registry_host(facts.project_code_repository):
            # Cloud command environments deliberately use a scoped Docker
            # config, so authenticate it rather than relying on ambient
            # credentials. Logging into a foreign host with an ECR password,
            # or as if it were an ACR, fails before the pull.
            provider.backend.registry_login(provider.tools, facts, repository=repository, env=env)
            pull_env = dict(env)
        platform = provider.config.images.image_platform
    provider.tools.docker.pull(image, platform=platform, env=pull_env)
    if is_local_provider(provider):
        from olf.infra.deployment.local.images import load_digest_image_into_kind

        load_digest_image_into_kind(image, provider.config, provider.tools, env=env)


def _require_pull_secret(
    provider: DeploymentProvider, name: str, *, image: str, namespace: str, env: Mapping[str, str]
) -> None:
    """Refuse an activation whose image pull Secret kubelet could not use.

    Checked before anything is published or rolled out, so a missing Secret
    leaves the live release and `ACTIVE.json` untouched. The Secret's value is
    parsed in memory for its registry hosts only; nothing from it is printed.
    A credential that has expired or been revoked still passes: the registry
    is not contacted, so that failure surfaces as `ImagePullBackOff`.
    """
    fix = (
        f"create it in {namespace} with: kubectl create secret docker-registry {name} -n {namespace} "
        "--docker-server=<registry> --docker-username=<user> --docker-password=<read-only token>"
    )
    result = provider.tools.kubectl.get(
        "secret",
        name=name,
        namespace=namespace,
        context=_kube_context(provider),
        kubeconfig=provider.context.paths.kubeconfig_path,
        output="json",
        env=env,
        check=False,
    )
    if not result.ok:
        raise ActivationError(f"image pull Secret {name!r} is missing or unreadable in {namespace}; {fix}")
    secret = json.loads(result.stdout)
    if secret.get("type") != _PULL_SECRET_TYPE:
        raise ActivationError(f"Secret {name!r} in {namespace} must have type {_PULL_SECRET_TYPE}; {fix}")
    try:
        auths = json.loads(base64.b64decode(secret["data"][".dockerconfigjson"]))["auths"]
        if not isinstance(auths, dict):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ActivationError(f"Secret {name!r} in {namespace} has no readable .dockerconfigjson; {fix}") from None
    host = _registry_host(_image_parts(image)[0])
    # Docker Hub's pull secret is keyed https://index.docker.io/v1/, while an image says docker.io.
    hosts = {
        key.removeprefix("https://").removeprefix("http://").split("/")[0].replace("index.docker.io", "docker.io")
        for key in auths
    }
    if host and host not in hosts:
        raise ActivationError(f"Secret {name!r} in {namespace} has no credentials for {host}; {fix}")


def _link_pull_secret(provider: DeploymentProvider, name: str, *, namespace: str, env: Mapping[str, str]) -> None:
    """Add the Secret to the `dagster` ServiceAccount, keeping what it already lists.

    Floe Jobs are created by dagster-floe, which has no pull-secret option, and
    run as this account (openlakeforge_runtime/floe_profile.py), so the account is the only place
    they can inherit it from. Every other project-code pod names the Secret
    itself; this also covers them after a Helm release is reinstalled.
    """
    kubectl = provider.tools.kubectl
    context, kubeconfig = _kube_context(provider), provider.context.paths.kubeconfig_path
    listed = kubectl.get(
        "serviceaccount",
        name="dagster",
        namespace=namespace,
        context=context,
        kubeconfig=kubeconfig,
        output="jsonpath={.imagePullSecrets[*].name}",
        env=env,
    ).stdout.split()
    if name not in listed:
        patch = json.dumps({"imagePullSecrets": [{"name": item} for item in (*listed, name)]})
        kubectl.patch(
            "serviceaccount", "dagster", patch, namespace=namespace, context=context, kubeconfig=kubeconfig, env=env
        )


def read_platform_globals(
    provider: DeploymentProvider, *, kube_context: str, env: Mapping[str, str]
) -> dict[str, Any] | None:
    """The `global` values the platform's Dagster release runs with, or None if absent.

    The activation release installs the user-deployments subchart standalone,
    so it inherits none of the parent's globals and falls back to the
    subchart's own defaults -- notably `postgresqlSecretName:
    dagster-postgresql-secret`, which is not what any stage's Terraform names
    its credentials. Reading the parent release keeps the two in agreement by
    construction instead of by a second copy of the naming rule.
    """
    result = provider.tools.helm.get_values(
        _PLATFORM_RELEASE, namespace=provider.context.namespace, kube_context=kube_context, env=env
    )
    if not result.ok:
        return None
    try:
        values = json.loads(result.stdout or "{}") or {}
    except json.JSONDecodeError:
        return None
    return dict(values.get("global") or {})


def _platform_globals(provider: DeploymentProvider, *, kube_context: str, env: Mapping[str, str]) -> dict[str, Any]:
    values = read_platform_globals(provider, kube_context=kube_context, env=env)
    if values is None:
        raise ActivationError(
            f"the {_PLATFORM_RELEASE!r} release is not installed in {provider.context.namespace}; "
            "run olf infra platform apply before activating a revision."
        )
    return values


def _kube_context(provider: DeploymentProvider) -> str:
    """The provider's resolved kube context.

    A cloud `DeploymentContext` carries an empty `kube_context` until the
    foundation outputs are read, and only the provider's command environment
    holds the resolved value. Reading the context directly leaves every
    kubectl-backed step of an activation without a cluster to talk to.
    """
    env = provider.env
    return env.get("KUBE_CONTEXT") or provider.context.kube_context


def await_locations_serving(
    client: DagsterClient,
    code_locations: Sequence[CodeLocation],
    image: str,
    *,
    timeout_seconds: float = _LOCATION_RELOAD_TIMEOUT_SECONDS,
    delay_seconds: float = _LOCATION_RELOAD_DELAY_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Reload every contracted location in the webserver until each reports `image`'s digest.

    The webserver caches each location's snapshot, and a run launched from it
    takes its image and container context from that snapshot. Without a reload,
    a webserver that loaded the location before the rollout keeps launching the
    previous revision. The daemon refreshes its own workspace on a timer
    (dagster/_daemon/controller.py, RELOAD_WORKSPACE_INTERVAL), so only the
    webserver has to be told.
    """
    digest = "@" + _image_parts(image)[1]
    pending = {location.name for location in code_locations}
    observed: dict[str, str] = {}
    deadline = clock() + timeout_seconds
    while True:
        for name in sorted(pending):
            try:
                served = client.reload_location_image(name)
            except ServiceClientError as exc:
                observed[name] = str(exc)
                continue
            if served is not None and served.endswith(digest):
                pending.discard(name)
            else:
                observed[name] = f"serves image {served or '<none reported>'}"
        if not pending:
            return
        if clock() >= deadline:
            break
        sleep(delay_seconds)
    detail = "; ".join(f"{name}: {observed[name]}" for name in sorted(pending))
    raise ActivationError(
        f"the Dagster webserver did not serve {image} within {timeout_seconds:.0f}s after the rollout "
        f"({detail}). Runs launched now would use another revision's image; the activation was not made active. "
        "Inspect the webserver and code-server logs, then rerun the deploy."
    )


def _verify_webserver(
    *,
    namespace: str,
    code_locations: Sequence[CodeLocation],
    image: str,
    kube_context: str,
    log_prefix: str,
    environ: Mapping[str, str],
) -> None:
    try:
        with _stage_webserver(namespace, kube_context=kube_context, log_prefix=log_prefix, environ=environ) as client:
            await_locations_serving(
                client,
                code_locations,
                image,
                timeout_seconds=_LOCATION_RELOAD_TIMEOUT_SECONDS,
                delay_seconds=_LOCATION_RELOAD_DELAY_SECONDS,
            )
    except k8s.KubectlError as exc:
        raise ActivationError(
            f"could not reach the Dagster webserver in {namespace} to reload its code locations: {exc}"
        ) from exc


@contextmanager
def _stage_webserver(
    namespace: str, *, kube_context: str, log_prefix: str, environ: Mapping[str, str]
) -> Iterator[DagsterClient]:
    with k8s.port_forward(
        _WEBSERVER_SERVICE,
        80,
        namespace,
        log_path=f"{log_prefix}-activation-dagster.log",
        kube_context=kube_context,
        environ=environ,
    ) as port:
        yield DagsterClient(f"http://127.0.0.1:{port}/graphql")


class _RollbackUncapturable(ActivationError):
    """The live release's rollback target could not be read before an upgrade."""


@dataclass(frozen=True)
class _RollbackTarget:
    """One coherent executable state: an image and the modules it shipped."""

    image: str
    locations: tuple[CodeLocation, ...]
    # Helm revision to restore when there is no `ACTIVE.json` to re-render from. Helm keeps that revision's chart
    # as well as its values, so the restore cannot pair old values with the chart this activation pins.
    revision: int
    pull_secret: str | None = None
    # The engine the image ran with: it may not install the newly requested one's adapter.
    compute_engine: ComputeEngine = ComputeEngine.TRINO
    # Empty for a release from before the maintenance engine was configurable.
    maintenance_engine: str = ""
    # Empty when its profile set none.
    maintenance_settings: str = ""
    # The size catalog it ran with: a jobs.yml entry without a size starts from that release's spec.jobs.size.
    job_sizes: str = ""


def _rollback_target(provider: DeploymentProvider, *, namespace: str, env: Mapping[str, str]) -> _RollbackTarget | None:
    """What the live release is running, or None when there is no release.

    A rollback may only redeploy a state that existed. Taking the modules from
    the live release but the image from `ACTIVE.json` -- or the modules from
    the current contract -- can name a module that digest never shipped, and
    the rollback then fails readiness. Helm restores the uncommitted new
    release when it does, leaving the pointer naming an activation the cluster
    is not running: the silent split brain this path exists to prevent. So
    both halves come from the same observation.

    None means Helm reports the release not found, so there is nothing to
    restore and a failed activation is undone by removing what was just
    installed. That is the honest answer even when `ACTIVE.json` still names
    an activation -- a pointer is not a running deployment. The reverse holds
    too: a release with no pointer is still running, and is read the same way.

    Raises when the release's status or values cannot be read: an unreachable
    cluster is not an absent release, and reading it as one would uninstall
    whatever is serving. This runs before the upgrade, so refusing costs
    nothing.

    The cost of restoring exactly what ran is that Terraform has already
    rendered the webserver's workspace from the current contract, so after a
    rollback that dropped or renamed a location the workspace names a Service
    that is not there. That is the lesser failure and it heals: the pods run,
    the release agrees with the pointer, and the next successful deploy
    re-renders the workspace.
    """
    helm = provider.tools.helm
    kube_context = _kube_context(provider)
    status = helm.status(_RELEASE, namespace=namespace, kube_context=kube_context, env=env, json_output=True)
    if not status.ok:
        if _RELEASE_NOT_FOUND in status.stderr:
            return None
        raise _RollbackUncapturable(
            f"cannot read the status of the {_RELEASE!r} release in {namespace} ({status.stderr.strip()}), so a "
            "failed activation could not be rolled back onto what it is running. Refusing to upgrade."
        )
    try:
        revision = int(json.loads(status.stdout)["version"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise _RollbackUncapturable(
            f"the current {_RELEASE!r} release in {namespace} reported no readable revision, so a failed "
            "activation could not be rolled back onto what it is running. Refusing to upgrade."
        ) from exc
    result = helm.get_values(_RELEASE, namespace=namespace, kube_context=kube_context, env=env)
    if not result.ok:
        raise _RollbackUncapturable(
            f"cannot read the current {_RELEASE!r} release's values in {namespace}, so a failed activation "
            "could not be rolled back onto what it is running. Refusing to upgrade."
        )
    try:
        values = json.loads(result.stdout or "null")
    except json.JSONDecodeError as exc:
        raise _RollbackUncapturable(
            f"the current {_RELEASE!r} release in {namespace} reported unreadable values, so a failed "
            "activation could not be rolled back onto what it is running. Refusing to upgrade."
        ) from exc
    locations: list[CodeLocation] = []
    images: set[str] = set()
    for deployment in (values or {}).get("deployments") or []:
        args = list(deployment.get("dagsterApiGrpcArgs") or [])
        image = deployment.get("image") or {}
        repository, digest = image.get("repository"), image.get("digest")
        if "--module-name" not in args or args.index("--module-name") + 1 >= len(args):
            continue
        if not repository or not digest:
            continue
        locations.append(
            CodeLocation(
                name=str(deployment.get("name")),
                definitions_module=args[args.index("--module-name") + 1],
            )
        )
        images.add(f"{repository}@{digest}")
    if not locations or len(images) != 1:
        # One release runs one project image across however many locations it
        # has. No location, or more than one image, is not a state this can
        # put back coherently.
        raise _RollbackUncapturable(
            f"the current {_RELEASE!r} release in {namespace} does not declare one image and a readable module "
            "per code location, so a failed activation could not be rolled back onto it. Refusing to upgrade."
        )
    # The Secret the live release pulls with, not the profile's current one:
    # a rollback restores what ran, and that Secret may since have been dropped.
    pull_secrets = [item.get("name") for item in (values or {}).get("imagePullSecrets") or []]

    def pod_env(name: str) -> set[str]:
        return {
            str(entry.get("value") or "")
            for deployment in (values or {}).get("deployments") or []
            for entry in deployment.get("env") or []
            if entry.get("name") == name
        }

    # A release from before the engine was configurable ran Trino.
    engines = pod_env("OPENLAKEFORGE_COMPUTE_ENGINE") or {ComputeEngine.TRINO.value}
    try:
        (engine,) = (ComputeEngine(value) for value in engines)
    except ValueError as exc:
        raise _RollbackUncapturable(
            f"the current {_RELEASE!r} release in {namespace} does not name one known compute engine "
            f"({sorted(map(str, engines))}), so a failed activation could not be rolled back onto it. "
            "Refusing to upgrade."
        ) from exc
    # A release from before jobs.yml sized jobs got no catalog and ran every job at the platform's size.
    catalogs = pod_env(JOB_SIZES_ENV) or {""}
    maintenance = pod_env("OPENLAKEFORGE_MAINTENANCE_ENGINE") or {""}
    maintenance_settings = pod_env(MAINTENANCE_SETTINGS_ENV) or {""}
    if len(catalogs) != 1 or len(maintenance) != 1 or len(maintenance_settings) != 1:
        raise _RollbackUncapturable(
            f"the current {_RELEASE!r} release in {namespace} gives its code locations different job sizes, "
            "maintenance engines or maintenance settings, so a failed activation could not be rolled back onto it. "
            "Refusing to upgrade."
        )
    return _RollbackTarget(
        image=images.pop(),
        locations=tuple(locations),
        revision=revision,
        pull_secret=(pull_secrets or [None])[0],
        compute_engine=engine,
        maintenance_engine=maintenance.pop(),
        maintenance_settings=maintenance_settings.pop(),
        job_sizes=catalogs.pop(),
    )


def _pointer_after_failure(store: RevisionStore, failed: ProjectActivation) -> str:
    """What ACTIVE.json names now, read again: a store can commit the pointer write and lose the response."""
    try:
        current = active_activation(store, stage=failed.stage)
    except ProjectActivationError as exc:
        return f"Whether ACTIVE.json names an activation for this stage is unknown ({exc}); check it before rerunning."
    if current is None:
        return "No ACTIVE.json names an activation for this stage."
    if current.activation_revision == failed.activation_revision:
        return (
            f"ACTIVE.json for this stage names {current.activation_revision}, the activation that failed: its write "
            "landed despite the error, so reconcile it with the release before rerunning."
        )
    return f"ACTIVE.json for this stage names {current.activation_revision}."


def release_runs_activation(
    provider: DeploymentProvider,
    activation_revision: str,
    *,
    code_locations: Sequence[CodeLocation],
    platform_globals: Mapping[str, Any] | None = None,
    pull_secret: str | None = None,
    env: Mapping[str, str],
) -> bool:
    """Whether the installed release is healthy *and* actually runs this activation.

    `helm status` alone reports a release that was manually rolled back, or
    restored from stale state, as perfectly healthy. Gating the idempotent
    skip on that would let reapplying the recorded revision decline to repair
    the very drift it should fix. The release renders the activation revision
    onto its deployments, so ask the release what it is running.
    """
    namespace = provider.context.namespace
    kube_context = _kube_context(provider)
    helm = provider.tools.helm
    status = helm.status(_RELEASE, namespace=namespace, kube_context=kube_context, env=env, json_output=True)
    if not status.ok:
        return False
    result = helm.get_values(_RELEASE, namespace=namespace, kube_context=kube_context, env=env)
    if not result.ok:
        return False
    try:
        # Helm answers for a failed or pending release too.
        if json.loads(status.stdout)["info"]["status"] != "deployed":
            return False
        values = json.loads(result.stdout or "{}") or {}
    except (json.JSONDecodeError, KeyError, TypeError):
        return False
    # Every contracted location, not merely one of them: the contract can name
    # several, and Terraform renders the webserver's workspace from the same
    # set. A release carrying one correctly labelled deployment while another
    # is missing or stale would otherwise be accepted, and the redeploy that
    # would have repaired it skipped -- leaving the workspace pointing at a
    # Service that does not exist.
    deployed = {
        deployment.get("name"): (deployment.get("deploymentLabels") or {}).get(_ACTIVATION_LABEL)
        for deployment in values.get("deployments") or []
    }
    if set(deployed) != {location.name for location in code_locations}:
        return False
    if any(revision != activation_revision for revision in deployed.values()):
        return False
    # Adding, changing or dropping `pull_secret_ref` moves no activation input
    # either, but it does change what the pods can pull.
    if [item.get("name") for item in values.get("imagePullSecrets") or []] != ([pull_secret] if pull_secret else []):
        return False
    # A platform apply can re-bind something the activation renders -- renaming
    # the Dagster credentials Secret, say -- without moving any input the
    # activation digest covers. Skipping on the label alone would leave the
    # deployment pointing at a Secret that no longer exists.
    return platform_globals is None or dict(values.get("global") or {}) == dict(platform_globals)


def _render_rollout(
    provider: DeploymentProvider,
    activation: ProjectActivation,
    *,
    work_dir: Path,
    contract_environ: Mapping[str, str],
    platform_globals: Mapping[str, Any],
    code_locations: Sequence[CodeLocation],
    pull_secret: str | None,
    job_sizes: str,
    env: Mapping[str, str],
) -> tuple[Path, Path]:
    """The chart and values file the project release is upgraded with."""
    context = provider.context
    config = provider.config
    prepare_chart(
        config.charts["dagster"],
        helm=provider.tools.helm,
        paths=config.paths,
        env=env,
        retry_policy=config.terraform.apply_retry,
    )
    chart = _user_chart(config.charts["dagster"].package_path, work_dir)
    values = work_dir / "values.yaml"
    values.write_text(
        yaml.safe_dump(
            _user_values(
                activation,
                contract_environ=contract_environ,
                namespace=context.namespace,
                platform_globals=platform_globals,
                code_locations=code_locations,
                pull_secret=pull_secret,
                compute_engine=context.topology.compute_engine,
                maintenance_engine=context.topology.maintenance_engine.value,
                maintenance_settings=_maintenance_settings_json(context.topology),
                job_sizes=job_sizes,
                node_collector=runs_node_collector(provider),
            ),
            sort_keys=False,
        )
    )
    return chart, values


def _operator_command(*args: str, kube_context: str, env: Mapping[str, str]) -> str:
    """A Helm command to print, aimed at the cluster olf reached: the operator's shell defaults may not be."""
    kubeconfig = env.get("KUBECONFIG")
    target = [
        *(["--kube-context", kube_context] if kube_context else []),
        *(["--kubeconfig", kubeconfig] if kubeconfig else []),
    ]
    return shlex.join(["helm", *args, *target])


def _roll_back_activation(
    provider: DeploymentProvider,
    error: Exception,
    *,
    store: RevisionStore,
    activation: ProjectActivation,
    previous: ProjectActivation | None,
    rollback: _RollbackTarget | None,
    chart: Path,
    work_dir: Path,
    contract_environ: Mapping[str, str],
    platform_globals: Mapping[str, Any],
    kube_context: str,
    env: Mapping[str, str],
) -> None:
    """Put the release back after an activation that rolled out but could not be committed."""
    context = provider.context
    if previous is not None and previous.floe_manifest_revision:
        # A schema-1 activation ran Floe 0.6 from published
        # manifests, and the platform no longer grants or exports
        # what that image needs, so restoring it would leave a
        # code location that cannot load. The upgrade to Floe 0.8
        # is one-way: keep the release that just rolled out
        # healthy, and let a retried deploy commit its pointer.
        raise ProjectActivationError(
            f"could not commit {activation.activation_revision} as {context.stage.value}'s active "
            f"activation ({error}); the previous activation predates Floe 0.8 and cannot be restored, "
            "so the new release stays installed. Rerun the deploy to commit it."
        ) from None
    if rollback is None:
        # Nothing was installed: undoing this activation means
        # removing what it just installed, not restoring a state
        # that never ran.
        try:
            provider.tools.helm.uninstall(_RELEASE, namespace=context.namespace, kube_context=kube_context, env=env)
        except ToolingError as uninstall_exc:
            uninstall = _operator_command(
                "uninstall", _RELEASE, "-n", context.namespace, kube_context=kube_context, env=env
            )
            # A rerun alone is not enough: Helm refuses to upgrade a first install left `uninstalling`.
            raise ActivationError(
                f"could not activate {activation.activation_revision} in {context.stage.value} ({error}), "
                f"and removing the {_RELEASE!r} release in {context.namespace} also failed ({uninstall_exc}). "
                f"{_pointer_after_failure(store, activation)} "
                f"Once the cause is fixed, run `{uninstall}` (`release: not found` means it is already gone), "
                "then rerun the deploy."
            ) from uninstall_exc
    elif previous is None:
        # A release was serving but no pointer names its
        # activation, so it cannot be re-rendered: have Helm put back
        # the revision it ran, chart included.
        try:
            provider.tools.helm.rollback(
                _RELEASE,
                rollback.revision,
                namespace=context.namespace,
                kube_context=kube_context,
                env=env,
            )
        except ToolingError as rollback_exc:
            # Unlike `upgrade --atomic`, a failed rollback is not
            # undone: Helm keeps it as a `failed` revision with
            # its manifests partly applied, or as `pending-rollback`
            # when a rollback hook fails. Reapplying the new
            # release would serve an activation no pointer names,
            # so the release stays as Helm left it, for a rerun.
            # The printed rollback waits as the automated one did.
            history = _operator_command(
                "history", _RELEASE, "-n", context.namespace, kube_context=kube_context, env=env
            )
            restore = _operator_command(
                *["rollback", _RELEASE, str(rollback.revision), "-n", context.namespace],
                *["--wait", "--timeout", DEFAULT_ATOMIC_TIMEOUT],
                kube_context=kube_context,
                env=env,
            )
            raise ActivationError(
                f"could not activate {activation.activation_revision} in {context.stage.value} ({error}), "
                f"and rolling the {_RELEASE!r} release in {context.namespace} back to revision "
                f"{rollback.revision} also failed ({rollback_exc}). "
                f"{_pointer_after_failure(store, activation)} "
                f"`{history}` shows the state the "
                "release was left in. Once the cause is fixed, rerun the deploy: its upgrade replaces "
                "a `failed` revision. If the newest revision is `pending-rollback` instead, Helm refuses "
                "that upgrade until the rollback is run again, so first run "
                f"`{restore}`."
            ) from rollback_exc
    else:
        rollback_values = work_dir / "rollback-values.yaml"
        rollback_values.write_text(
            yaml.safe_dump(
                _user_values(
                    previous,
                    contract_environ=contract_environ,
                    namespace=context.namespace,
                    platform_globals=platform_globals,
                    code_locations=rollback.locations,
                    image=rollback.image,
                    pull_secret=rollback.pull_secret,
                    compute_engine=rollback.compute_engine,
                    maintenance_engine=rollback.maintenance_engine,
                    maintenance_settings=rollback.maintenance_settings,
                    job_sizes=rollback.job_sizes,
                    node_collector=runs_node_collector(provider),
                ),
                sort_keys=False,
            )
        )
        try:
            provider.tools.helm.upgrade_install(
                _RELEASE,
                chart,
                namespace=context.namespace,
                values=rollback_values,
                kube_context=kube_context,
                env=env,
            )
        except ToolingError as restore_exc:
            history = _operator_command(
                "history", _RELEASE, "-n", context.namespace, kube_context=kube_context, env=env
            )
            restore = _operator_command(
                *["rollback", _RELEASE, str(rollback.revision), "-n", context.namespace],
                *["--wait", "--timeout", DEFAULT_ATOMIC_TIMEOUT],
                kube_context=kube_context,
                env=env,
            )
            # Helm rollback first, not only a rerun: a `pending-*` revision refuses an upgrade.
            raise ActivationError(
                f"could not activate {activation.activation_revision} in {context.stage.value} ({error}), "
                f"and restoring the {_RELEASE!r} release in {context.namespace} also failed ({restore_exc}). "
                f"{_pointer_after_failure(store, activation)} "
                f"`{history}` shows the state the release was left in. Once the cause is fixed, run `{restore}` "
                "if the newest revision is not `deployed`, then rerun the deploy."
            ) from restore_exc


def deploy_revision(
    provider: DeploymentProvider,
    *,
    revision: str,
    store: RevisionStore,
    profile_name: str,
    pull_secret: str | None = None,
) -> ProjectActivation:
    """Verify, render, roll out, then atomically make a revision active."""
    context = provider.context
    env = provider.env
    contract_dir = contract_state.contract_terraform_dir(env, context.paths.platform_terraform_dir)
    kube_context = _kube_context(provider)
    platform_globals = _platform_globals(provider, kube_context=kube_context, env=env)
    raw_contract = contract_state.load_provider_contracts(str(contract_dir), environ=env)
    if raw_contract is None:
        raise ActivationError(
            f"provider contracts are unavailable from {contract_dir}; run olf infra platform apply first."
        )
    try:
        deployment, selected = _selected_stage(
            raw_contract,
            topology=context.topology,
            stage=context.stage,
            distribution_root=context.paths.distribution_root,
        )
        binding = _binding_digest(deployment, selected, context.topology)
        job_sizes = load_size_catalog(context.paths.distribution_root, context.topology.jobs_size).to_json()
        code_locations = selected.code_locations
        running_version = distribution_version_at(context.paths.distribution_root)
        manifest = verify(
            store,
            revision,
            running_distribution_version=running_version,
            running_contract=runtime_contract_at(context.paths.distribution_root),
        )
    except (ProjectRevisionError, ProviderContractError, RuntimeContractError) as exc:
        raise ActivationError(str(exc)) from exc

    local_image = is_local_image(manifest.project_code_image)
    if local_image and not is_local_provider(provider):
        raise ActivationError(
            f"revision {revision} runs {manifest.project_code_image}, an image that was built locally and never "
            f"pushed; a {context.provider.value} stage cannot pull it. Rebuild it with a pushed image."
        )
    if pull_secret and not local_image:
        _require_pull_secret(
            provider, pull_secret, image=manifest.project_code_image, namespace=context.namespace, env=env
        )
        _link_pull_secret(provider, pull_secret, namespace=context.namespace, env=env)

    capabilities = {
        "analytics": context.features.analytics_enabled,
        "governance": context.features.governance_enabled,
    }
    # The running distribution, not the one that built the revision: a revision accepted by contract version runs
    # on a newer distribution whose Dagster subchart and rendered values differ, so re-activating it there must
    # not match the earlier activation and skip the rollout.
    activation_distribution_version = running_version or manifest.distribution_version
    _require_alert_receivers(provider, store=store, revision=manifest.revision)
    previous = active_activation(store, stage=context.stage)
    candidate = ProjectActivation(
        deployment_profile=profile_name,
        provider=context.provider.value,
        stage=context.stage,
        project_name=manifest.project_name,
        project_revision=manifest.revision,
        distribution_version=activation_distribution_version,
        project_code_image=manifest.project_code_image,
        provider_binding_digest=binding,
        capabilities=capabilities,
    )
    if (
        previous is not None
        and previous.matches_inputs(candidate)
        and release_runs_activation(
            provider,
            previous.activation_revision,
            code_locations=code_locations,
            platform_globals=platform_globals,
            pull_secret=pull_secret,
            env=env,
        )
    ):
        # Reapplying the active revision must not touch the cluster or the ops
        # bucket at all.
        return previous
    # Only once a rollout is actually required: pulling here, and on local
    # reloading into kind, is exactly the cluster mutation the no-op path
    # promises not to perform, and it would make an idempotent redeploy fail
    # on a transient registry outage.
    _ensure_image(provider, manifest.project_code_image, env=env)
    with tempfile.TemporaryDirectory(prefix="project-activation.", dir=context.paths.work_root) as temporary:
        root = materialize(store, manifest, Path(temporary) / "project")
        with contract_env.applied_contract_environment(
            contract_terraform_dir=contract_dir,
            repo_root=root,
            namespace=context.namespace,
            kube_context=kube_context,
            kubeconfig_path=context.paths.kubeconfig_path,
            port_forward_log_prefix=context.paths.port_forward_log_prefix,
            environ=env,
            topology=context.topology,
            stage=context.stage,
            require_applied=True,
        ) as contract_environ:
            require_keyed_profile(
                manifest.runtime_contract_version,
                revision=manifest.revision,
                compute_engine=context.topology.compute_engine,
                contract_environ=contract_environ,
            )
            require_vended_storage(
                context.topology.query_engine, stage=context.stage, contract_environ=contract_environ
            )
            sync_catalog_namespaces(contract_environ)
            activation = candidate.resolved()
            if previous == activation and release_runs_activation(
                provider,
                activation.activation_revision,
                code_locations=code_locations,
                platform_globals=platform_globals,
                pull_secret=pull_secret,
                env=env,
            ):
                return activation
            # Before anything is published or rolled out: a source the revision
            # binds per stage but this stage has not bound would only fail
            # later, as a run pod that cannot start.
            _require_source_bindings(provider, root=root, namespace=context.namespace, env=env)
            _require_job_sizes_fit_a_node(provider, root=root, env=env)
            # Report import must run inside this stage-scoped contract
            # environment: it is what makes `deploy_optional_layer_artifacts`
            # below read the revision `materialize()`d above, under `root`,
            # rather than the operator's checkout -- move this call outside
            # the `with` block and it silently imports the checkout again.
            if activation.capabilities["analytics"] or activation.capabilities["governance"]:
                # A first activation runs before any pipeline has run, so a
                # Gold schema with no registered table is reported, not
                # fatal, as in the platform's own artifact deploy
                # (local/artifacts.py).
                # An operator's own setting still wins: None defers to it.
                deploy_optional_layer_artifacts(
                    contract_environ,
                    allow_missing_assets=None if "OPENMETADATA_ALLOW_MISSING_ASSETS" in contract_environ else True,
                    # Seeds only a project that ships local-demo-teams.yml (the bundled demo), on any provider: its
                    # governance names those people. A real project ships no such file and brings its own.
                    seed_demo_owners=True,
                )
            chart, values = _render_rollout(
                provider,
                activation,
                work_dir=Path(temporary),
                contract_environ=contract_environ,
                platform_globals=platform_globals,
                code_locations=code_locations,
                pull_secret=pull_secret,
                job_sizes=job_sizes,
                env=env,
            )
            publish_activation(store, activation)
            # Captured before the upgrade overwrites it: a rollback has to
            # restore the image and the code locations that were deployed
            # together. Re-rendering the previous activation against the
            # current contract pairs the old image with a module that may
            # exist only in the new one, and the failed readiness that
            # follows lets Helm restore the uncommitted new release - leaving
            # ACTIVE.json naming the old activation while the cluster runs
            # the new one.
            rollback = _rollback_target(provider, namespace=context.namespace, env=env)
            provider.tools.helm.upgrade_install(
                _RELEASE, chart, namespace=context.namespace, values=values, kube_context=kube_context, env=env
            )
            try:
                # Before the pointer moves: a webserver still serving the
                # previous snapshot is a stage whose runs do not run what
                # ACTIVE.json would name, so it fails the activation the same
                # way a pointer that will not commit does.
                _verify_webserver(
                    namespace=context.namespace,
                    code_locations=code_locations,
                    image=activation.project_code_image,
                    kube_context=kube_context,
                    log_prefix=str(context.paths.port_forward_log_prefix),
                    environ=contract_environ,
                )
                commit_active(store, activation)
            except (ProjectActivationError, ActivationError) as exc:
                _roll_back_activation(
                    provider,
                    exc,
                    store=store,
                    activation=activation,
                    previous=previous,
                    rollback=rollback,
                    chart=chart,
                    work_dir=Path(temporary),
                    contract_environ=contract_environ,
                    platform_globals=platform_globals,
                    kube_context=kube_context,
                    env=env,
                )
                raise
    return activation
