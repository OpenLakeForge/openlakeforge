"""Shared E2E configuration, error type, and process/kubectl primitives.

Every other `olf.infra.e2e` submodule depends on this one; it has no dependency on
any of them, so it stays a true leaf and keeps the package's import graph
acyclic.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from openlakeforge_core import LakehouseInventory

from olf.common import config, contract_state, log
from olf.common.deployment.context import LOG_COLLECTOR_NAMESPACE
from olf.common.terraform_state import backend_credentials
from olf.common.tooling.process import ProcessRunner, unsets_of
from olf.common.tooling.resolver import build_resolver
from olf.common.tooling.terraform import external_state_options
from olf.infra import access
from olf.infra.deployment.cloud.cluster_name import aws_cluster_name
from olf.infra.k8s import _kubectl_adapter

Environment = str
Suite = Literal["full", "smoke"]
Layer = Literal["governance", "analytics"]
Checks = Literal["core", "all"]
# One part of the full suite. Any group can run without the others: they share only the product pipelines.
Group = Literal[
    "data",
    "access",
    "recovery",
    "governance",
    "analytics",
    "observability",
    "logs",
    "query",
    "isolation",
    "measurements",
]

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


class E2EError(RuntimeError):
    pass


@dataclass(frozen=True)
class E2EConfig:
    env: Environment
    suite: Suite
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
    # The DeploymentContext `olf infra e2e run` resolved; the rotation drill re-applies the platform from it.
    deployment: Any = None
    # The Deployment Profile `-f` named; None where the project root's openlakeforge.yaml is the one.
    profile_file: Path | None = None
    # "core" skips the slow drills (FullAssertion.tier == "drill"); "all" runs them.
    checks: Checks = "all"
    # The groups of the full suite to run; empty runs every one.
    groups: tuple[Group, ...] = ()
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


def cfg_environ(cfg: E2EConfig) -> Mapping[str, str]:
    """The environment `cfg` reads its settings from: its contract environment, else the process's."""
    return os.environ if cfg.environ is None else cfg.environ


@contextlib.contextmanager
def user_trust_environment(route: access.Route) -> Iterator[None]:
    """Sets what a user would set to point the olf CLI at a private CA (docs/reference/cli.md); used only where
    e2e drives the CLI's documented env contract."""
    wanted = {name: route.proxies["no_proxy"] for name in ("NO_PROXY", "no_proxy") if "no_proxy" in route.proxies}
    if isinstance(route.verify, str):
        wanted["REQUESTS_CA_BUNDLE"] = route.verify
    previous = {name: os.environ.get(name) for name in wanted}
    os.environ.update(wanted)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _terraform_executable(environ: Mapping[str, str] | None = None) -> str:
    """The resolved (possibly managed) terraform executable path. See
    `olf.infra.k8s._kubectl_executable`."""
    return str(build_resolver(environ=environ).resolve("terraform"))


def kubectl(
    cfg: E2EConfig,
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
        raise E2EError(f"{' '.join(args)} failed: {detail.strip()}")
    return result.stdout if capture else ""


def _run_retry(
    args: list[str],
    *,
    capture: bool = False,
    attempts: int = 3,
    delay: float = 2.0,
    env: Mapping[str, str] | None = None,
) -> str:
    last_error: E2EError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return _run(args, capture=capture, env=env)
        except E2EError as exc:
            last_error = exc
            if attempt == attempts:
                break
            time.sleep(delay)
    if last_error is None:
        raise E2EError(f"{' '.join(args)} failed.")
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
        except E2EError as exc:
            if attempt == attempts or not is_transient_kubectl_error(exc):
                raise
            log.warn(f"Transient Kubernetes API error (attempt {attempt}/{attempts}); retrying...")
            time.sleep(delay)
    raise E2EError(f"{' '.join(args)} failed.")  # pragma: no cover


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
        raise E2EError(f"cannot read Terraform output {name}: no Terraform directory configured.")
    args, env = _terraform_output_args(terraform_dir, mode="raw", name=name, environ=environ)
    return _run(args, capture=True, env=env).strip()


def terraform_output_json(terraform_dir: Path, name: str, *, environ: Mapping[str, str] | None = None) -> Any:
    args, env = _terraform_output_args(terraform_dir, mode="json", name=name, environ=environ)
    return json.loads(_run(args, capture=True, env=env))


def load_provider_contracts_or_raise(cfg: E2EConfig) -> dict[str, Any]:
    if cfg.provider_contracts is not None:
        return cast("dict[str, Any]", cfg.provider_contracts)
    environ = cfg.environ
    if cfg.spec.kube_cloud in ("scaleway", "ovhcloud"):
        # The contract root keeps its state in Object Storage: the backend reads the mapped S3 keys.
        environ = {**cfg_environ(cfg), **backend_credentials(cfg.spec.kube_cloud, cfg_environ(cfg))}
    provider_contracts = contract_state.load_provider_contracts(str(cfg.contract_terraform_dir), environ=environ)
    if provider_contracts is None:
        raise E2EError(f"could not load provider_contracts from {cfg.contract_terraform_dir}")
    return provider_contracts


def aws_stack_region(cfg: E2EConfig) -> str:
    if cfg.foundation_terraform_dir is not None:
        return terraform_output(cfg.foundation_terraform_dir, "aws_region", environ=cfg.environ)
    if cfg.aws_region:
        return cfg.aws_region
    if region := cfg_environ(cfg).get("AWS_REGION"):
        return region
    raise E2EError("AWS e2e requires a stack region from Terraform output or AWS_REGION.")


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
    """One e2e environment: where its Terraform roots live and which gates its stack can answer."""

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
    # A managed cloud's ops services (collector, metrics, alerts; #1627): the assertions that need only kubectl and the
    # contract run. The kind drills stay closed, and those that read through SeaweedFS's port-forward need it.
    ops_services: bool = False
    # The local platform root deploys the demo seed and the governance reconciler CronJob.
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
