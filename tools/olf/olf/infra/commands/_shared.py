"""Shared CLI helpers for command groups."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

from olf.common import config
from olf.common.log import fail

if TYPE_CHECKING:
    from olf.infra.deployment.contract_env import ContractEnvironment


PROVIDER_HELP = "Defaults to the Deployment Profile's spec.provider.type."


def resolve_topology(project_root: Path, *, provider, preset: str = ""):
    """Resolve the run's effective `DeploymentTopology`.

    The project-root Deployment Profile names the provider (`spec.provider.type`),
    so `provider=None` means "whatever the profile says"; an explicit provider
    must match it, because a profile for one provider cannot describe a
    deployment to another. An explicit `--profile slim|full` selects the
    deprecated v0.2 shorthand (ADR 0011): one enabled DEV stage using that
    preset's capability defaults. With no `--profile`, the profile is
    authoritative.

    No profile file at all (a directory that is not an OpenLakeForge project
    yet -- `olf check contracts` is what requires one) falls back to that same
    single-DEV shorthand on `local` rather than to a guess. A profile file
    that exists but is invalid fails closed instead: it was written to be used.
    """
    from olf.common.profile import (
        DeploymentProfileError,
        Preset,
        Provider,
        legacy_single_stage_topology,
        load_deployment_profile,
    )
    from olf.common.profile import resolve_topology as resolve

    profile_path = project_root / "openlakeforge.yaml"
    profile = None
    if profile_path.is_file():
        try:
            from olf.common.distribution import runtime_layout

            layout = runtime_layout({**os.environ, "OPENLAKEFORGE_PROJECT_ROOT": str(project_root)})
            profile = load_deployment_profile(profile_path, distribution_root=layout.distribution_root)
        except (DeploymentProfileError, OSError) as exc:
            raise typer.Exit(code=fail(f"{profile_path}: {exc}")) from exc
        if provider is not None and profile.provider.type != provider:
            raise typer.Exit(
                code=fail(
                    f"--provider {provider.value!r} does not match {profile_path}, which targets provider "
                    f"{profile.provider.type.value!r}. Drop --provider to use the profile's."
                )
            )
    if profile is None or preset:
        return legacy_single_stage_topology(
            provider=provider or (profile.provider.type if profile else Provider.LOCAL),
            preset=Preset(preset) if preset else Preset.FULL,
            cluster_context=profile.provider.cluster_context if profile else None,
            region=profile.provider.region if profile else None,
            account=profile.provider.account if profile else None,
            resource_group=profile.provider.resource_group if profile else None,
            create_resource_group=profile.provider.create_resource_group if profile else False,
        )
    return resolve(profile)


def deployment_context(
    provider: str,
    *,
    profile: str,
    namespace: str,
    cluster_name: str,
    kubeconfig_path: str = "",
    project_root: str = "",
    stage: str = "",
    allow_stage_removal: bool = False,
    allow_platform_reset: bool = False,
    github_connect: bool = False,
):
    """Resolve the installed-vs-source runtime layout into a `DeploymentContext`.

    Shared by every command that needs provider paths - `olf infra deploy`/`plan`/
    `doctor`/`destroy`/`status`/`forward` (`olf.infra.commands.deployment`) and
    `olf infra e2e run` (`olf.infra.commands.e2e`). A second, independent resolution here
    would drift: an installed distribution's Terraform roots, kubeconfig, and
    work/state/cache paths must resolve identically for every command, or
    `olf infra e2e run` ends up validating a different deployment than `olf infra deploy`
    just created.
    """
    from olf.common.deployment.context import DeploymentContext, Profile
    from olf.common.deployment.errors import DeploymentPreconditionError
    from olf.common.distribution import DistributionError, runtime_layout
    from olf.common.profile import Provider, StageName

    requested_provider = None
    if provider:
        try:
            requested_provider = Provider(provider)
        except ValueError as exc:
            raise typer.Exit(code=fail(f"unknown --provider: {provider!r}")) from exc
    if profile:
        try:
            Profile(profile)
        except ValueError as exc:
            raise typer.Exit(code=fail(f"unknown --profile: {profile!r} (expected 'full' or 'slim')")) from exc
    if stage:
        try:
            StageName(stage)
        except ValueError as exc:
            raise typer.Exit(
                code=fail(f"unknown --stage: {stage!r} (expected one of {[s.value for s in StageName]})")
            ) from exc

    layout_env = dict(os.environ)
    if project_root:
        layout_env["OPENLAKEFORGE_PROJECT_ROOT"] = project_root
    try:
        layout = runtime_layout(layout_env)
    except DistributionError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc

    topology = resolve_topology(layout.project_root, provider=requested_provider, preset=profile)
    resolved_provider = topology.provider
    if namespace:
        # Every stage-aware root (local, azure, aws) derives
        # `olf-system` and `olf-<stage>` from the resolved topology, so an
        # override here would only rename what the artifacts and forwarding
        # paths look for -- never what Terraform creates. Rejecting it beats
        # a platform that applies cleanly while every later phase points at
        # a namespace nobody made.
        raise typer.Exit(
            code=fail(
                f"--namespace is not supported for the {resolved_provider.value} provider: namespaces are "
                "derived from the Deployment Profile (olf-system plus olf-<stage>). Use --stage to select a stage."
            )
        )
    kwargs: dict[str, Any] = {
        "repo_root": layout.project_root,
        "distribution_root": layout.distribution_root,
        "state_root": None if layout.is_source else layout.state_root,
        "work_root": None if layout.is_source else layout.work_root,
        "cache_root": None if layout.is_source else layout.cache_root,
        # `--profile` names a preset, not a stage set: the resolved topology
        # is what selects capabilities, and this only still picks the
        # platform tfvars file (`TerraformSettings.from_environment`).
        "profile": Profile(topology.preset.value),
        "topology": topology,
        "allow_stage_removal": allow_stage_removal,
    }
    if stage:
        kwargs["stage"] = stage
    if resolved_provider == Provider.LOCAL and cluster_name:
        kwargs["cluster_name"] = cluster_name
    if kubeconfig_path:
        kwargs["kubeconfig_path"] = Path(kubeconfig_path)
    try:
        return replace(
            DeploymentContext.for_provider(resolved_provider, **kwargs),
            github_connect=github_connect,
            allow_platform_reset=allow_platform_reset,
        )
    except DeploymentPreconditionError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc


def deployment_context_for_profile(
    profile_file: str,
    *,
    stage: str = "",
    cluster_name: str = "",
    kubeconfig_path: str = "",
    var_file: str = "",
    allow_stage_removal: bool = False,
    allow_platform_reset: bool = False,
):
    """Resolve a profile file without requiring a writable data project.

    Platform and activation commands take a profile path:
    a project revision may have been built in another checkout, and platform
    deployment must not inspect that checkout merely to find its topology.
    ``var_file`` is accepted by callers for a uniform command shape; Terraform
    wiring remains in the provider config built from the returned context.
    """
    from olf.common.deployment.context import DeploymentContext, Profile
    from olf.common.deployment.errors import DeploymentPreconditionError
    from olf.common.distribution import DistributionError, runtime_layout
    from olf.common.profile import (
        DeploymentProfileError,
        Provider,
        StageName,
        load_deployment_profile,
        resolve_topology,
    )

    path = Path(profile_file).resolve()
    try:
        layout = runtime_layout({**os.environ, "OPENLAKEFORGE_PROJECT_ROOT": str(path.parent)})
    except DistributionError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    try:
        profile = load_deployment_profile(path, distribution_root=layout.distribution_root)
        topology = resolve_topology(profile)
    except (DeploymentProfileError, OSError) as exc:
        raise typer.Exit(code=fail(f"{path}: {exc}")) from exc
    try:
        selected_stage = StageName(stage) if stage else StageName.DEV
    except ValueError as exc:
        raise typer.Exit(code=fail(f"unknown --stage: {stage!r} (expected dev, uat, or prod)")) from exc
    resolved_stage = topology.stage(selected_stage)
    if resolved_stage is None or not resolved_stage.enabled:
        raise typer.Exit(code=fail(f"stage {selected_stage.value!r} is not enabled by {path}."))
    kwargs: dict[str, Any] = {
        "repo_root": path.parent,
        "distribution_root": layout.distribution_root,
        "state_root": None if layout.is_source else layout.state_root,
        "work_root": None if layout.is_source else layout.work_root,
        "cache_root": None if layout.is_source else layout.cache_root,
        "profile": Profile(topology.preset.value),
        "topology": topology,
        "stage": selected_stage,
        "allow_stage_removal": allow_stage_removal,
    }
    if cluster_name and profile.provider.type == Provider.LOCAL:
        kwargs["cluster_name"] = cluster_name
    if kubeconfig_path:
        kwargs["kubeconfig_path"] = Path(kubeconfig_path)
    try:
        return replace(
            DeploymentContext.for_provider(profile.provider.type, **kwargs), allow_platform_reset=allow_platform_reset
        )
    except DeploymentPreconditionError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc


def resolve_kubeconfig_path(env: str, default: Path) -> Path:
    """Mirror `olf.infra.e2e._runner.configure_kubeconfig`'s override precedence.

    This command exports `KUBECONFIG` via `applied_contract_environment`
    before `e2e.run()` (and thus `_runner.configure_kubeconfig`) ever runs -
    if it only consulted the bare `KUBECONFIG` env var here, it would shadow
    the documented per-provider override (`AWS_KUBECONFIG_PATH`/
    `AZURE_KUBECONFIG_PATH`) with the plain default path before `_runner`
    gets a chance to fall back to it. `default` is the resolved
    `DeploymentContext`'s own kubeconfig path - the same one `olf infra deploy`
    wrote to, so an installed distribution's `olf infra e2e run` finds it without
    the caller having to set `KUBECONFIG` by hand.
    """
    provider_override = config.env(f"{env.upper()}_KUBECONFIG_PATH")
    configured = config.env("KUBECONFIG") or provider_override
    if configured:
        return Path(configured)
    return default


def default_kube_context(env: str, foundation_state_path: Path | None = None) -> str:
    """Mirror `olf.infra.e2e._runner`'s own per-environment `KUBE_CONTEXT` fallback.

    Must match exactly: this value is what `e2e.run()` would derive on its
    own from `os.environ.get("KUBE_CONTEXT", ...)` if that variable were
    left unset - but `applied_contract_environment` always sets
    `KUBE_CONTEXT` in `os.environ` (even to a resolved default), so it has
    to resolve the same fallback here to avoid exporting an empty string
    for `aws-e2e`/`azure-e2e`, which don't set `KUBE_CONTEXT` themselves.
    """
    from olf.infra.e2e._shell import ENVIRONMENTS

    return ENVIRONMENTS[env].default_context(os.environ, foundation_state_path)


@contextmanager
def applied_runtime_environment(context, *, env: str, kube_context: str = "") -> Iterator[ContractEnvironment]:
    """Apply the stage's provider-contract environment and yield it (`.kube_context` is its kube context).

    What `olf infra e2e run` and `olf infra query` both need before talking to the
    cluster: the in-process equivalent of sourcing the contract exports, with
    the same installed-vs-source path resolution `olf infra deploy` used.
    A `kube_context` the caller resolved wins over `KUBE_CONTEXT` and the default.
    """
    from olf.infra.deployment import contract_env

    contract_dir = Path(config.env("OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR", str(context.paths.platform_terraform_dir)))
    # Onprem takes its context and kubeconfig from the profile's context, never from `KUBE_CONTEXT` or a default.
    onprem = env == "onprem"
    kube_context = kube_context or (
        context.kube_context
        if onprem
        else config.env("KUBE_CONTEXT") or default_kube_context(env, context.paths.foundation_state_path)
    )
    environ = context.command_env(base=os.environ)
    if onprem and context.topology.remote_state:
        # The state lives in the cluster: read it from the staged tree (made here on a fresh clone), never the source.
        from olf.common.deployment.local.config import LocalDeploymentConfig
        from olf.common.tooling.toolkit import Toolkit
        from olf.infra.deployment.local.platform import ensure_staged_platform

        ensure_staged_platform(
            LocalDeploymentConfig.from_environment(environ, context=context),
            Toolkit.default(environ=environ),
            env=context.command_env(),
            environ=environ,
        )
        environ = {**environ, "OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR": str(contract_dir)}
    # Fresh contract readers create their own managed-tool resolver and, for
    # an installed distribution, must resolve the same external Terraform
    # state/data roots `olf infra deploy` wrote to (`DeploymentContext.command_env`,
    # `olf.common.tooling.terraform.external_state_options`) - without this the
    # contract read silently targets the payload's absent default state.
    with contract_env.applied_contract_environment(
        contract_terraform_dir=contract_dir,
        repo_root=context.paths.repo_root,
        namespace=context.namespace,
        kube_context=kube_context,
        kubeconfig_path=context.paths.kubeconfig_path
        if onprem
        else resolve_kubeconfig_path(env, context.paths.kubeconfig_path),
        port_forward_log_prefix=Path(
            config.env("OPENLAKEFORGE_PORT_FORWARD_LOG_PREFIX", str(context.paths.port_forward_log_prefix))
        ),
        environ=environ,
        topology=context.topology,
        stage=context.stage,
    ) as contract:
        yield contract
