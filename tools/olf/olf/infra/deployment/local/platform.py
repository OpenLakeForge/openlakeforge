"""Local static platform Terraform orchestration.

Handles drift recovery, namespace adoption, Polaris job cleanup, and
bounded retries.
"""

from __future__ import annotations

import base64
import json
import os
import platform as host_platform
import re
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from olf.common import log
from olf.common.contract_state import PROVIDER_CONTRACTS_FILE_ENV
from olf.common.deployment.charts import TERRAFORM_VARIABLE_KEY, ChartSetting, prepare_chart
from olf.common.deployment.context import (
    LOG_COLLECTOR_NAMESPACE,
    alert_receiver_secrets_variables,
    bucket_variables,
    external_store_variables,
    identity_variables,
    job_variables,
    observability_variables,
    query_variables,
    source_egress_variables,
    stage_namespace,
    storage_variables,
)
from olf.common.deployment.context import topology_variables as _topology_variables
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.deployment.manifests import AGENT_SANDBOX, manifest_path, prepare_manifest
from olf.common.deployment.project_code import release_stamped_image
from olf.common.deployment.staged_terraform import write_backend_config
from olf.common.profile import AlertReceiver, QueryEngine
from olf.common.release._manifest import load_catalog
from olf.common.terraform_state import (
    S3StateBackend,
    StateStatus,
    onprem_state_backend,
    onprem_state_credentials,
    s3_client,
    state_status,
)
from olf.common.tooling.kubectl import KubeContextUnreachableError
from olf.common.tooling.retry import RetryPolicy, run_with_retry
from olf.common.tooling.terraform import REMOTE_BACKEND_FILE, external_state_options
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment import kube_ops
from olf.infra.deployment.alert_bind import KEY_NAMES_OUTPUT, receiver_statuses
from olf.infra.deployment.cloud.access import PLATFORM_API_IMAGE_ENV, pinned_platform_api_image
from olf.infra.deployment.engine import DeploymentConfig
from olf.infra.deployment.local import external_store
from olf.infra.deployment.local.reachability import unreachable_context_message
from olf.infra.deployment.storage_resize import grow_seaweedfs_volumes, plan_storage_resize, require_storage_class
from olf.infra.github_app import GitHubApp, store_app

_APP_SECRET_KEYS = ("app-id", "app-slug", "private-key")
_SEAWEEDFS_RESOURCE_ADDR = "module.seaweedfs[0].helm_release.seaweedfs"
_SHARED_NAMESPACE_RESOURCE_ADDR = "kubernetes_namespace_v1.shared"
_LOG_COLLECTOR_NAMESPACE_RESOURCE_ADDR = "kubernetes_namespace_v1.log_collector"
_POLARIS_JOB_PREFIXES = (
    "polaris-metastore-bootstrap-",
    "dex-credentials-",
    "oauth2-proxy-cookie-",
    "postgresql-credentials-",
)
# Every root's shared-services namespace was named "lakehouse" and addressed
# as `kubernetes_namespace_v1.lakehouse` before the stage-aware rewrite.
_LEGACY_SHARED_NAMESPACE = "lakehouse"
# modules/storage/postgresql's StatefulSet and container (its `release_name`).
_POSTGRES_STATEFULSET = "postgresql"
_POSTGRES_MAJOR = re.compile(r"(?:^|/)postgres:(\d+)")


def stage_namespace_resource_addr(stage: str) -> str:
    return f'kubernetes_namespace_v1.stage["{stage}"]'


def platform_var_files(config: LocalDeploymentConfig) -> tuple[str, ...]:
    return (str(config.terraform.var_file),) if config.terraform.var_file is not None else ()


def init_platform(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    *,
    env: Mapping[str, str],
    stream_output: bool = True,
    allow_local_state: bool = False,
) -> None:
    """`terraform init` of the platform root. With onprem's Kubernetes or S3 state backend it first checks the
    customer's namespace or bucket and any local state, and completes the staged root's backend from a config file.

    Never `-migrate-state`. `-reconfigure` only when `allow_local_state` marks a `restore` and the root's marker records
    another backend: that points the data dir at the new backend and moves no state, because `restore` pushes the file.
    A deploy leaves the refusal to Terraform."""
    namespace = config.context.topology.state_namespace
    platform_dir = config.paths.platform_terraform_dir
    if config.context.topology.state_store is not None:
        _require_s3_state(config, env, allow_local_state=allow_local_state)
        backend_config = _s3_backend(config).write_backend_config(
            "platform", config.paths.work_root / "terraform-backend"
        )
    elif namespace is None:
        tools.terraform.init(platform_dir, env=env, stream_output=stream_output)
        return
    else:
        _require_kubernetes_state(config, tools, namespace, env, allow_local_state=allow_local_state)
        backend_config = write_backend_config(config.paths.work_root, **_backend_coordinates(config, namespace))
    extra_args: tuple[str, ...] = (f"-backend-config={backend_config}",)
    if allow_local_state and (_terraform_data_dir(config, env) / "terraform.tfstate").is_file():
        if not _backend_initialised(config, env):
            extra_args = ("-reconfigure", *extra_args)
    tools.terraform.init(platform_dir, extra_args=extra_args, env=env, stream_output=stream_output)


def _require_kubernetes_state(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    namespace: str,
    env: Mapping[str, str],
    *,
    allow_local_state: bool = False,
) -> None:
    local_state = config.paths.platform_state_path
    if local_state.is_file() and not allow_local_state:
        raise DeploymentPreconditionError(
            f"spec.state selects the Kubernetes backend, but this deployment has local Terraform state at "
            f"{local_state}. A deploy does not move state between backends: take a copy with `olf infra state "
            f"export` before selecting the backend, then `olf infra state restore` it; nothing was changed."
        )
    if not kube_ops.namespace_exists(
        tools.kubectl,
        namespace,
        context=config.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
        strict=True,
    ):
        raise DeploymentPreconditionError(
            f"the Terraform state namespace '{namespace}' (spec.state.namespace) does not exist in context "
            f"'{config.kube_context}'. Create it first; olf never creates or deletes it. Nothing was changed."
        )


def _s3_backend(config: LocalDeploymentConfig) -> S3StateBackend:
    topology = config.context.topology
    store = topology.state_store
    assert store is not None
    return onprem_state_backend(
        topology.profile_name, endpoint=store.endpoint, bucket=store.bucket, region=store.region
    )


def _require_s3_state(
    config: LocalDeploymentConfig, env: Mapping[str, str], *, allow_local_state: bool = False
) -> StateStatus:
    """The customer's bucket must exist and keep object versions, and there must be no local state to leave behind.
    Everything is checked before Terraform runs, and no message carries a key or a response body."""
    from botocore.exceptions import BotoCoreError, ClientError

    credentials = onprem_state_credentials({**os.environ, **env})
    local_state = config.paths.platform_state_path
    if local_state.is_file() and not allow_local_state:
        raise DeploymentPreconditionError(
            f"spec.state selects the S3 backend, but this deployment has local Terraform state at "
            f"{local_state}. A deploy does not move state between backends: take a copy with `olf infra state "
            f"export` before selecting the backend, then `olf infra state restore` it; nothing was changed."
        )
    backend = _s3_backend(config)
    try:
        status = state_status(backend, s3_client(backend, credentials), ("platform",))
    except (BotoCoreError, ClientError) as exc:
        cause = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else type(exc).__name__
        raise DeploymentPreconditionError(
            f"the Terraform state store at {backend.endpoint} (spec.state.endpoint) could not be read: {cause}. "
            "Check the endpoint, the network path to it and the keys. Nothing was changed."
        ) from None
    if not status.bucket_exists:
        raise DeploymentPreconditionError(
            f"the Terraform state bucket '{backend.bucket}' (spec.state.bucket) does not exist at {backend.endpoint}. "
            "Create it first with versioning enabled; olf never creates or deletes it. Nothing was changed."
        )
    if status.versioning != "Enabled":
        raise DeploymentPreconditionError(
            f"the Terraform state bucket '{backend.bucket}' does not have versioning enabled (it is "
            f"{status.versioning or 'unset'}). Enable it first: versions are how a bad apply is recovered. "
            "Nothing was changed."
        )
    return status


