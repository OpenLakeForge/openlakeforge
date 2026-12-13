"""Local kind cluster foundation lifecycle.

Terraform remains the owner
of the kind cluster (`terraform_data.kind_cluster` in
`infra/terraform/foundations/local-kind`) - this module only orchestrates
Terraform/kind/kubectl calls, it never creates or deletes the cluster
directly.
"""

from __future__ import annotations

import base64
import socket
from collections.abc import Mapping

from cryptography import x509
from cryptography.x509.oid import NameOID

from olf.common import log
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError, ExecutableNotFoundError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.tooling.kubectl import KubeContextUnreachableError
from olf.common.tooling.retry import RetryPolicy, run_with_retry
from olf.common.tooling.toolkit import Toolkit
from olf.infra.access import LOCAL_CA_ISSUER
from olf.infra.deployment import kube_ops


def foundation_apply_variables(config: LocalDeploymentConfig, tools: Toolkit) -> dict[str, str]:
    """`kind_executable_path`/`kubectl_executable_path` route the foundation
    Terraform root's `local-exec` provisioner (`infra/terraform/foundations/
    local-kind/main.tf`) through the same resolver every other `olf`-invoked
    tool uses, instead of it invoking bare `kind`/`kubectl` from whatever
    happens to be on PATH when Terraform runs - which, under the managed
    toolchain, is not the same binary this `Toolkit` resolved.
    """
    return {
        "cluster_name": config.cluster.name,
        "cluster_config_path": str(config.cluster.config_path),
        "kubeconfig_path": str(config.paths.kubeconfig_path),
        "kind_wait_timeout": config.cluster.wait_timeout,
        "reset_existing_cluster": "true" if config.cluster.reset_existing else "false",
        "kind_executable_path": str(tools.resolver.resolve("kind")),
        "kubectl_executable_path": str(tools.resolver.resolve("kubectl")),
    }


def foundation_destroy_variables(config: LocalDeploymentConfig, tools: Toolkit) -> dict[str, str]:
    return {
        "cluster_name": config.cluster.name,
        "cluster_config_path": str(config.cluster.config_path),
        "kubeconfig_path": str(config.paths.kubeconfig_path),
        "kind_executable_path": str(tools.resolver.resolve("kind")),
    }


