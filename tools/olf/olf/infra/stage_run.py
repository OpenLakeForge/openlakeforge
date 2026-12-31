"""What a command needs to work against one deployed stage: its configuration, kubectl and Terraform outputs.

`olf infra product run`, `maintenance run`, `storage report` and the e2e suite share it. It imports neither the
commands nor the suite.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from openlakeforge_core import LakehouseInventory, inventory_for

from olf.common import config, contract_state, log
from olf.common.deployment.context import LOG_COLLECTOR_NAMESPACE
from olf.common.project import ProjectSpec
from olf.common.terraform_state import backend_credentials
from olf.common.tooling.process import ProcessRunner, unsets_of
from olf.common.tooling.resolver import build_resolver
from olf.common.tooling.terraform import external_state_options
from olf.infra.deployment.cloud.cluster_name import aws_cluster_name
from olf.infra.k8s import _kubectl_adapter, _kubectl_executable

Environment = str
REMOTE_FOUNDATION_CLOUDS = ("scaleway", "ovhcloud")

KUBECTL_READ_RETRY_ATTEMPTS = 4
KUBECTL_READ_RETRY_DELAY_SECONDS = 2
TRANSIENT_KUBECTL_ERROR_MARKERS = (
    "tls handshake timeout",
    "i/o timeout",
    "connection reset by peer",
    "http2: client connection lost",
    "the server is currently unable to handle the request",
    "unable to connect to the server",
    "websocket: close 1006",
    "unable to upgrade connection",
)


class StageError(RuntimeError):
    pass


@dataclass(frozen=True)
class StageConfig:
    env: Environment
    namespace: str
    kube_context: str
    repo_root: Path
    distribution_root: Path
    foundation_terraform_dir: Path | None
    contract_terraform_dir: Path
    inventory: LakehouseInventory
    shared_namespace: str = ""
    aws_region: str | None = None
    dagster_local_port: int | None = None
    superset_local_port: int | None = None
    openmetadata_local_port: int | None = None
    seaweedfs_local_port: int | None = None
    # The contract environment `olf infra e2e run` and `olf infra product run` resolved; None reads `os.environ`.
    environ: Mapping[str, str] | None = None
    # The applied provider contracts when the run read them; the gates the contract can answer prefer them.
    provider_contracts: Mapping[str, Any] | None = None

    @property
    def spec(self) -> EnvSpec:
        return ENVIRONMENTS[self.env]

    @property
    def platform_namespace(self) -> str:
        """The namespace owning the shared platform services.

        Trino, Polaris, SeaweedFS, and OpenMetadata are deployed once per
        cluster (ADR 0011), while Dagster and Superset are stage-scoped and
        live in `namespace`. The cloud POC roots are still single-namespace,
        so an unset `shared_namespace` falls back to the stage namespace.
        """
        return self.shared_namespace or self.namespace

    @property
    def log_collector_namespace(self) -> str:
        """The namespace of the node log collector, apart from the shared one so that one can enforce baseline."""
        return LOG_COLLECTOR_NAMESPACE


def cfg_environ(cfg: StageConfig) -> Mapping[str, str]:
    """The environment `cfg` reads its settings from: its contract environment, else the process's."""
    return os.environ if cfg.environ is None else cfg.environ


def _terraform_executable(environ: Mapping[str, str] | None = None) -> str:
    """The resolved (possibly managed) terraform executable path. See
    `olf.infra.k8s._kubectl_executable`."""
    return str(build_resolver(environ=environ).resolve("terraform"))


def kubectl(
    cfg: StageConfig,
    args: list[str],
    *,
    capture: bool = False,
    retry_transient: bool = False,
    input_text: str | None = None,
) -> str:
    command = _kubectl_adapter(cfg.environ).argv(args, context=cfg.kube_context)
    if retry_transient:
        return _run_retry_transient_kubectl(command, capture=capture, input_text=input_text, env=cfg.environ)
    return _run(command, capture=capture, input_text=input_text, env=cfg.environ)


def _run(
    args: list[str], *, capture: bool = False, env: Mapping[str, str] | None = None, input_text: str | None = None
) -> str:
    # Uncaptured output still reaches the terminal: ProcessRunner tees it when streaming (which has no stdin).
    result = ProcessRunner().run(
        args,
        env=env,
        unset=unsets_of(env),
        input_text=input_text,
        check=False,
        stream_output=not capture and input_text is None,
    )
    if result.returncode != 0:
        detail = (result.stderr if capture else "") or ""
        raise StageError(f"{' '.join(args)} failed: {detail.strip()}")
    return result.stdout if capture else ""