def _state_secret_exists(config: LocalDeploymentConfig, tools: Toolkit, namespace: str, env: Mapping[str, str]) -> bool:
    """`terraform init` against the Kubernetes backend creates an empty state when there is none, so a read only
    initialises a root whose state already exists."""
    result = tools.kubectl.get(
        "secret",
        name=f"tfstate-default-{_backend_coordinates(config, namespace)['secret_suffix']}",
        namespace=namespace,
        context=config.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
        check=False,
    )
    if not result.ok and "NotFound" not in result.stderr:
        raise DeploymentPreconditionError(
            f"could not read the Terraform state in namespace '{namespace}': "
            f"{(result.stderr or result.stdout).strip() or 'kubectl failed'}"
        )
    return result.ok


def _backend_coordinates(config: LocalDeploymentConfig, namespace: str) -> dict[str, Any]:
    return {
        "secret_suffix": f"{config.context.topology.profile_name}-platform",
        "namespace": namespace,
        "config_path": config.paths.kubeconfig_path,
        "config_context": config.kube_context,
    }


def _terraform_data_dir(config: LocalDeploymentConfig, env: Mapping[str, str]) -> Path:
    root = config.paths.platform_terraform_dir
    overlay, _ = external_state_options(root, env, create=False)
    return Path(overlay.get("TF_DATA_DIR") or env.get("TF_DATA_DIR") or root / ".terraform")


def _backend_initialised(config: LocalDeploymentConfig, env: Mapping[str, str]) -> bool:
    """Terraform writes its backend marker only after a successful `init`. It counts only when it records this
    deployment's backend coordinates; any other leaves `init_platform` to run so Terraform enforces its own refusal."""
    data_dir = _terraform_data_dir(config, env)
    if config.context.topology.state_store is not None:
        s3 = _s3_backend(config)
        kind, expected = "s3", {"bucket": s3.bucket, "key": s3.key("platform"), "region": s3.region}
        endpoint = s3.endpoint
    else:
        endpoint = None
        namespace = config.context.topology.state_namespace or ""
        kind, expected = "kubernetes", {k: str(v) for k, v in _backend_coordinates(config, namespace).items()}
    try:
        backend = json.loads((data_dir / "terraform.tfstate").read_text(encoding="utf-8"))["backend"]
        recorded = backend["config"]
        # A changed endpoint must reach `init`, where Terraform refuses it, rather than read the old store.
        if endpoint is not None and (recorded.get("endpoints") or {}).get("s3") != endpoint:
            return False
        return backend["type"] == kind and all(recorded.get(key) == value for key, value in expected.items())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def ensure_staged_platform(
    config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str], environ: Mapping[str, str]
) -> None:
    """Make an onprem remote-state platform root readable on a clone that has not deployed or planned yet: stage
    the tree and init it (which only reads the cluster). Nothing else changes. A contract file, or a contract root other
    than the staged one, in `environ` is read as is; Terraform's output is captured so a command's own stdout stays
    clean."""
    topology = config.context.topology
    selected = environ.get("OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR")
    if not topology.remote_state or environ.get(PROVIDER_CONTRACTS_FILE_ENV):
        return
    if selected and Path(selected).resolve() != config.paths.platform_terraform_dir.resolve():
        return
    staged = (config.paths.platform_terraform_dir / REMOTE_BACKEND_FILE).is_file()
    if not (staged and _backend_initialised(config, env)):
        if topology.state_store is not None:
            # A marker for these coordinates with the tree gone is only a clone to restage; any other is refused.
            if (_terraform_data_dir(config, env) / "terraform.tfstate").is_file() and not _backend_initialised(
                config, env
            ):
                # An empty new store must not pass as "nothing applied yet" while the root still points at the old one.
                raise DeploymentPreconditionError(
                    "the Terraform state backend changed: this root was initialised for another backend or store. "
                    "Move the state with `olf infra state export` and `olf infra state restore`; nothing was changed."
                )
            applied = _require_s3_state(config, env).states["platform"]
        else:
            namespace = topology.state_namespace or ""
            _require_kubernetes_state(config, tools, namespace, env)
            applied = _state_secret_exists(config, tools, namespace, env)
        if not applied:
            return  # no platform applied yet: contracts stay unavailable, and the read writes nothing
        config.context.prepare_directories()
        init_platform(config, tools, env=env, stream_output=False)