def discard_state_of_missing_cluster(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> bool:
    """Delete the foundation and platform state when the cluster they record is gone.

    A `kind delete cluster` or Docker reset outside olf leaves state that only
    describes resources that no longer exist; applying it updates the cluster
    in place instead of recreating it, and destroying it needs the cluster
    to exist. Returns whether anything was removed.
    """
    paths = config.paths
    # get_clusters raises when kind or Docker cannot answer: only a successful listing proves absence.
    if not paths.foundation_state_path.is_file() or config.cluster.name in tools.kind.get_clusters(env=env):
        return False
    removed = [
        file
        for state in (paths.foundation_state_path, paths.platform_state_path)
        for file in sorted(state.parent.glob(f"{state.name}*"))
    ]
    for file in removed:
        file.unlink()
    log.warn(
        f"kind cluster '{config.cluster.name}' is not running, so the Terraform state that recorded it is stale. "
        f"Removed: {', '.join(map(str, removed))}"
    )
    return True


def foundation_up(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    foundation_dir = config.paths.foundation_terraform_dir
    config.context.prepare_directories()

    _require_docker_reachable(tools, env=env)
    _require_ingress_preconditions(config, tools, env=env)

    if discard_state_of_missing_cluster(config, tools, env=env):
        log.step(f"Recreating kind cluster '{config.cluster.name}'.")

    log.step("Initializing Terraform local kind foundation...")
    tools.terraform.init(foundation_dir, env=env)

    log.step("Applying Terraform local kind foundation...")
    tools.terraform.apply(foundation_dir, variables=foundation_apply_variables(config, tools), env=env)

    tools.kind.export_kubeconfig(config.cluster.name, kubeconfig_path=config.paths.kubeconfig_path, env=env)

    try:
        # The API server can answer before its RBAC caches sync (Forbidden), so poll: 3 s x 21 tries ~ 60 s.
        run_with_retry(
            lambda: tools.kubectl.require_context_reachable(
                config.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env
            ),
            policy=RetryPolicy(max_attempts=21, delay_seconds=3.0),
            retry_on=(KubeContextUnreachableError,),
            description="Kubernetes reachability check",
        )
    except KubeContextUnreachableError as exc:
        raise DeploymentPreconditionError(
            f"Kubernetes context '{config.kube_context}' is not reachable after applying the foundation: {exc}"
        ) from exc

    enable_kubelet_serving_certificates(config, tools, env=env)

    log.step(f"Local foundation is ready. Kubernetes context: {config.kube_context}")


_KUBELET_CONFIG = "/var/lib/kubelet/config.yaml"
_SERVING_CERTIFICATE = "/var/lib/kubelet/pki/kubelet-server-current.pem"
# Appended, not set in the kind config: a changed kind config replaces the cluster and its data. A kubelet that
# does not hold its CA-signed certificate yet is restarted, so it files a fresh CSR, on this deploy or a retry.
_ENABLE_SERVING_CERTIFICATE = (
    f"{{ grep -qx 'serverTLSBootstrap: true' {_KUBELET_CONFIG}"
    f" || echo 'serverTLSBootstrap: true' >> {_KUBELET_CONFIG}; }}"
    f" && {{ test -e {_SERVING_CERTIFICATE} || systemctl restart kubelet; }}"
)
_KUBELET_SERVING_SIGNER = "kubernetes.io/kubelet-serving"
_CSR_COLUMNS = (
    "jsonpath={range .items[*]}{.metadata.name} {.spec.signerName} {.spec.username} {.spec.request} "
    '{.status.conditions[*].type}{"\\n"}{end}'
)
_NODE_ADDRESSES = 'jsonpath={range .items[*]}{.metadata.name} {.status.addresses[*].address}{"\\n"}{end}'


class _ServingCertificatePending(Exception):
    pass


def _names_requested(request: str, user: str) -> set[str] | None:
    """The DNS and IP names a kubelet-serving CSR asks for; None when its subject is not `user` or it asks for more."""
    csr = x509.load_pem_x509_csr(base64.b64decode(request))
    if [a.value for a in csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)] != [user]:
        return None
    try:
        names = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return set()
    if not all(isinstance(name, x509.DNSName | x509.IPAddress) for name in names):
        return None
    return {str(name.value) for name in names}


def enable_kubelet_serving_certificates(
    config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
) -> None:
    """Have every kind kubelet serve a certificate signed by the cluster CA, so Prometheus verifies it (ADR 0024 D12).

    A kubelet with `serverTLSBootstrap` asks for its serving certificate with a CSR that nothing approves on kind.
    This approves a pending kubelet-serving CSR only when it comes from a node of this cluster, names that node as
    its subject and asks only for that node's own addresses (the signer does not check them). It runs on every
    deploy, which also covers the kubelet's renewal, and waits until every node holds its certificate.
    """
    nodes = tools.kind.get_nodes(config.cluster.name, env=env)
    for node in nodes:
        tools.docker.exec_(node, ["sh", "-c", _ENABLE_SERVING_CERTIFICATE], env=env)
    kubeconfig = config.paths.kubeconfig_path
    listed = tools.kubectl.get(
        "nodes", output=_NODE_ADDRESSES, context=config.kube_context, kubeconfig=kubeconfig, env=env
    )
    addresses = {name: set(rest) for name, *rest in (line.split() for line in listed.stdout.splitlines())}

    def approve_pending() -> None:
        csrs = tools.kubectl.get(
            "csr", output=_CSR_COLUMNS, context=config.kube_context, kubeconfig=kubeconfig, env=env
        )
        for line in csrs.stdout.splitlines():
            name, signer, user, request, *conditions = line.split()
            node = user.removeprefix("system:node:")
            if signer != _KUBELET_SERVING_SIGNER or node not in nodes or conditions:
                continue
            requested = _names_requested(request, user)
            if requested is not None and requested <= addresses.get(node, set()):
                tools.kubectl.certificate_approve(name, context=config.kube_context, kubeconfig=kubeconfig, env=env)
        waiting = [
            node
            for node in nodes
            if tools.docker.exec_(node, ["test", "-e", _SERVING_CERTIFICATE], env=env, check=False).returncode != 0
        ]
        if waiting:
            raise _ServingCertificatePending(f"no CA-signed kubelet serving certificate yet on {', '.join(waiting)}")

    # A restarted kubelet files its CSR within seconds: 3 s x 20 tries ~ 60 s.
    try:
        run_with_retry(
            approve_pending,
            policy=RetryPolicy(max_attempts=20, delay_seconds=3.0),
            retry_on=(_ServingCertificatePending,),
            description="Kubelet serving certificate approval",
        )
    except _ServingCertificatePending as exc:
        raise DeploymentPreconditionError(f"{exc}: Prometheus cannot verify those kubelets") from exc


def _require_docker_reachable(tools: Toolkit, *, env: Mapping[str, str]) -> None:
    """Fail with an actionable message before Terraform's local-exec
    provisioner (`infra/terraform/foundations/local-kind/main.tf`) hits its
    own generic "Docker daemon is not running or not accessible" check - the
    actual cause was a stale Docker Desktop socket surviving under a
    scoped, context-less DOCKER_CONFIG on a Colima-only host.
    """
    try:
        tools.docker.version(env=env)
    except (CommandExecutionError, ExecutableNotFoundError) as exc:
        endpoint = env.get("DOCKER_HOST", "the default Docker context (no DOCKER_HOST was resolved)")
        raise DeploymentPreconditionError(
            f"Docker is not reachable at {endpoint}: {exc}\n"
            "Compare this against 'docker context show' on this host, or set DOCKER_HOST "
            "explicitly to override endpoint resolution."
        ) from exc


def _require_ingress_preconditions(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    """Fail before kind runs on what the ingress needs (ADR 0013).

    The profile already validated `base_domain`'s syntax. The issuer is checked
    by the platform root's variable validation too, but only after a cluster
    exists; and a taken host port surfaces as an opaque docker error from deep
    inside kind's create.
    """
    access = config.context.topology.access
    tls = access.tls if access is not None else LOCAL_CA_ISSUER
    if tls not in (LOCAL_CA_ISSUER, "none", "external"):
        raise DeploymentPreconditionError(
            f"spec.access.tls is {tls!r}, but the local provider implements {LOCAL_CA_ISSUER!r}, "
            "'none' (plain HTTP on *.localhost) and 'external' (HTTPS terminated by your own proxy)."
        )
    # Every local profile: kind-cluster.yaml maps 80/443 whether or not spec.access
    # is declared. Make this depend on access once the mappings do.
    busy = [port for port in (80, 443) if _listening(port)]
    if busy and config.cluster.name not in tools.kind.get_clusters(env=env):
        ports = " and ".join(f"127.0.0.1:{port}" for port in busy)
        raise DeploymentPreconditionError(
            f"{ports} already in use; the local ingress publishes host ports 80 and 443 through kind. "
            f"Stop whatever listens there ('lsof -nP -iTCP:{busy[0]} -sTCP:LISTEN' shows it), then re-run."
        )


def _listening(port: int) -> bool:
    # A connect, not a bind: binding below 1024 needs root, which kind's
    # docker has and olf does not.
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def foundation_down(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    *,
    env: Mapping[str, str],
    force: bool = False,
) -> None:
    foundation_dir = config.paths.foundation_terraform_dir

    log.step("Initializing Terraform local kind foundation...")
    tools.terraform.init(foundation_dir, env=env)

    state_result = tools.terraform.state_show(foundation_dir, "terraform_data.kind_cluster", env=env, check=False)
    cluster_exists = config.cluster.name in tools.kind.get_clusters(env=env)

    if not state_result.ok:
        if cluster_exists:
            raise DeploymentPreconditionError(
                f"kind cluster '{config.cluster.name}' exists, but the local foundation Terraform state "
                "does not own it. Run 'olf infra deploy --provider local --phase foundation' first to adopt the "
                "existing cluster into the foundation state."
            )
        log.step(f"No local foundation state or kind cluster exists for '{config.cluster.name}'.")
        return

    if not force and cluster_exists:
        # Every namespace the deployment owns, not just the selected stage's:
        # the shared namespace holds PostgreSQL and its PVC, so a partially
        # torn-down platform would otherwise let this delete the cluster and
        # the metadata with it. Unioned with what the cluster still has
        # labelled as ours, because a stage disabled in the profile keeps its
        # namespace and its workloads while dropping out of the topology --
        # the same discovery teardown does, for the same namespaces.
        owned = [
            namespace
            for namespace in config.context.owned_namespaces
            if kube_ops.namespace_exists(
                tools.kubectl,
                namespace,
                context=config.kube_context,
                kubeconfig=config.paths.kubeconfig_path,
                env=env,
                # Unbounded on purpose: a timeout must not read as "cluster gone".
                request_timeout=None,
            )
        ]
        discovered = kube_ops.managed_namespaces(
            tools.kubectl,
            profile_name=config.context.topology.profile_name,
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
        )
        remaining = list(dict.fromkeys((*owned, *discovered)))
        if remaining:
            raise DeploymentPreconditionError(
                f"namespace(s) {', '.join(remaining)} still exist on '{config.kube_context}'. Run "
                "'olf infra destroy --provider local --phase platform' before destroying the local foundation. "
                "Pass --force only if you intentionally want to delete the cluster with platform resources "
                "still present."
            )

    log.step("Destroying Terraform local kind foundation...")
    tools.terraform.destroy(foundation_dir, variables=foundation_destroy_variables(config, tools), env=env)
    log.step("Local foundation is destroyed.")
