"""Reusable provider-aware runtime contract activation for standalone commands."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from olf.infra.deployment.contract_env import ContractEnvironment


def _contract_terraform_dir(default: Path) -> Path:
    """Resolve the process-level contract-root override for standalone commands."""
    return Path(os.environ.get("OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR", default)).resolve()


@contextmanager
def provider_contract_environment(
    *,
    provider: str,
    profile: str,
    namespace: str,
    cluster_name: str,
    kubeconfig_path: str,
    project_root: str = "",
    stage: str = "",
) -> Iterator[ContractEnvironment]:
    """Hydrate Terraform contracts for a command outside the full deploy flow."""
    from olf.infra.commands.deployment import _build_context, _build_engine
    from olf.infra.deployment import contract_env
    from olf.infra.deployment.engine import is_cloud_provider, is_local_provider
    from olf.infra.deployment.local.artifacts import applied_contract_environment

    context = _build_context(
        provider,
        profile=profile,
        namespace=namespace,
        cluster_name=cluster_name,
        kubeconfig_path=kubeconfig_path,
        project_root=project_root,
        stage=stage,
    )
    deployment_provider = _build_engine(context, var_file="").provider
    if is_local_provider(deployment_provider):
        # environ=deployment_provider.env: an installed distribution's
        # state/data roots live under OLF_HOME, not next to the contract
        # Terraform dir - without this, the contract read below silently
        # falls back to bare os.environ and always resolves to "no
        # contracts yet", even after a real platform apply.
        with applied_contract_environment(
            deployment_provider.config,
            contract_terraform_dir=_contract_terraform_dir(context.paths.platform_terraform_dir),
            environ=deployment_provider.env,
        ) as contract_environment:
            yield contract_environment
        return
    if is_cloud_provider(deployment_provider):
        facts = deployment_provider.foundation_facts
        with contract_env.applied_contract_environment(
            contract_terraform_dir=_contract_terraform_dir(context.paths.platform_terraform_dir),
            repo_root=context.paths.repo_root,
            namespace=context.namespace,
            kube_context=facts.kube_context,
            kubeconfig_path=context.paths.kubeconfig_path,
            port_forward_log_prefix=context.paths.port_forward_log_prefix,
            environ=deployment_provider.env,
            topology=context.topology,
            stage=context.stage,
        ) as contract_environment:
            yield contract_environment


def provider_artifact_transport(
    *, provider: str, profile: str, namespace: str, cluster_name: str, kubeconfig_path: str, project_root: str, stage: str
) -> str:
    """The `--via` mode the selected provider prescribes for its ops bucket."""
    from olf.infra.commands.deployment import _build_context, _build_engine
    from olf.infra.deployment.revision_build import artifact_transport

    context = _build_context(
        provider,
        profile=profile,
        namespace=namespace,
        cluster_name=cluster_name,
        kubeconfig_path=kubeconfig_path,
        project_root=project_root,
        stage=stage,
    )
    return artifact_transport(_build_engine(context, var_file="").provider)


def provider_artifact_transport(
    *,
    provider: str,
    profile: str,
    namespace: str,
    cluster_name: str,
    kubeconfig_path: str,
    project_root: str = "",
    stage: str = "",
) -> str:
    """The `--via` mode the selected provider prescribes for its ops bucket."""
    from olf.infra.commands.deployment import _build_context, _build_engine
    from olf.infra.deployment.revision_build import artifact_transport

    context = _build_context(
        provider,
        profile=profile,
        namespace=namespace,
        cluster_name=cluster_name,
        kubeconfig_path=kubeconfig_path,
        project_root=project_root,
        stage=stage,
    )
    return artifact_transport(_build_engine(context, var_file="").provider)