def _run_retry(
    args: list[str],
    *,
    capture: bool = False,
    attempts: int = 3,
    delay: float = 2.0,
    env: Mapping[str, str] | None = None,
) -> str:
    last_error: StageError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return _run(args, capture=capture, env=env)
        except StageError as exc:
            last_error = exc
            if attempt == attempts:
                break
            time.sleep(delay)
    if last_error is None:
        raise StageError(f"{' '.join(args)} failed.")
    raise last_error


def _run_retry_transient_kubectl(
    args: list[str],
    *,
    capture: bool = False,
    attempts: int = KUBECTL_READ_RETRY_ATTEMPTS,
    delay: float = KUBECTL_READ_RETRY_DELAY_SECONDS,
    input_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    for attempt in range(1, attempts + 1):
        try:
            return _run(args, capture=capture, input_text=input_text, env=env)
        except StageError as exc:
            if attempt == attempts or not is_transient_kubectl_error(exc):
                raise
            log.warn(f"Transient Kubernetes API error (attempt {attempt}/{attempts}); retrying...")
            time.sleep(delay)
    raise StageError(f"{' '.join(args)} failed.")  # pragma: no cover


def is_transient_kubectl_error(error: Exception) -> bool:
    message = str(error).lower()
    return any(marker in message for marker in TRANSIENT_KUBECTL_ERROR_MARKERS)


def _terraform_output_args(
    terraform_dir: Path, *, mode: str, name: str, environ: Mapping[str, str] | None = None
) -> tuple[list[str], Mapping[str, str] | None]:
    """Build a `terraform output` argv/env pair for the AWS/Azure foundation
    reads in this module - the same external-state translation
    `Terraform._run`/`olf.common.contract_state.load_provider_contracts` apply, or an
    installed distribution's foundation state under `OLF_HOME` is never
    found (see `olf.common.tooling.terraform.external_state_options`).
    """
    source = os.environ if environ is None else environ
    overlay, state_path = external_state_options(terraform_dir, source, create=False)
    args = [_terraform_executable(environ), f"-chdir={terraform_dir}", "output"]
    if state_path is not None:
        args.append(f"-state={state_path}")
    args.extend([f"-{mode}", name])
    env = {**source, **overlay} if overlay else environ
    return args, env


def terraform_output(terraform_dir: Path | None, name: str, *, environ: Mapping[str, str] | None = None) -> str:
    if terraform_dir is None:
        raise StageError(f"cannot read Terraform output {name}: no Terraform directory configured.")
    args, env = _terraform_output_args(terraform_dir, mode="raw", name=name, environ=environ)
    return _run(args, capture=True, env=env).strip()


def terraform_output_json(terraform_dir: Path, name: str, *, environ: Mapping[str, str] | None = None) -> Any:
    args, env = _terraform_output_args(terraform_dir, mode="json", name=name, environ=environ)
    return json.loads(_run(args, capture=True, env=env))


def load_provider_contracts_or_raise(cfg: StageConfig) -> dict[str, Any]:
    if cfg.provider_contracts is not None:
        return cast("dict[str, Any]", cfg.provider_contracts)
    environ = cfg.environ
    if cfg.spec.kube_cloud in REMOTE_FOUNDATION_CLOUDS:
        # The contract root keeps its state in Object Storage: the backend reads the mapped S3 keys.
        environ = {**cfg_environ(cfg), **backend_credentials(cfg.spec.kube_cloud, cfg_environ(cfg))}
    provider_contracts = contract_state.load_provider_contracts(str(cfg.contract_terraform_dir), environ=environ)
    if provider_contracts is None:
        raise StageError(f"could not load provider_contracts from {cfg.contract_terraform_dir}")
    return provider_contracts


def aws_stack_region(cfg: StageConfig) -> str:
    if cfg.foundation_terraform_dir is not None:
        return terraform_output(cfg.foundation_terraform_dir, "aws_region", environ=cfg.environ)
    if cfg.aws_region:
        return cfg.aws_region
    if region := cfg_environ(cfg).get("AWS_REGION"):
        return region
    raise StageError("AWS e2e requires a stack region from Terraform output or AWS_REGION.")


def _local_context(environ: Mapping[str, str], _state: Path | None) -> str:
    return f"kind-{config.env('CLUSTER_NAME', 'openlakeforge-local', environ=environ)}"


def _azure_context(environ: Mapping[str, str], _state: Path | None) -> str:
    return config.env("AZURE_CLUSTER_NAME", "aks-openlakeforge-poc", environ=environ)


def _aws_context(environ: Mapping[str, str], state: Path | None) -> str:
    return aws_cluster_name(environ, state)


def _foundation_context(environ: Mapping[str, str], _state: Path | None) -> str:
    # Scaleway's <cluster name>-<cluster UUID> and OVHcloud's kubeconfig context exist only in the foundation's
    # outputs; `prepare_config` reads them from there.
    return environ.get("KUBE_CONTEXT", "")


def _onprem_context(_environ: Mapping[str, str], _state: Path | None) -> str:
    # The profile's `spec.provider.cluster.context` is the only source; never a `kind-` name.
    return ""


@dataclass(frozen=True)
class EnvSpec:
    """One environment: where its Terraform roots live, and which e2e gates its stack can answer."""

    name: str
    foundation: str
    contract: str
    default_context: Callable[[Mapping[str, str], Path | None], str]
    # The cloud whose CLI fetches cluster credentials into the kubeconfig; None for a local cluster.
    kube_cloud: Literal["azure", "aws", "scaleway", "ovhcloud"] | None = None
    # A kube context that already answers is used as is, without fetching credentials.
    reuse_ready_context: bool = False
    # The stack runs SeaweedFS behind a port-forward; otherwise the ops bucket is the cloud's own object store.
    seaweedfs: bool = True
    aws_region: bool = False
    # Smoke runs first on a full suite, behind the AWS contract and Glue preflight.
    smoke_preflight: bool = False
    # Kind-cluster drills: restarts, certificates, break-glass, alerts, logs, metrics, secrets, screenshots.
    kind_drills: bool = False
    # The stack deploys NetworkPolicies, so network flows and service-account RBAC are asserted.
    network_policy: bool = False
    # Expected to publish routes and a perimeter when no contract was read to say so.
    ingress: bool = False
    # A node collector archives pod logs in the v2 layout; otherwise the polling CronJob writes the k8s layout.
    node_log_collector: bool = False
    # A managed cloud's ops services (collector, metrics, alerts): the assertions that need only kubectl and the
    # contract run. The kind drills stay closed, and those that read through SeaweedFS's port-forward need it.
    ops_services: bool = False
    # The local platform root deploys the demo seed, the governance reconciler CronJob and what the stage isolation
    # probe reads: a Trino, a Dagster and storage Secrets per stage.
    local_stack: bool = False


ENVIRONMENTS: dict[str, EnvSpec] = {
    spec.name: spec
    for spec in (
        EnvSpec(
            "local",
            "infra/terraform/foundations/local-kind",
            "infra/terraform/environments/local",
            _local_context,
            reuse_ready_context=True,
            kind_drills=True,
            network_policy=True,
            ingress=True,
            node_log_collector=True,
            local_stack=True,
        ),
        # The local platform root on the operator's own cluster: no foundation, no kind, no ingress (spec.access is
        # refused). The root's NetworkPolicies, node log collector, demo seed and reconciler are the local ones.
        EnvSpec(
            "onprem",
            "infra/terraform/foundations/none",
            "infra/terraform/environments/local",
            _onprem_context,
            reuse_ready_context=True,
            network_policy=True,
            node_log_collector=True,
            local_stack=True,
        ),
        EnvSpec(
            "azure",
            "infra/terraform/foundations/azure-aks",
            "infra/terraform/environments/azure-poc",
            _azure_context,
            kube_cloud="azure",
        ),
        EnvSpec(
            "aws",
            "infra/terraform/foundations/aws-eks",
            "infra/terraform/environments/aws-poc",
            _aws_context,
            kube_cloud="aws",
            seaweedfs=False,
            aws_region=True,
            smoke_preflight=True,
        ),
        EnvSpec(
            "scaleway",
            "infra/terraform/foundations/scaleway-kapsule",
            "infra/terraform/environments/s3-cloud",
            _foundation_context,
            kube_cloud="scaleway",
            seaweedfs=False,
            node_log_collector=True,
            ops_services=True,
            network_policy=True,
        ),
        EnvSpec(
            "ovhcloud",
            "infra/terraform/foundations/ovhcloud-mks",
            "infra/terraform/environments/s3-cloud",
            _foundation_context,
            kube_cloud="ovhcloud",
            seaweedfs=False,
            node_log_collector=True,
            ops_services=True,
            network_policy=True,
        ),
    )
}


def prepare_config(
    env: Environment,
    *,
    namespace: str,
    kube_context: str,
    shared_namespace: str = "",
    repo_root: Path | None,
    distribution_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> StageConfig:
    """`repo_root` (descriptor discovery, Superset report dirs) and
    `distribution_root` (foundation/contract Terraform roots) are distinct:
    an installed distribution's writable project root defaults to the
    bundled demo, while its Terraform roots live in the read-only payload
    extracted under `OLF_HOME` - they only coincide in source-mode
    checkouts, where `distribution_root` defaults to `repo_root`.
    """
    source = os.environ if environ is None else environ
    legacy_project_root = source.get("OPENLAKEFORGE_REPO_ROOT", ".")
    default_project_root = Path(source.get("OPENLAKEFORGE_PROJECT_ROOT", legacy_project_root))
    default_distribution_root = Path(source.get("OLF_DISTRIBUTION_ROOT", default_project_root))
    project = ProjectSpec(
        root=repo_root or default_project_root,
        distribution_root=distribution_root or repo_root or default_distribution_root,
    )
    root = project.root
    dist_root = project.distribution_root
    inventory = inventory_for(root)
    spec = ENVIRONMENTS.get(env)
    if spec is None:
        raise StageError(f"unsupported e2e environment: {env}")
    kube_context = kube_context or source.get("KUBE_CONTEXT", spec.default_context(source, None))
    if not kube_context and spec.name == "onprem":
        raise StageError("onprem e2e needs the profile's spec.provider.cluster.context; run it with -f <profile>.")
    if not kube_context and spec.kube_cloud in REMOTE_FOUNDATION_CLOUDS:
        kube_context = terraform_output(
            dist_root / spec.foundation, "kube_context", environ=_foundation_environ(spec.kube_cloud, source)
        )
    return StageConfig(
        env=env,
        namespace=namespace,
        shared_namespace=shared_namespace,
        kube_context=kube_context,
        repo_root=root,
        distribution_root=dist_root,
        foundation_terraform_dir=dist_root / spec.foundation,
        contract_terraform_dir=contract_state.contract_terraform_dir(source, dist_root / spec.contract),
        inventory=inventory,
        environ=environ,
        aws_region=source.get("AWS_REGION") if spec.aws_region else None,
        dagster_local_port=int(source.get("DAGSTER_LOCAL_PORT", "13000")),
        superset_local_port=int(source.get("SUPERSET_LOCAL_PORT", "18088")),
        openmetadata_local_port=int(source.get("OPENMETADATA_LOCAL_PORT", "18585")),
        seaweedfs_local_port=int(source.get("SEAWEEDFS_LOCAL_PORT", "19000")) if spec.seaweedfs else None,
    )


def _foundation_environ(provider: str, environ: Mapping[str, str]) -> dict[str, str]:
    """The foundation is in remote state: reading it needs the state bucket's keys too."""
    return {**environ, **backend_credentials(provider, environ)}


def prepare_kube_context(cfg: StageConfig, kubeconfig: Path) -> None:
    if cfg.spec.reuse_ready_context and kube_context_is_ready(cfg.kube_context, environ=cfg.environ):
        return

    if cfg.spec.kube_cloud == "azure":
        if cfg.foundation_terraform_dir is None:
            raise StageError("Azure e2e requires a foundation Terraform directory.")
        resource_group = terraform_output(cfg.foundation_terraform_dir, "resource_group_name", environ=cfg.environ)
        cluster_name = terraform_output(cfg.foundation_terraform_dir, "cluster_name", environ=cfg.environ)
        from olf.infra.tooling.azure import AzureSdk

        AzureSdk().aks_get_credentials(
            cluster_name,
            resource_group=resource_group,
            kubeconfig_path=kubeconfig,
            overwrite=True,
            env=cfg.environ,
        )
    elif cfg.spec.kube_cloud == "aws":
        if cfg.foundation_terraform_dir is None:
            raise StageError("AWS e2e requires a foundation Terraform directory.")
        region = terraform_output(cfg.foundation_terraform_dir, "aws_region", environ=cfg.environ)
        cluster_name = terraform_output(cfg.foundation_terraform_dir, "cluster_name", environ=cfg.environ)
        from olf.infra.tooling.aws import AwsSdk

        AwsSdk().eks_update_kubeconfig(
            cluster_name, region=region, kubeconfig_path=kubeconfig, alias=cfg.kube_context, env=cfg.environ
        )
    elif cfg.spec.kube_cloud == "scaleway":
        if cfg.foundation_terraform_dir is None:
            raise StageError("Scaleway e2e requires a foundation Terraform directory.")
        from olf.common.tooling.toolkit import Toolkit
        from olf.infra.deployment.cloud.backend import FoundationFacts
        from olf.infra.deployment.cloud.scaleway import ScalewayBackend

        environ = _foundation_environ("scaleway", cfg_environ(cfg))
        foundation = cfg.foundation_terraform_dir
        foundation_context = terraform_output(foundation, "kube_context", environ=environ)
        # The backend writes the kubeconfig from the API: the facts name the cluster and its region.
        ScalewayBackend(environ).update_kubeconfig(
            Toolkit.default(),
            FoundationFacts(
                cluster_name=terraform_output(foundation, "cluster_name", environ=environ),
                kube_context=foundation_context,
                project_code_repository="",
                scaleway_region=terraform_output_json(foundation, "foundation_contract", environ=environ)["region"],
            ),
            kubeconfig_path=kubeconfig,
            env=environ,
        )
        _select_context(kubeconfig, foundation_context, cfg.kube_context)
    elif cfg.spec.kube_cloud == "ovhcloud":
        if cfg.foundation_terraform_dir is None:
            raise StageError("OVHcloud e2e requires a foundation Terraform directory.")
        from olf.common.tooling.toolkit import Toolkit
        from olf.infra.deployment.cloud.ovhcloud import OvhcloudBackend

        environ = _foundation_environ("ovhcloud", cfg_environ(cfg))
        tools, backend = Toolkit.default(), OvhcloudBackend(environ)
        # The foundation publishes the kubeconfig as a sensitive output; the backend writes it, mode 0600.
        facts = backend.resolve_foundation_facts(
            tools, foundation_terraform_dir=cfg.foundation_terraform_dir, env=environ
        )
        backend.update_kubeconfig(tools, facts, kubeconfig_path=kubeconfig, env=environ)
        _select_context(kubeconfig, facts.kube_context, cfg.kube_context)
    _run_retry(
        [_kubectl_executable(cfg.environ), "cluster-info", "--context", cfg.kube_context],
        capture=True,
        attempts=6,
        delay=5,
        env=cfg.environ,
    )


def _select_context(kubeconfig: Path, foundation_context: str, wanted: str) -> None:
    if wanted == foundation_context:
        return
    # The foundation's name only located the cluster; the run selects its own.
    import yaml

    document = yaml.safe_load(kubeconfig.read_text(encoding="utf-8"))
    for context in document["contexts"]:
        if context["name"] == foundation_context:
            context["name"] = wanted
    document["current-context"] = wanted
    # Rewritten in place: the file keeps the 0600 the backend created it with.
    kubeconfig.write_text(yaml.safe_dump(document), encoding="utf-8")


def configure_kubeconfig(cfg: StageConfig) -> Path:
    source = os.environ if cfg.environ is None else cfg.environ
    provider_override = source.get(f"{cfg.env.upper()}_KUBECONFIG_PATH")
    # These clouds' kubeconfig is written whole, so it never goes into a file the operator selected with KUBECONFIG.
    configured_path = (
        provider_override
        if cfg.spec.kube_cloud in REMOTE_FOUNDATION_CLOUDS
        else source.get("KUBECONFIG") or provider_override
    )
    kubeconfig = (
        Path(configured_path).expanduser()
        if configured_path
        else cfg.repo_root / ".tmp/kubeconfigs" / f"{cfg.env}.yaml"
    )
    kubeconfig = kubeconfig.resolve()
    kubeconfig.parent.mkdir(parents=True, exist_ok=True)
    return kubeconfig


def kube_context_is_ready(kube_context: str, *, environ: Mapping[str, str] | None = None) -> bool:
    try:
        _run([_kubectl_executable(environ), "cluster-info", "--context", kube_context], capture=True, env=environ)
    except StageError:
        return False
    return True
