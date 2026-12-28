"""Local platform teardown.

Destroys the Terraform-managed
platform (Helm releases, namespaces) while leaving the kind cluster running;
foundation teardown is a separate step (`olf.infra.deployment.local.foundation`).
"""

from __future__ import annotations

from collections.abc import Mapping

from olf.common import log
from olf.common.deployment.errors import DeploymentPreconditionError, ExecutableNotFoundError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment import kube_ops
from olf.infra.deployment.local import foundation
from olf.infra.deployment.local.platform import (
    init_platform,
    platform_destroy_variables,
    platform_var_files,
    restore_stock_corefile,
)
from olf.infra.deployment.local.reachability import unreachable_context_message
from olf.infra.deployment.state_repair import repair_null_identities

LEGACY_HELM_RELEASES = ("trino", "polaris", "seaweedfs", "garage")


def owned_namespaces(config: LocalDeploymentConfig) -> tuple[str, ...]:
    """Every namespace this deployment created. See `DeploymentContext`."""
    return config.context.owned_namespaces


def managed_namespaces(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> tuple[str, ...]:
    """Namespaces labelled as belonging to this deployment, including a stage
    that was deployed and has since been disabled. See
    `kube_ops.managed_namespaces`, which the foundation guard shares."""
    return kube_ops.managed_namespaces(
        tools.kubectl,
        profile_name=config.context.topology.profile_name,
        context=config.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
    )


def cleanup_legacy_helm_releases(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> list[str]:
    """Remove unmanaged Helm releases from stacks predating Terraform ownership."""
    removed: list[str] = []
    for release in LEGACY_HELM_RELEASES:
        try:
            status = tools.helm.status(
                release, namespace=config.context.shared_namespace, kube_context=config.kube_context, env=env
            )
        except ExecutableNotFoundError:
            log.warn("'helm' not found on PATH; skipping legacy Helm release cleanup.")
            return removed
        if status.ok:
            tools.helm.uninstall(
                release, namespace=config.context.shared_namespace, kube_context=config.kube_context, env=env
            )
            removed.append(release)
    return removed


def platform_down(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    platform_dir = config.paths.platform_terraform_dir

    cluster_reachable = tools.kubectl.cluster_info(
        context=config.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env, check=False
    ).ok
    has_foundation = config.context.has_foundation
    if not cluster_reachable:
        # On a cluster olf did not create, an unreachable API is an outage, never a deleted cluster: keep the state.
        if has_foundation and foundation.discard_state_of_missing_cluster(config, tools, env=env):
            return
        raise DeploymentPreconditionError(unreachable_context_message(config, tools, action="destroy", env=env))
    if has_foundation and not config.paths.foundation_state_path.is_file():
        raise DeploymentPreconditionError(
            f"local foundation Terraform state is missing: {config.paths.foundation_state_path}. "
            "The platform state depends on the foundation contract; restore or recreate it before tearing "
            "down the local platform."
        )

    # Terraform destroys every namespace in its state whatever its labels, so refuse before any mutation if one
    # of ours exists without the labels that prove olf created it.
    labelled: tuple[str, ...] = ()
    unproven: list[str] = []
    if not has_foundation:
        labelled = managed_namespaces(config, tools, env=env)
        unproven = [
            namespace
            for namespace in owned_namespaces(config)
            if namespace not in labelled
            and kube_ops.namespace_exists(
                tools.kubectl,
                namespace,
                context=config.kube_context,
                kubeconfig=config.paths.kubeconfig_path,
                env=env,
                strict=True,
            )
        ]
    if unproven:
        raise DeploymentPreconditionError(
            f"namespace(s) {', '.join(unproven)} exist without olf's ownership labels "
            "(openlakeforge.io/managed-by, openlakeforge.io/profile); olf will not delete a namespace it cannot "
            "prove it owns. Nothing was changed. Remove or label them yourself, then re-run."
        )

    log.step("Removing completed Superset init hook jobs if present...")
    for stage in config.context.enabled_stages:
        tools.kubectl.delete(
            "job",
            "superset-init-db",
            namespace=config.context.namespace_for(stage),
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            ignore_not_found=True,
            extra_args=("--wait=true",),
            env=env,
        )

    log.step("Destroying Terraform local stack...")
    init_platform(config, tools, env=env)
    repair_null_identities(config.paths, tools, env=env)
    try:
        tools.terraform.destroy(
            platform_dir,
            var_files=platform_var_files(config),
            variables=platform_destroy_variables(config),
            env=env,
        )
    finally:
        if has_foundation:  # onprem never patches CoreDNS, so there is nothing to restore
            # Even a partial destroy may have deleted the module's Corefile key.
            restore_stock_corefile(config, tools, env=env)

    if has_foundation:  # the pre-v0.3 migration only ever existed on kind stacks
        log.step("Removing legacy unmanaged Helm releases if present...")
        cleanup_legacy_helm_releases(config, tools, env=env)

    # Union: the topology's namespaces plus whatever is still labelled as
    # ours, so a stage removed from the profile is not left behind. Onprem
    # deletes the labelled ones only.
    # The state namespace is the customer's whatever labels it carries: the state Secret outlives the platform.
    candidates = tuple(namespace for namespace in labelled if namespace != config.context.topology.state_namespace)
    if has_foundation:
        candidates = (*owned_namespaces(config), *managed_namespaces(config, tools, env=env))
    for namespace in dict.fromkeys(candidates):
        log.step(f"Deleting namespace '{namespace}' if it still exists...")
        tools.kubectl.delete(
            "namespace",
            namespace,
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            ignore_not_found=True,
            env=env,
        )

    log.step(f"Teardown complete. {'Kind cluster' if has_foundation else 'Your cluster'} is still running.")