def prepare_charts(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    """Ensure every Terraform-referenced chart archive is cached and digest-verified."""
    config.context.prepare_directories()
    for setting in config.charts.values():
        prepare_chart(
            setting,
            helm=tools.helm,
            paths=config.paths,
            env=env,
            retry_policy=config.terraform.apply_retry,
        )
    if config.context.topology.query_engine is QueryEngine.DUCKDB:
        prepare_manifest(_catalog_path(config), AGENT_SANDBOX, cache_root=config.paths.cache_root)


def topology_variables(config: LocalDeploymentConfig) -> dict[str, str]:
    """The resolved topology, as the platform root's typed Terraform inputs.

    See `olf.common.deployment.context.topology_variables` - shared with the AWS
    and Azure roots, which took on the same `stages` input.
    """
    return _topology_variables(config.context)


# Deploys the TLS-terminating proxy that plays the customer's edge (the tls: external e2e variant).
TEST_EDGE_ENV = "OLF_E2E_TEST_EDGE"


def access_variables(config: LocalDeploymentConfig, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """`spec.access` as the local root's inputs; absent, the root deploys no ingress."""
    access = config.context.topology.access
    if access is None:
        return {}
    variables = {"access_base_domain": access.base_domain, "access_tls": access.tls}
    if not access.portal_enabled:
        variables["access_portal_enabled"] = "false"
    if access.tls == "external":
        env = os.environ if environ is None else environ
        variables["access_trusted_proxies"] = json.dumps(list(access.trusted_proxies))
        variables["access_test_edge"] = "true" if env.get(TEST_EDGE_ENV) == "1" else "false"
    return variables


def needs_platform_api(config: LocalDeploymentConfig) -> bool:
    topology = config.context.topology
    return (
        topology.access is not None
        or bool(topology.observability.alert_receivers)
        or config.platform_features.governance_enabled
    )


def platform_api_variables(config: LocalDeploymentConfig, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The platform API is served on the portal's host, so it is deployed with spec.access: it validates tokens
    against the issuer under spec.identity, and serves every caller anonymously without one (ADR 0021, decision 8).
    The alert evaluator runs the same image, so alert receivers build it too, as does the quality reconciler (ADR
    0007) for each governed stage. Kind, onprem, Scaleway and OVHcloud deploy `PLATFORM_API_IMAGE`, else the catalog
    pin, as Superset deploys its own; on kind `BUILD_PLATFORM_API_IMAGE`, or a non-amd64 host the published image does
    not serve, builds it from source instead, under a reference computed from its sources. This is the one place that
    decides, so a plan and the apply after it name the same image."""
    if not needs_platform_api(config):
        return {}
    env = os.environ if environ is None else environ
    if (
        config.context.has_foundation
        and config.images.builds_platform_api(host_platform.machine())
        and not env.get(PLATFORM_API_IMAGE_ENV)
    ):
        from olf.infra.deployment.local import images

        return {"platform_api_image": images.platform_api_image(config)}
    image = pinned_platform_api_image(config.context.paths.distribution_root, env)
    return {"platform_api_image": image} if image else {}


def _read_github_secret(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str], output: str):
    identity = config.context.topology.identity
    assert identity is not None and identity.github is not None
    return tools.kubectl.get(
        "secret",
        name=identity.github.oauth_app_secret_ref.name,
        namespace=config.context.shared_namespace,
        output=output,
        context=config.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
        check=False,
    )


def read_github_app_secret(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> dict[str, str]:
    """The decoded `app-id`, `app-slug` and `private-key` of a GitHub App Secret; empty when any is absent (a
    hand-made OAuth App, or a Secret from before they were stored) or unreadable."""
    result = _read_github_secret(config, tools, env=env, output="json")
    try:
        data = {key: base64.b64decode(json.loads(result.stdout)["data"][key]).decode() for key in _APP_SECRET_KEYS}
    except (ValueError, KeyError, TypeError):
        return {}
    return data if result.ok else {}


def github_connect_needed(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> bool:
    """Whether `olf infra deploy` must run the GitHub manifest flow: interactive, enabled, and no Secret yet. A cluster
    that does not exist yet cannot hold one."""
    identity = config.context.topology.identity
    if identity is None or identity.github is None or not config.context.github_connect:
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("CI")):
        return False
    if config.cluster.name not in tools.kind.get_clusters(env=env):
        return True
    result = _read_github_secret(config, tools, env=env, output="name")
    return not result.ok and "NotFound" in result.stderr


def require_github_oauth_secret(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    *,
    env: Mapping[str, str],
    create_namespace: Callable[[], None],
    github_app: GitHubApp | None = None,
) -> None:
    """Dex reads the GitHub OAuth App through `secretKeyRef` and would otherwise sit in
    CreateContainerConfigError. Only key names are read. The shared namespace is made first when absent,
    so the operator has somewhere to create the Secret. A missing Secret is written from `github_app`, the App
    the manifest flow created (in memory) before the foundation apply."""
    identity = config.context.topology.identity
    github = identity.github if identity else None
    if github is None:
        return
    ref, namespace = github.oauth_app_secret_ref, config.context.shared_namespace
    command = (
        f"kubectl -n {namespace} create secret generic {ref.name} "
        f'--from-literal={ref.client_id_key}="$GITHUB_CLIENT_ID" '
        f'--from-literal={ref.client_secret_key}="$GITHUB_CLIENT_SECRET"'
    )
    if not kube_ops.namespace_exists(
        tools.kubectl, namespace, context=config.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env
    ):
        create_namespace()

    keys = r'go-template={{range $key, $_ := .data}}{{$key}}{{"\n"}}{{end}}'
    result = _read_github_secret(config, tools, env=env, output=keys)
    if not result.ok and "NotFound" in result.stderr and github_app is not None:
        store_app(config.context, github_app, tools.kubectl)
        result = _read_github_secret(config, tools, env=env, output=keys)
    if not result.ok:
        raise DeploymentPreconditionError(
            f"spec.identity.github needs the GitHub OAuth App Secret '{ref.name}' in namespace '{namespace}' "
            f"(docs/guides/identity/connect-github.md); kubectl could not read it: "
            f"{result.stderr.strip() or 'non-zero status'}. Run `olf infra github connect` to create the GitHub App "
            f"and store it, or create a hand-made OAuth App's Secret (set GITHUB_CLIENT_ID and "
            f"GITHUB_CLIENT_SECRET first): {command}. In a terminal, `olf infra deploy` does this itself unless "
            f"--no-github-connect is set."
        )
    missing = {ref.client_id_key, ref.client_secret_key} - set(result.stdout.split())
    if missing:
        raise DeploymentPreconditionError(
            f"Secret '{ref.name}' in namespace '{namespace}' lacks key(s) {sorted(missing)}; "
            f"spec.identity.github.oauth_app_secret_ref names them. "
            f"Re-run `olf infra github connect`, or recreate it (kubectl delete secret {ref.name} first): {command}"
        )


def require_alert_receiver_secrets(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    *,
    env: Mapping[str, str],
    create_namespace: Callable[[], None],
) -> None:
    """The evaluator reads each webhook URL through `secretKeyRef`, so a missing Secret or key would leave its Jobs in
    CreateContainerConfigError, silently, while nothing alerts. Terraform cannot check it without a data source,
    which would put the URL into state (ADR 0023, decision 4). Only key names are read, never a value."""
    receivers = config.context.topology.observability.alert_receivers
    if not receivers:
        return
    namespace = config.context.shared_namespace
    if not kube_ops.namespace_exists(
        tools.kubectl, namespace, context=config.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env
    ):
        create_namespace()

    statuses = receiver_statuses(
        receivers,
        tools.kubectl,
        namespace=namespace,
        context=config.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
    )
    problems: list[str] = []
    for status in statuses:
        command = f"olf infra alerts bind {status.receiver} -f <profile>"
        if status.present is None:
            problems.append(
                f"receiver '{status.receiver}': Secret '{status.secret}' is not readable in namespace '{namespace}'. "
                f"Bind it: {command}"
            )
        elif not status.bound:
            problems.append(
                f"receiver '{status.receiver}': Secret '{status.secret}' in namespace '{namespace}' lacks key "
                f"'{status.key}' (it has {sorted(status.present)}). Bind it: {command}"
            )
    if problems:
        raise DeploymentPreconditionError(
            "spec.observability.alerts.receivers reference a Secret the evaluator cannot read (the URL is the "
            "receiver's credential):\n  " + "\n  ".join(problems)
        )
    app_problems = _github_app_problems(config, tools, env=env, receivers=receivers)
    if app_problems:
        raise DeploymentPreconditionError("spec.observability.alerts.receivers:\n  " + "\n  ".join(app_problems))


def _github_app_problems(
    config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str], receivers: Sequence[AlertReceiver]
) -> list[str]:
    """A `github-discussions` receiver posts as the GitHub App, whose credentials sit in the Secret the identity block
    names; an OAuth App Secret has no `app-id` or `private-key`. Only key names are read."""
    github = config.context.topology.identity.github if config.context.topology.identity else None
    names = [r.name for r in receivers if r.type == "github-discussions"]
    if not names or github is None:
        return []
    ref, namespace = github.oauth_app_secret_ref, config.context.shared_namespace
    result = _read_github_secret(config, tools, env=env, output=KEY_NAMES_OUTPUT)
    held = set(result.stdout.split()) if result.ok else set()
    needed = {"app-id", "private-key"}
    if result.ok and needed <= held:
        return []
    cause = (
        f"Secret '{ref.name}' is not readable in namespace '{namespace}'"
        if not result.ok
        else f"Secret '{ref.name}' in namespace '{namespace}' lacks key(s) {sorted(needed - held)}"
    )
    return [
        f"receiver '{name}': a github-discussions receiver needs the GitHub App; {cause}. "
        "Run `olf infra github connect`"
        for name in names
    ]


def store_egress_variables(config: LocalDeploymentConfig) -> dict[str, str]:
    """The addresses the pods may reach the customer's S3 store at, resolved now (NetworkPolicy has no host names)."""
    endpoint = config.context.topology.storage_endpoint
    if endpoint is None:
        return {}
    return {"storage_egress_cidrs": json.dumps(external_store.egress_cidrs(endpoint))}


def _catalog_path(config: LocalDeploymentConfig) -> Path:
    return config.paths.distribution_root / "release" / "component-catalog.yaml"


def query_engine_variables(config: LocalDeploymentConfig) -> dict[str, str]:
    """`spec.query.engine duckdb` installs agent-sandbox, so only then does the root get its manifest (which
    `prepare_charts` has downloaded and checked). trino sends nothing and the root installs none of it.
    `trino_enabled` is false whenever the profile needs no Trino, which `trino_required` decides."""
    topology = config.context.topology
    variables = {} if topology.trino_required else {"trino_enabled": "false"}
    if topology.query_engine is not QueryEngine.DUCKDB:
        return variables
    path = manifest_path(_catalog_path(config), AGENT_SANDBOX, cache_root=config.paths.cache_root)
    return variables | {"query_engine": QueryEngine.DUCKDB.value, "agent_sandbox_manifest_path": str(path)}


DUCKDB_QUERY_IMAGE_ENV = "DUCKDB_QUERY_IMAGE"


def duckdb_query_variables(config: LocalDeploymentConfig, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The DuckDB query image of `spec.query.engine duckdb`: `DUCKDB_QUERY_IMAGE`, else on kind the image built from
    `images/duckdb-query` under a reference named after its sources, else the one a release stamped into its catalog
    (the repository catalog pins none: the first release publishes it, as for the example project image)."""
    if config.context.topology.query_engine is not QueryEngine.DUCKDB:
        return {}
    env = os.environ if environ is None else environ
    if env.get(DUCKDB_QUERY_IMAGE_ENV):
        return {"duckdb_query_image": env[DUCKDB_QUERY_IMAGE_ENV]}
    if config.context.has_foundation:
        from olf.infra.deployment.local import images

        return {"duckdb_query_image": images.duckdb_query_image(config)}
    image = release_stamped_image(config.context.paths.distribution_root, "duckdb_query")
    return {"duckdb_query_image": image} if image else {}


QUERY_GATEWAY_IMAGE_ENV = "QUERY_GATEWAY_IMAGE"


def query_gateway_variables(config: LocalDeploymentConfig, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The query gateway image of `spec.query.engine duckdb`, chosen as `duckdb_query_variables` chooses its image."""
    if config.context.topology.query_engine is not QueryEngine.DUCKDB:
        return {}
    env = os.environ if environ is None else environ
    if env.get(QUERY_GATEWAY_IMAGE_ENV):
        return {"query_gateway_image": env[QUERY_GATEWAY_IMAGE_ENV]}
    if config.context.has_foundation:
        from olf.infra.deployment.local import images

        return {"query_gateway_image": images.query_gateway_image(config)}
    image = release_stamped_image(config.context.paths.distribution_root, "query_gateway")
    return {"query_gateway_image": image} if image else {}


def platform_apply_variables(config: LocalDeploymentConfig) -> dict[str, str]:
    images = config.images
    return (
        topology_variables(config)
        | query_variables(config.context)
        | query_engine_variables(config)
        | duckdb_query_variables(config)
        | query_gateway_variables(config)
        | job_variables(config.context)
        | observability_variables(config.context)
        | alert_receiver_secrets_variables(config.context)
        | storage_variables(config.context)
        | store_egress_variables(config)
        | {
            "kube_context": config.kube_context,
            "kubeconfig_path": str(config.paths.kubeconfig_path),
            # The Terraform helm provider (not the `helm` CLI olf's own tooling
            # wraps) writes its own repository cache/config from these two
            # variables. Its computed default lives beneath the Terraform root,
            # which for an installed distribution is the read-only payload -
            # always pass the writable paths olf already resolved.
            "helm_repository_cache_path": str(config.paths.helm_repository_cache),
            "helm_repository_config_path": str(config.paths.helm_repository_config),
        }
        | foundation_variables(config)
        | {
            "project_code_image_repository": images.project_code_repository,
            "project_code_image_tag": images.project_code_tag,
            "project_code_image_pull_policy": images.project_code_pull_policy,
            "project_code_image_revision": images.project_code_revision,
        }
        | access_variables(config)
        | identity_variables(config.context)
        | cached_chart_variables(config)
        | {
            TERRAFORM_VARIABLE_KEY[setting.name]: chart_path_variable(config, setting)
            for setting in config.charts.values()
        }
        | platform_api_variables(config)
        | source_egress_variables(config.context)
    )


def chart_path_variable(config: LocalDeploymentConfig, setting: ChartSetting) -> str:
    """The `chart` value Terraform stores for a release, which a plan from another clone compares against its own.

    An archive in olf's own chart cache is passed relative to the directory Terraform runs in (`-chdir` moves the
    process there, so the helm provider resolves it against that directory): the same layout gives the same string in
    every clone and every `OLF_HOME`, and a chart version or digest change still changes the file name. An
    operator-supplied archive keeps its absolute path.
    """
    package = Path(setting.package_path)
    if setting.supplied or not package.is_relative_to(config.paths.helm_cache_dir):
        return str(package)
    return Path(os.path.relpath(package, config.paths.platform_terraform_dir)).as_posix()


def cached_chart_variables(config: LocalDeploymentConfig) -> dict[str, str]:
    """Chart archives already in the local cache.

    A `helm_release` whose `chart` is a repository name makes the Terraform
    helm provider fetch that repository's index -- on destroy as well as on
    apply -- so a teardown would need the chart repos to be reachable to
    remove a release. Pointing it back at the archive the apply used keeps
    destroy working offline. Archives that are not cached are omitted rather
    than passed as missing paths, which the provider would reject outright.

    This walks every known chart, not only the ones this topology deploys.
    Disabling the last analytics or governance stage is exactly the apply that
    has to destroy that release, and by then the capability gate no longer
    selects its chart -- so an apply, too, is given the cached archives for the
    optional releases that may still be in state.
    """
    return {
        TERRAFORM_VARIABLE_KEY[setting.name]: chart_path_variable(config, setting)
        for setting in config.charts.all_values()
        if setting.package_path is not None and Path(setting.package_path).is_file()
    }


def platform_destroy_variables(config: LocalDeploymentConfig) -> dict[str, str]:
    return (
        topology_variables(config)
        | bucket_variables(config.context)
        | external_store_variables(config.context)
        | {
            "kube_context": config.kube_context,
            "kubeconfig_path": str(config.paths.kubeconfig_path),
            "helm_repository_cache_path": str(config.paths.helm_repository_cache),
            "helm_repository_config_path": str(config.paths.helm_repository_config),
        }
        | foundation_variables(config)
        | cached_chart_variables(config)
    )


# What `terraform import` prints when the object it was asked to adopt does not exist.
_NON_EXISTENT_IMPORT = "Cannot import non-existent remote object"
# What `terraform output` says when the root has never been applied, or was
# applied before this output existed. Anything else is a real failure.
_NO_APPLIED_OUTPUT_MARKERS = (
    "no outputs found",
    "output variable requested could not be found",
    "not found in state",
)


def applied_stage_names(config: DeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> tuple[str, ...]:
    """Stages the platform root has already applied, empty before any apply.

    Only a positively identified "there is no such output" answer counts as
    empty. Any other `terraform output` failure -- an unreadable state file, a
    lock, a broken toolchain -- propagates: swallowing it would report a
    multi-stage deployment as having no stages, and `require_no_stage_removal`
    would then wave through the very apply it exists to stop.
    """
    applied = _applied_output(config, tools, "stage_names", env=env)
    if not isinstance(applied, list):
        return ()
    return tuple(str(name) for name in applied)


def _applied_output(config: DeploymentConfig, tools: Toolkit, name: str, *, env: Mapping[str, str]) -> Any:
    """One platform-root output, or None while the root has none (never applied, or applied before it existed)."""
    try:
        return tools.terraform.output_json(config.paths.platform_terraform_dir, name, env=env)
    except CommandExecutionError as exc:
        detail = f"{exc}".lower()
        if any(marker in detail for marker in _NO_APPLIED_OUTPUT_MARKERS):
            return None
        raise


def deployed_stages_the_topology_dropped(
    config: DeploymentConfig,
    tools: Toolkit,
    *,
    kube_context: str,
    env: Mapping[str, str],
) -> tuple[str, ...]:
    """Stages that are deployed but no longer in the resolved topology.

    Two independent signals, because either one alone has a blind spot. The
    `stage_names` output is authoritative while Terraform state is intact, and
    names stages whose namespace may already be gone. Namespaces still
    labelled as this deployment's cover the case the output cannot see at all:
    state missing or drifted, which is exactly when `platform_up` reaches for
    the destructive reset.

    A namespace is reported under its stage name where it has one, so the
    caller's message reads the same whichever signal found it.
    """
    enabled = {stage.value for stage in config.context.enabled_stages}
    owned = set(config.context.owned_namespaces)
    dropped = {stage for stage in applied_stage_names(config, tools, env=env) if stage not in enabled}
    for namespace in kube_ops.managed_namespaces(
        tools.kubectl,
        profile_name=config.context.topology.profile_name,
        context=kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
    ):
        if namespace in owned:
            continue
        dropped.add(_stage_for_namespace(config, namespace) or namespace)
    return tuple(sorted(dropped))


def _stage_for_namespace(config: DeploymentConfig, namespace: str) -> str | None:
    """The stage a namespace belongs to, from the resolved topology -- which
    carries every stage the resolver knows, disabled ones included."""
    return next(
        (stage.name.value for stage in config.context.topology.stages if stage_namespace(stage.name) == namespace),
        None,
    )


def require_no_stage_removal(
    config: DeploymentConfig,
    tools: Toolkit,
    *,
    kube_context: str,
    env: Mapping[str, str],
) -> None:
    """Refuse an ordinary apply that would drop an already-deployed stage.

    Disabling a stage in the Deployment Profile is a destructive operation:
    the apply that follows deletes that stage's namespace, the services in it,
    and their credentials. Its databases on the shared PostgreSQL server are
    deliberately left behind -- dropping a stage's run and report history as a
    side effect of a profile edit is not something an apply should do -- so
    re-enabling the stage reconnects to that existing state. Terraform's own
    `prevent_destroy` cannot be made conditional, so the opt-in lives here.

    This runs before the drift reset, and deliberately covers what is in the
    cluster as well as what is in state: the reset tears the platform down by
    label, so with state missing it would otherwise delete a dropped stage's
    namespace under a guard that had nothing to read.
    """
    removed = deployed_stages_the_topology_dropped(config, tools, kube_context=kube_context, env=env)
    if not removed or config.context.allow_stage_removal:
        return
    raise DeploymentPreconditionError(
        f"applying would remove already-deployed stage(s) {', '.join(removed)}, deleting their "
        "namespaces, services, and credentials. Their databases stay on the shared PostgreSQL server, so "
        "re-enabling a stage reuses its existing run history. Re-run with --allow-stage-removal to proceed."
    )


def require_no_shared_namespace_replacement(
    config: DeploymentConfig,
    tools: Toolkit,
    *,
    kube_context: str,
    env: Mapping[str, str],
) -> None:
    """Refuse an apply that would silently replace the pre-v0.3 shared namespace.

    Every root's shared-services namespace was named `lakehouse` and addressed
    as `kubernetes_namespace_v1.lakehouse` before the stage-aware rewrite; it
    is now `kubernetes_namespace_v1.shared`, named `config.context.
    shared_namespace` (`olf-system` by default). A Kubernetes namespace's name
    is immutable and Terraform's own state still has the old resource
    address, so an apply against an already-deployed pre-v0.3 cluster plans
    to destroy `lakehouse` - and everything stateful inside it (SeaweedFS,
    PostgreSQL, Polaris) - and create an empty `olf-system` in its place.
    `import_namespace_if_missing_in_state` cannot rescue this on its own: it
    only imports a namespace already named `shared_namespace`, which does not
    exist yet on an unmigrated cluster.
    """
    shared_namespace = config.context.shared_namespace
    if shared_namespace == _LEGACY_SHARED_NAMESPACE or config.context.allow_stage_removal:
        return
    if not kube_ops.namespace_exists(
        tools.kubectl,
        _LEGACY_SHARED_NAMESPACE,
        context=kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
    ):
        return
    raise DeploymentPreconditionError(
        f"a '{_LEGACY_SHARED_NAMESPACE}' namespace already exists from a pre-v0.3 deployment, but this "
        f"apply's shared namespace is now '{shared_namespace}'. Applying would destroy '{_LEGACY_SHARED_NAMESPACE}' "
        "- and the SeaweedFS, PostgreSQL, and Polaris state inside it - to create an empty "
        f"'{shared_namespace}' in its place. Migrate the shared services' data manually first, or re-run with "
        "--allow-stage-removal to accept the loss."
    )


def _postgres_major(image: str) -> int | None:
    """The PostgreSQL major an image reference names (`postgres:16-alpine@sha256:...` -> 16), or None."""
    match = _POSTGRES_MAJOR.search(image)
    return int(match.group(1)) if match else None


def require_no_postgres_major_change(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    *,
    kube_context: str,
    env: Mapping[str, str],
) -> None:
    """Refuse an apply that would start the shared PostgreSQL on a data directory of another major version.

    A PostgreSQL server only starts on a data directory its own major version initialised, and olf carries no
    `pg_upgrade` step. Rolling the StatefulSet onto a new major would leave `postgresql-0` crash-looping on
    "database files are incompatible with server" until the apply times out. The deployed StatefulSet's image is
    the version that initialised the volume, so compare it with the catalog's pin before applying.
    """
    result = tools.kubectl.get(
        "statefulset",
        name=_POSTGRES_STATEFULSET,
        namespace=config.context.shared_namespace,
        context=kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        output=f'jsonpath={{.spec.template.spec.containers[?(@.name=="{_POSTGRES_STATEFULSET}")].image}}',
        extra_args=("--ignore-not-found",),
        env=env,
        check=False,
    )
    if not result.ok:
        detail = (result.stderr or result.stdout).strip()
        raise DeploymentPreconditionError(
            f"could not read the deployed PostgreSQL StatefulSet: {detail or 'kubectl returned a non-zero status'}. "
            "Whether its data directory matches this release's PostgreSQL major cannot be determined; restore "
            "access to the cluster and re-run."
        )
    deployed = _postgres_major(result.stdout.strip())
    if deployed is None:
        return  # nothing deployed yet, or an image this check cannot read a version from
    catalog = load_catalog(config.paths.distribution_root / "release" / "component-catalog.yaml")
    wanted = _postgres_major(str(catalog["components"]["images"]["postgres"]))
    if wanted is None or wanted == deployed:
        return
    raise DeploymentPreconditionError(
        f"the shared PostgreSQL in '{config.context.shared_namespace}' runs PostgreSQL {deployed}, and this release "
        f"deploys PostgreSQL {wanted}. PostgreSQL {wanted} cannot start on a PostgreSQL {deployed} data directory and "
        "olf does not migrate it. Destroy and redeploy the local stack (`olf infra destroy`, then `olf infra deploy`); "
        "the Dagster run history, Polaris catalog, Superset dashboards, OpenMetadata entities and Dex state in that "
        "database are not carried over. See the CHANGELOG's migration note for this release."
    )


def renamed_buckets(config: DeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """Deployed bucket name to the name the resolved topology now derives, for every bucket whose name differs.

    Reads the applied `provider_contracts` output, so only a root that has been applied can report a rename.
    """
    contracts = _applied_output(config, tools, "provider_contracts", env=env)
    if not isinstance(contracts, Mapping):
        return {}
    topology = config.context.topology
    expected = topology.bucket_names()
    renamed: dict[str, tuple[str, str]] = {}
    for stage, layers in expected.items():
        storage = ((contracts.get("stages") or {}).get(stage) or {}).get("storage") or {}
        for layer, wanted in layers.items():
            deployed = (storage.get(layer) or {}).get("bucket_name")
            if deployed and deployed != wanted:
                renamed[f"{stage}/{layer}"] = (deployed, wanted)
    ops = ((contracts.get("shared") or {}).get("ops_storage") or {}).get("bucket_name")
    if ops and ops != topology.ops_bucket_name():
        renamed["ops"] = (ops, topology.ops_bucket_name())
    return renamed


def require_no_bucket_rename(config: DeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    """Refuse an apply that would move a deployed bucket to a new name.

    A bucket's name is the key of its data: Terraform creates the new bucket empty, Polaris keeps the old
    `allowedLocations` and every table's metadata pointer, and a backup names the old buckets. Nothing carries the
    objects over, so the upgrade from `lakehouse-<stage>-<layer>` names is a fresh deployment.
    `--allow-stage-removal` is the same accept-the-loss opt-in `require_no_shared_namespace_replacement` uses.
    """
    renamed = renamed_buckets(config, tools, env=env)
    if not renamed or config.context.allow_stage_removal:
        return
    listing = ", ".join(f"{old} -> {new}" for old, new in renamed.values())
    raise DeploymentPreconditionError(
        f"applying would rename already-deployed bucket(s): {listing}. The data in them is not carried over and "
        "Polaris keeps pointing at the old names. Back up with `olf infra backup` if you need the data, run "
        "`olf infra destroy`, then deploy again; or re-run with --allow-stage-removal to apply anyway and "
        "start with empty buckets."
    )


def foundation_variables(config: LocalDeploymentConfig) -> dict[str, str]:
    """Where the root learns its cluster: the foundation's state, or, with none, the provider name."""
    if config.context.has_foundation:
        return {"foundation_state_path": str(config.paths.foundation_state_path)}
    return {"foundation_enabled": "false", "provider_name": config.context.provider.value}


def require_foundation_state(config: LocalDeploymentConfig) -> None:
    if not config.paths.foundation_state_path.is_file():
        raise DeploymentPreconditionError(
            f"local foundation Terraform state is missing: {config.paths.foundation_state_path}. "
            "Run the foundation phase before applying the local platform."
        )


def platform_state_holds_core(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> bool:
    """Whether the platform state holds the core objects. One that holds the shared namespace is not lost, only
    behind: a previous apply stopped after creating it (the GitHub identity Secret preflight), and resetting would
    delete the namespace and the Secret the operator just added."""
    platform_dir = config.paths.platform_terraform_dir
    return any(
        kube_ops.state_has_resource(tools.terraform, platform_dir, addr, env=env)
        for addr in (_SEAWEEDFS_RESOURCE_ADDR, _SHARED_NAMESPACE_RESOURCE_ADDR)
    )


def prepare_targets(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    """The fallible setup of `apply_targets`, so a rotation runs it before it deletes anything."""
    prepare_charts(config, tools, env=env)
    init_platform(config, tools, env=env)
    require_no_stage_removal(config, tools, kube_context=config.kube_context, env=env)
    require_no_bucket_rename(config, tools, env=env)


def apply_targets(
    config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str], extra_args: list[str]
) -> None:
    """Apply only what `extra_args` (-target, -replace) name, for rotations, after `prepare_targets`. It skips the
    image build, the drift reset (which can tear down namespaces) and everything else `platform_up` does."""
    if not platform_state_holds_core(config, tools, env=env):
        raise DeploymentPreconditionError("platform state has drifted; run olf infra deploy first")
    run_with_retry(
        lambda: tools.terraform.apply(
            config.paths.platform_terraform_dir,
            var_files=platform_var_files(config),
            variables=platform_apply_variables(config),
            extra_args=extra_args,
            env=env,
        ),
        policy=config.terraform.apply_retry,
        retry_if=_retry_if_logging("Terraform apply", config.terraform.apply_retry),
    )


@dataclass(frozen=True)
class NullIdentityInstance:
    address: str
    import_id: str | None
    tainted: bool


def null_identity_instances(state: Mapping[str, Any]) -> list[NullIdentityInstance]:
    """Every `kubernetes_*` resource instance stored with an identity whose fields are all null.

    hashicorp/kubernetes 2.38 records an identity per resource, and a create that fails after the object exists
    (a rollout wait that times out) stores it with every field null. The next refresh reads the real identity,
    Terraform rejects it as an "Unexpected Identity Change", and every later apply aborts before planning.
    Terraform accepts a refreshed identity when none was stored, so a re-import clears it. The import id of a
    `kubernetes_*` resource is its `namespace/name` id; other providers' ids differ (helm_release imports as
    `namespace/name` but stores the bare name), so they are left alone.
    """
    found = []
    for resource in state.get("resources", []):
        if resource.get("mode") != "managed" or not resource["type"].startswith("kubernetes_"):
            continue
        base = ".".join(part for part in (resource.get("module"), resource["type"], resource["name"]) if part)
        for instance in resource.get("instances", []):
            identity = instance.get("identity")
            if not isinstance(identity, dict) or any(value is not None for value in identity.values()):
                continue
            attributes = instance.get("attributes") or {}
            metadata = (attributes.get("metadata") or [{}])[0]
            import_id = attributes.get("id") or "/".join(
                part for part in (metadata.get("namespace"), metadata.get("name")) if part
            )
            key = instance.get("index_key")
            address = base if key is None else f"{base}[{json.dumps(key)}]"
            found.append(NullIdentityInstance(address, import_id or None, instance.get("status") == "tainted"))
    return found


def reimport_null_identity_instances(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    *,
    var_files: tuple[str, ...],
    variables: Mapping[str, str],
    env: Mapping[str, str],
) -> None:
    state_path = config.paths.platform_state_path
    platform_dir = config.paths.platform_terraform_dir
    # With a remote backend there is no state file: Terraform reads and writes the Secret or the object.
    remote = config.context.topology.remote_state
    if remote:
        state_text = tools.terraform.state_pull(platform_dir, env=env)
    elif state_path.is_file():
        state_text = state_path.read_text()
    else:
        return
    for instance in null_identity_instances(json.loads(state_text or "{}")):
        if instance.import_id is None:
            log.warn(
                f"{instance.address} is stored with a null identity but has no id to re-import it by; the apply "
                "will fail with 'Unexpected Identity Change' until it is removed from state by hand."
            )
            continue
        log.warn(f"{instance.address} is stored with a null identity after an interrupted create; re-importing it...")
        before = tools.terraform.state_pull(platform_dir, env=env).encode() if remote else state_path.read_bytes()
        tools.terraform.state_rm(platform_dir, instance.address, env=env)
        try:
            tools.terraform.import_resource(
                platform_dir, instance.address, instance.import_id, var_files=var_files, variables=variables, env=env
            )
        except CommandExecutionError as exc:
            if _NON_EXISTENT_IMPORT in exc.stderr:
                # The failed object is gone (an unhealthy release or failed Job cleaned up above): the apply
                # creates it again, which is what removing it from state is for.
                continue
            # Out of state while the object exists, every later apply would fail "already exists".
            if remote:
                _restore_remote_state(tools, platform_dir, before, env=env, cause=exc)
            else:
                state_path.write_bytes(before)
            raise
        if instance.tainted:
            # A create that failed left it tainted so the next apply replaces it and waits again; the import
            # alone would adopt a Job that never completed or a Deployment that never rolled out.
            tools.terraform.taint(platform_dir, instance.address, env=env)


def _restore_remote_state(
    tools: Toolkit, platform_dir: Path, snapshot: bytes, *, env: Mapping[str, str], cause: CommandExecutionError
) -> None:
    """Put the pre-`state rm` snapshot back. `state rm` advanced the remote serial, and Terraform refuses an unforced
    push at or below it, so the snapshot goes up one serial past the current state, of the same lineage only."""
    document = json.loads(snapshot)
    current = json.loads(tools.terraform.state_pull(platform_dir, env=env) or "{}")
    if current.get("lineage") != document.get("lineage"):
        raise DeploymentPreconditionError(
            f"re-importing failed ({cause}) and the state could not be restored: the remote state's lineage "
            f"{current.get('lineage')!r} differs from the saved one {document.get('lineage')!r}"
        ) from cause
    document["serial"] = int(current.get("serial", 0)) + 1
    with tempfile.TemporaryDirectory() as scratch:  # state can hold secrets: private dir, removed at once
        saved = Path(scratch) / "state.json"
        saved.write_text(json.dumps(document))
        tools.terraform.state_push(platform_dir, saved, env=env)


def reset_drifted_platform_if_needed(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> bool:
    if not kube_ops.namespace_exists(
        tools.kubectl,
        config.context.shared_namespace,
        context=config.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
    ):
        return False
    if platform_state_holds_core(config, tools, env=env):
        return False
    if not config.context.allow_platform_reset:
        # The usual cause is not lost state but state kept elsewhere: the path depends on the run mode and the
        # checkout, so the reset would wipe a healthy platform. Only the operator can tell the two apart.
        raise DeploymentPreconditionError(
            f"the local platform runs in cluster '{config.cluster.name}' (namespace "
            f"'{config.context.shared_namespace}' exists), but the platform Terraform state at "
            f"{config.paths.platform_state_path} does not hold it. This happens when the stack was deployed from "
            "another checkout or worktree, from an installed distribution instead of a checkout (or the reverse), "
            "or when the state file was deleted, for example by `git clean -fdx`. Run olf from where the stack was "
            "deployed, or restore that state file. To delete the platform and every namespace it owns, with their "
            "PersistentVolumeClaims (all SeaweedFS objects, PostgreSQL databases and Polaris catalog state), and "
            "deploy it again empty, re-run with --allow-platform-reset."
        )

    log.warn("local platform resources exist in-cluster but Terraform state is missing core objects.")
    log.warn("resetting the local platform before apply (--allow-platform-reset)...")

    from olf.infra.deployment.local import teardown

    teardown.platform_down(config, tools, env=env)

    log.step("Reinitializing Terraform after local platform reset...")
    init_platform(config, tools, env=env)
    return True


def _retry_if_logging(description: str, policy: RetryPolicy):
    def _predicate(exc: CommandExecutionError, attempt: int) -> bool:
        if "Error acquiring the state lock" in exc.stderr:
            log.error(
                f"{description} failed: another operator holds the Terraform state lock; "
                "`olf infra state status` shows who."
            )
            return False
        if attempt < policy.max_attempts:
            delay = policy.delay_for_attempt(attempt)
            log.warn(f"{description} failed on attempt {attempt}/{policy.max_attempts}; retrying in {delay:g}s...")
        else:
            log.error(f"{description} failed after {attempt} attempt(s).")
        return True

    return _predicate


# The kubeadm Corefile the foundation's CoreDNS starts with: the same as
# modules/access/in-cluster-resolution minus its `rewrite` and `template` blocks. Destroying that
# module removes the whole key, so a platform-only teardown, and a
# platform apply that drops spec.access, put this back.
_STOCK_COREFILE = """.:53 {
    errors
    health {
       lameduck 5s
    }
    ready
    kubernetes cluster.local in-addr.arpa ip6.arpa {
       pods insecure
       fallthrough in-addr.arpa ip6.arpa
       ttl 30
    }
    prometheus :9153
    forward . /etc/resolv.conf {
       max_concurrent 1000
    }
    cache 30 {
       disable success cluster.local
       disable denial cluster.local
    }
    loop
    reload
    loadbalance
}
"""


def restore_stock_corefile(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    log.step("Restoring the stock CoreDNS Corefile...")
    tools.kubectl.patch(
        "configmap",
        "coredns",
        json.dumps({"data": {"Corefile": _STOCK_COREFILE}}),
        namespace="kube-system",
        context=config.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
    )


def require_no_unowned_namespaces(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    """On the operator's own cluster, never import a namespace olf did not label: a later destroy would delete it."""
    labelled = set(
        kube_ops.managed_namespaces(
            tools.kubectl,
            profile_name=config.context.topology.profile_name,
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
        )
    )
    for namespace in config.context.owned_namespaces:
        if namespace not in labelled and kube_ops.namespace_exists(
            tools.kubectl,
            namespace,
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
            strict=True,
        ):
            raise DeploymentPreconditionError(
                f"namespace '{namespace}' already exists in cluster '{config.kube_context}' without olf's labels "
                "(openlakeforge.io/managed-by and openlakeforge.io/profile), so it is not olf's to adopt: "
                "olf would import it and a later destroy would delete it. Rename or remove it, or pick another "
                "profile name or stage."
            )


def require_published_platform_images(config: LocalDeploymentConfig) -> None:
    """Onprem has no `kind load`, so every image must come from a registry: refuse what olf would build."""
    if config.images.superset_build:
        raise DeploymentPreconditionError(
            "BUILD_SUPERSET_IMAGE builds Superset and loads it into kind, which an onprem cluster does not have; "
            "unset it to deploy the release-pinned image."
        )
    if config.images.platform_api_build:
        raise DeploymentPreconditionError(
            "BUILD_PLATFORM_API_IMAGE builds the platform API and loads it into kind, which an onprem cluster does "
            f"not have; unset it to deploy the catalog-pinned image, or set {PLATFORM_API_IMAGE_ENV} to one your "
            "cluster can pull."
        )


def wait_for_query_gateways(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    """Each stage's query gateway mounts the local CA the apply publishes last, so Terraform cannot wait for it."""
    if config.context.topology.query_engine is not QueryEngine.DUCKDB:
        return
    log.step("Waiting for the query gateways...")
    for stage in config.context.enabled_stages:
        tools.kubectl.rollout_status(
            "deployment/query-gateway",
            namespace=f"olf-{stage.value}-query",
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            timeout="300s",
            env=env,
        )


def platform_up(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    *,
    env: Mapping[str, str],
    github_app: GitHubApp | None = None,
) -> list[tuple[str, str]]:
    """Apply the static platform. `github_app` is the App `olf infra deploy` created before the foundation apply; it is
    written as the identity Secret once the shared namespace exists.

    Returns the stages' readers of the customer's S3 key, for the caller to wait on after the bootstraps."""
    platform_dir = config.paths.platform_terraform_dir

    # Before any call to the cluster: a store the deploy cannot use must not leave a half-applied platform, and the
    # NetworkPolicy canary below creates objects.
    store_credentials = None
    if config.context.topology.storage_endpoint is not None:
        store_credentials = external_store.require_credentials()
        external_store.require_buckets(config, store_credentials)
        external_store.egress_cidrs(config.context.topology.storage_endpoint)

    if config.context.has_foundation:
        require_foundation_state(config)
    try:
        tools.kubectl.require_context_reachable(config.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env)
    except KubeContextUnreachableError as exc:
        if not config.context.has_foundation:  # there is no kind cluster to probe, and no foundation phase to run
            raise DeploymentPreconditionError(
                f"{exc} (kubeconfig {config.paths.kubeconfig_path}); nothing was changed."
            ) from exc
        raise DeploymentPreconditionError(unreachable_context_message(config, tools, action="deploy", env=env)) from exc

    if not config.context.has_foundation:
        require_no_unowned_namespaces(config, tools, env=env)
        # foundation_up runs this on kind; onprem has none, and unenforced policies leave Trino open (ADR 0017).
        from olf.infra.deployment.local import network_canary

        require_storage_class(config, tools, kube_context=config.kube_context, env=env)
        network_canary.require_policy_enforcement(config, tools, env=env)

    superset_tag = None
    if config.context.has_foundation and config.platform_features.analytics_enabled:
        from olf.infra.deployment.local import images

        superset_tag = images.prepare_superset_image(config, tools, env=env)

    platform_api = platform_api_variables(config)  # os.environ, as plan reads it: `env` is only the subprocess overlay
    duckdb_query = duckdb_query_variables(config)
    query_gateway = query_gateway_variables(config)
    if not config.context.has_foundation:
        require_published_platform_images(config)
        for name, chosen, env_name in (
            ("DuckDB query", duckdb_query, DUCKDB_QUERY_IMAGE_ENV),
            ("query gateway", query_gateway, QUERY_GATEWAY_IMAGE_ENV),
        ):
            if config.context.topology.query_engine is QueryEngine.DUCKDB and not chosen:
                raise DeploymentPreconditionError(
                    f"No {name} image is published for this release yet; set {env_name} to one your cluster can pull."
                )
    else:
        from olf.infra.deployment.local import images

        if platform_api:
            images.prepare_platform_api_image(config, tools, platform_api["platform_api_image"], env=env)
        if duckdb_query:
            images.prepare_duckdb_query_image(config, tools, duckdb_query["duckdb_query_image"], env=env)
        if query_gateway:
            images.prepare_query_gateway_image(config, tools, query_gateway["query_gateway_image"], env=env)

    prepare_charts(config, tools, env=env)

    log.step("Initializing Terraform...")
    init_platform(config, tools, env=env)

    require_no_stage_removal(config, tools, kube_context=config.kube_context, env=env)
    require_no_shared_namespace_replacement(config, tools, kube_context=config.kube_context, env=env)
    require_no_bucket_rename(config, tools, env=env)
    require_no_postgres_major_change(config, tools, kube_context=config.kube_context, env=env)
    plan_storage_resize(config, tools, kube_context=config.kube_context, env=env)
    reset_drifted_platform_if_needed(config, tools, env=env)

    variables = platform_apply_variables(config) | platform_api
    if superset_tag:
        variables |= {
            "superset_image_repository": config.images.superset_repository,
            "superset_image_tag": superset_tag,
            "superset_image_pull_policy": "Never",
        }
    var_files = platform_var_files(config)

    namespace_resources = {
        _SHARED_NAMESPACE_RESOURCE_ADDR: config.context.shared_namespace,
        _LOG_COLLECTOR_NAMESPACE_RESOURCE_ADDR: LOG_COLLECTOR_NAMESPACE,
    } | {
        stage_namespace_resource_addr(stage.value): config.context.namespace_for(stage)
        for stage in config.context.enabled_stages
    }
    for resource_addr, namespace in namespace_resources.items():
        kube_ops.import_namespace_if_missing_in_state(
            tools.terraform,
            tools.kubectl,
            terraform_dir=platform_dir,
            resource_addr=resource_addr,
            namespace=namespace,
            var_files=var_files,
            variables=variables,
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
        )

    def _create_shared_namespace() -> None:
        # Targeted, so Terraform owns the namespace from the start: importing a hand-made one into a state that
        # holds nothing else fails, and the Secret has to exist before the Dex pod the full apply creates.
        log.step("Creating the shared namespace first, so the identity Secret exists before the issuer starts...")
        tools.terraform.apply(
            platform_dir,
            var_files=var_files,
            variables=variables,
            extra_args=[f"-target={_SHARED_NAMESPACE_RESOURCE_ADDR}"],
            env=env,
        )

    require_github_oauth_secret(
        config, tools, env=env, create_namespace=_create_shared_namespace, github_app=github_app
    )

    require_alert_receiver_secrets(config, tools, env=env, create_namespace=_create_shared_namespace)

    readers_to_wait_on: list[tuple[str, str]] = []
    if store_credentials is not None:
        # The pods that read the key start inside the apply, so its namespaces and Secrets come first.
        log.step("Creating the namespaces first, so the S3 store key exists before any pod reads it...")
        tools.terraform.apply(
            platform_dir,
            var_files=var_files,
            variables=variables,
            extra_args=[f"-target={addr}" for addr in namespace_resources],
            env=env,
        )
        readers_to_wait_on = external_store.write_secrets(config, tools, store_credentials, env=env)

    def _apply_once() -> None:
        for namespace in config.context.owned_namespaces:
            for release in tools.helm.list_unhealthy_releases(
                namespace=namespace, kube_context=config.kube_context, env=env
            ):
                if release == "openlakeforge-project":  # activation's release, not the platform's
                    continue
                log.step(f"Uninstalling stuck Helm release {namespace}/{release} before the apply...")
                tools.helm.uninstall(release, namespace=namespace, kube_context=config.kube_context, env=env)
        for prefix, namespace in ((prefix, config.context.shared_namespace) for prefix in _POLARIS_JOB_PREFIXES):
            kube_ops.cleanup_failed_jobs_by_prefix(
                tools.kubectl,
                prefix,
                namespace=namespace,
                context=config.kube_context,
                kubeconfig=config.paths.kubeconfig_path,
                env=env,
            )
        reimport_null_identity_instances(config, tools, var_files=var_files, variables=variables, env=env)
        tools.terraform.apply(platform_dir, var_files=var_files, variables=variables, env=env)

    grow_seaweedfs_volumes(config, tools, kube_context=config.kube_context, env=env)
    log.step("Applying Terraform local platform...")
    run_with_retry(
        _apply_once,
        policy=config.terraform.apply_retry,
        retry_if=_retry_if_logging("Terraform apply", config.terraform.apply_retry),
    )

    # Neither Helm nor Terraform waits on a Certificate's status, so a local CA
    # that cannot sign would otherwise surface only when the first route fails.
    # A quickstart (no spec.access) deploys no local CA at all.
    if config.context.topology.access is None:
        # Dropping spec.access destroys the in-cluster resolution module, which
        # deletes the whole Corefile key; CoreDNS would fail on its next reload.
        if config.context.has_foundation:  # onprem never owned the kube-system Corefile
            restore_stock_corefile(config, tools, env=env)
    else:
        log.step("Waiting for the local CA to issue its probe certificate...")
        tools.kubectl.wait(
            "certificate/local-ca-probe",
            for_condition="condition=Ready",
            namespace=config.context.shared_namespace,
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            timeout="180s",
            env=env,
        )
    wait_for_query_gateways(config, tools, env=env)

    # After the apply, which repairs a release a failed run left unhealthy, so a retry is not stopped at its wait.
    # The stages' Trino and Dagster also need Secrets the bootstraps write, so waiting for them here would stop a
    # rerun before the step that unblocks them. Polaris is waited on here: its bootstrap connects to the pod.
    stage_namespaces = {config.context.namespace_for(stage) for stage in config.context.enabled_stages}
    stage_readers = [reader for reader in readers_to_wait_on if reader[0] in stage_namespaces]
    shared_readers = [reader for reader in readers_to_wait_on if reader[0] not in stage_namespaces]
    external_store.wait_for_readers(config, tools, shared_readers, env=env)

    log.step("Static OpenLakeForge local platform is applied.")
    return stage_readers
