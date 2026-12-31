"""Cloud (AWS/Azure) foundation Terraform lifecycle.

Terraform remains the
owner of the EKS/AKS cluster and registry - this module only orchestrates
Terraform/kubectl/aws-or-az calls through `CloudBackend`, mirroring
`olf.infra.deployment.local.foundation` for the local kind cluster.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from olf.common import log
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.profile import KUBERNETES_LATEST
from olf.common.tooling.kubectl import KubeContextUnreachableError
from olf.common.tooling.terraform import declares_remote_backend
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.address import release_public_address
from olf.infra.deployment.cloud.backend import CloudBackend, FoundationFacts, output_raw_or_empty
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.state import init_terraform, local_foundation_state_missing
from olf.infra.deployment.kube_ops import state_has_resource

_MINOR = re.compile(r"[0-9]+\.[0-9]+")


def kubernetes_upgrade(
    config: CloudDeploymentConfig, tools: Toolkit, backend: CloudBackend, *, env: Mapping[str, str]
) -> str | None:
    """Refuse a pinned minor below the running one; return `<running> -> <pinned>` for a higher one, else None.

    The running minor is the foundation's `kubernetes_version` output. It is unknown on a first deploy and for a
    foundation applied before the output existed, and then nothing is checked. The Terraform root is initialized.
    """
    pinned = config.context.topology.kubernetes_version
    if pinned == KUBERNETES_LATEST:
        return None
    running = output_raw_or_empty(tools, config.paths.foundation_terraform_dir, "kubernetes_version", env=env)
    if not _MINOR.fullmatch(running):
        return None
    if _minor_key(pinned) < _minor_key(running):
        raise DeploymentPreconditionError(
            f"spec.cluster.kubernetes_version {pinned!r} is below the running Kubernetes version {running!r}; "
            "a cluster cannot be downgraded. Pin the running version or a higher one"
        )
    return f"{running} -> {pinned}" if _minor_key(pinned) > _minor_key(running) else None


def _minor_key(version: str) -> tuple[int, int]:
    major, minor = version.split(".")
    return int(major), int(minor)


def foundation_up(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    backend: CloudBackend,
    *,
    environ: Mapping[str, str],
    env: Mapping[str, str],
) -> FoundationFacts:
    foundation_dir = config.paths.foundation_terraform_dir
    config.context.prepare_directories()

    log.step(f"Checking {backend.scope} foundation prerequisites...")
    backend.preflight(tools, env=env)

    # Before Terraform runs: a profile that cannot be applied is refused without touching any state.
    variables = backend.foundation_apply_variables(config, environ)

    log.step(f"Initializing Terraform {backend.scope} foundation...")
    init_terraform(config, tools, foundation_dir, env=env, create_bucket=True)
    backend.check_foundation_state(config, tools, environ=environ, env=env)

    if upgrade := kubernetes_upgrade(config, tools, backend, env=env):
        log.step(f"Kubernetes upgrade: {upgrade}")

    backend.adopt_untracked_foundation(config, tools, env=env)

    log.step(f"Applying Terraform {backend.scope} foundation...")
    try:
        tools.terraform.apply(foundation_dir, variables=variables, env=env)
    except CommandExecutionError:
        # A provider can give up on a cluster that exists but is not in state yet: adopt it and apply once more.
        if not backend.adopt_untracked_foundation(config, tools, env=env):
            raise
        tools.terraform.apply(foundation_dir, variables=variables, env=env)

    facts = backend.resolve_foundation_facts(tools, foundation_terraform_dir=foundation_dir, env=env)

    log.step(f"Fetching {backend.scope} kube credentials...")
    config.paths.kubeconfig_path.parent.mkdir(parents=True, exist_ok=True)
    backend.update_kubeconfig(tools, facts, kubeconfig_path=config.paths.kubeconfig_path, env=env)

    try:
        tools.kubectl.require_context_reachable(facts.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env)
    except KubeContextUnreachableError as exc:
        raise DeploymentPreconditionError(
            f"Kubernetes context '{facts.kube_context}' is not reachable after applying the foundation: {exc}"
        ) from exc

    backend.require_nodes_schedulable(config, tools, facts, env=env)

    log.step(f"{backend.scope.capitalize()} foundation is ready. Kubernetes context: {facts.kube_context}")
    return facts


def restore_foundation_outputs(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    backend: CloudBackend,
    *,
    environ: Mapping[str, str],
    env: Mapping[str, str],
) -> bool:
    """Bring back the root outputs that a destroy stopped partway has dropped; True while the cluster is in the state.

    Terraform removes every output from the state when a destroy fails, while the resources stay. A refresh-only
    apply recomputes them and changes no infrastructure. Destroy paths only: it writes the state.
    """
    foundation_dir = config.paths.foundation_terraform_dir
    log.step(f"Initializing Terraform {backend.scope} foundation...")
    init_terraform(config, tools, foundation_dir, env=env)

    if not state_has_resource(tools.terraform, foundation_dir, backend.foundation_state_resource_addr(), env=env):
        return False
    # Not `output -raw`: without any output, Terraform 1.11 exits 0 and prints a warning on stdout.
    try:
        if tools.terraform.output_json(foundation_dir, "cluster_name", env=env):
            return True
    except CommandExecutionError:
        pass

    log.step(f"An earlier {backend.scope} foundation destroy stopped partway. Refreshing the Terraform outputs...")
    tools.terraform.apply(
        foundation_dir,
        variables=backend.foundation_destroy_variables(config, environ),
        extra_args=("-refresh-only",),
        env=env,
    )
    # The refresh drops a cluster that the cloud already deleted.
    return state_has_resource(tools.terraform, foundation_dir, backend.foundation_state_resource_addr(), env=env)


def foundation_down(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    backend: CloudBackend,
    *,
    environ: Mapping[str, str],
    env: Mapping[str, str],
    force: bool = False,
) -> None:
    foundation_dir = config.paths.foundation_terraform_dir

    log.step(f"Initializing Terraform {backend.scope} foundation...")
    init_terraform(config, tools, foundation_dir, env=env)

    # Raises on a failed state read: only a cluster known to be absent may skip the namespace guard below.
    cluster_in_state = state_has_resource(
        tools.terraform, foundation_dir, backend.foundation_state_resource_addr(), env=env
    )
    # A cluster that left the state while other resources stayed (an earlier destroy stopped partway) still needs
    # the destroy for what is left.
    if not cluster_in_state and not tools.terraform.state_list(foundation_dir, env=env):
        log.step(f"No {backend.scope} foundation state exists.")
        return

    # Deliberately checked after (not before) state existence: the removed
    # teardown scripts never required a cloud login just to reach this
    # already-clean no-op, so a cleanup run against expired credentials must
    # not fail authentication before it can even see there's nothing to do.
    log.step(f"Checking {backend.scope} foundation prerequisites...")
    backend.preflight(tools, env=env)

    # Destroy removes whatever the state owns, a resource group included, whatever the profile says.
    backend.check_foundation_state(config, tools, environ=environ, env=env)

    if cluster_in_state and restore_foundation_outputs(config, tools, backend, environ=environ, env=env):
        _require_platform_gone(config, tools, backend, env=env, force=force)

    backend.before_foundation_destroy(config, env=env)

    log.step(f"Destroying Terraform {backend.scope} foundation...")
    tools.terraform.destroy(
        foundation_dir,
        variables=backend.foundation_destroy_variables(config, environ),
        env=env,
    )
    backend.after_foundation_destroy(config, env=env)
    log.step(f"{backend.scope.capitalize()} foundation is destroyed.")
    backend.report_foundation_leftovers(config, env=env)


def _require_platform_gone(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    backend: CloudBackend,
    *,
    env: Mapping[str, str],
    force: bool,
) -> None:
    foundation_dir = config.paths.foundation_terraform_dir
    facts = backend.resolve_foundation_facts(tools, foundation_terraform_dir=foundation_dir, env=env)

    if backend.cluster_reachable(tools, facts, env=env):
        config.paths.kubeconfig_path.parent.mkdir(parents=True, exist_ok=True)
        backend.update_kubeconfig(tools, facts, kubeconfig_path=config.paths.kubeconfig_path, env=env)

    # Independent of cluster_reachable(), which can fail while the cluster is still there. Fails closed: only
    # a NotFound namespace waives the guard, not a timeout, an auth error or an API allowlist.
    if not force:
        namespace_result = tools.kubectl.get(
            "namespace",
            name=config.namespace,
            context=facts.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
            check=False,
        )
        if namespace_result.ok:
            raise DeploymentPreconditionError(
                f"namespace '{config.namespace}' still exists on '{facts.kube_context}'. Run "
                f"'olf infra destroy --provider {backend.scope} --phase platform' before destroying the "
                f"{backend.scope} foundation. Pass --force only if you intentionally want to delete "
                "the foundation with platform resources still present."
            )
        detail = (namespace_result.stderr or namespace_result.stdout).strip()
        # Only the API server's own NotFound for this namespace counts; "not found" alone also
        # matches e.g. a missing exec credential helper ("executable kubelogin not found").
        if not ("Error from server (NotFound)" in detail and f'namespaces "{config.namespace}" not found' in detail):
            raise DeploymentPreconditionError(
                f"could not confirm that namespace '{config.namespace}' is gone from '{facts.kube_context}': "
                f"{detail or 'kubectl returned a non-zero status'}. Refusing to destroy the {backend.scope} "
                "foundation without knowing whether platform resources remain. Re-run with --force once you "
                "have confirmed the platform is removed."
            )
        # A deploy that stopped before the platform leaves only this behind.
        release_public_address(config, tools, facts, env=env)


def require_foundation_facts(
    config: CloudDeploymentConfig, tools: Toolkit, backend: CloudBackend, *, env: Mapping[str, str]
) -> FoundationFacts:
    """Resolve foundation facts for a phase that requires the foundation to already exist.

    The foundation state file must exist, and the resulting Kubernetes
    context must be reachable, before any platform-level Terraform or kubectl
    call runs. Used by every phase after foundation - platform, artifacts,
    teardown, status, forward.
    """
    if local_foundation_state_missing(config):
        raise DeploymentPreconditionError(
            f"{backend.scope} foundation Terraform state is missing: {config.paths.foundation_state_path}. "
            f"Run the foundation phase before applying the {backend.scope} platform."
        )

    # `terraform output` reads a remote state through the backend this init completes; a local one needs no init.
    # Not streamed: a command that prints JSON reaches this too.
    if declares_remote_backend(config.paths.foundation_terraform_dir):
        init_terraform(config, tools, config.paths.foundation_terraform_dir, env=env, stream_output=False)
    # Every later phase reads the platform contract with `terraform output`, which needs this machine's init too.
    if declares_remote_backend(config.paths.platform_terraform_dir):
        init_terraform(config, tools, config.paths.platform_terraform_dir, env=env, stream_output=False)
    facts = backend.resolve_foundation_facts(
        tools, foundation_terraform_dir=config.paths.foundation_terraform_dir, env=env
    )

    config.paths.kubeconfig_path.parent.mkdir(parents=True, exist_ok=True)
    backend.update_kubeconfig(tools, facts, kubeconfig_path=config.paths.kubeconfig_path, env=env)

    try:
        tools.kubectl.require_context_reachable(facts.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env)
    except KubeContextUnreachableError as exc:
        raise DeploymentPreconditionError(
            f"Kubernetes context '{facts.kube_context}' is not reachable. "
            f"Run the foundation phase before applying the {backend.scope} platform."
        ) from exc

    return facts
