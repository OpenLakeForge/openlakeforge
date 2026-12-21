"""Thin `olf infra deploy`/`destroy`/`status`/`forward` commands.

Each command builds a `DeploymentContext` + `DeploymentEngine` and delegates
immediately; all lifecycle logic lives in `olf.common.deployment.*`. The `--phase`
option is what lets a single phase (`foundation`, `platform`, ...) share this
exact code path with the full run instead of duplicating lifecycle logic.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

import typer

from olf.common.developer_overrides import format_overrides, set_overrides
from olf.common.log import fail, warn
from olf.infra.commands._shared import PROVIDER_HELP
from olf.infra.commands._shared import deployment_context as _build_context

app_help = "Deployment lifecycle: foundation, platform, and artifact orchestration."


_JSON_HELP = "Print a JSON report on stdout; progress and Terraform output go to stderr."


def _progress_to_stderr(json_output: bool) -> contextlib.AbstractContextManager[object]:
    # Toolchain provisioning and Terraform stream on stdout; --json keeps stdout to the report.
    return contextlib.redirect_stdout(sys.stderr) if json_output else contextlib.nullcontext()


def _warn_overrides(context) -> None:
    """Name the developer-only variables set in this shell before they change a deploy or a plan."""
    found = set_overrides(os.environ, context.provider.value)
    if found:
        warn("developer overrides set in this shell:\n  " + "\n  ".join(format_overrides(found)))


def check_platform_version(pinned: str | None, running: str, mode: str) -> None:
    """Refuse a deploy, plan or destroy whose olf release is not the one the profile pins.

    A release line (`0.9`) matches every release with that major.minor, pre-releases included; a full
    version matches only itself. A source checkout is compared by its catalog (base) version."""
    if pinned is None:
        return
    if running == "unknown":
        raise typer.Exit(
            code=fail(f"cannot tell which olf release this is, so spec.platform.version {pinned!r} cannot be checked.")
        )
    if pinned not in (running, ".".join(running.split(".")[:2])):
        raise typer.Exit(
            code=fail(
                f"the profile pins spec.platform.version {pinned!r}, but this is olf {running}. Install the matching "
                "olf, or change the field to upgrade: docs/guides/operate-your-cluster.md#upgrade"
            )
        )
    if mode == "source":
        warn(f"a source checkout matches spec.platform.version {pinned!r} by its base version {running}.")


def _require_platform_version(context) -> None:
    from olf.common.distribution import runtime_layout

    layout = runtime_layout()
    check_platform_version(context.topology.platform_version, layout.distribution_version, layout.mode)


def _build_engine(context, *, var_file: str):
    from olf.common.deployment.errors import DeploymentError
    from olf.common.tooling.toolkit import Toolkit
    from olf.infra.deployment.engine import DeploymentEngine, build_provider

    try:
        tooling_env = context.command_env(base=os.environ)
        provider = build_provider(
            context,
            toolkit=Toolkit.default(environ=tooling_env),
            environ=tooling_env,
            var_file=Path(var_file) if var_file else None,
        )
    except DeploymentError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    return DeploymentEngine(provider)


def _resolve_phase(phase: str, *, valid: tuple[str, ...]):
    from olf.infra.deployment.engine import DeploymentPhase

    if phase not in valid:
        raise typer.Exit(code=fail(f"unknown --phase: {phase!r} (expected one of {', '.join(valid)})"))
    return DeploymentPhase(phase)


def deploy(
    provider: str = typer.Option("", "--provider", help=PROVIDER_HELP),
    profile: str = typer.Option("", "--profile", help="Deprecated single-DEV preset shorthand: 'full' or 'slim'."),
    phase: str = typer.Option("all", "--phase", help="'all', 'foundation', 'prefetch', 'platform', or 'artifacts'."),
    namespace: str = typer.Option("", "--namespace", help="Kubernetes namespace override."),
    stage: str = typer.Option("", "--stage", help="Stage to select: dev, uat, or prod. Defaults to dev."),
    cluster_name: str = typer.Option("", "--cluster-name", help="Local kind cluster name override."),
    kubeconfig_path: str = typer.Option("", "--kubeconfig-path", help="Local kubeconfig file path override."),
    project_root: str = typer.Option(
        "", "--project-root", help="Writable project root; defaults to the current directory."
    ),
    var_file: str = typer.Option("", "--var-file", help="Terraform tfvars file override."),
    allow_stage_removal: bool = typer.Option(
        False,
        "--allow-stage-removal",
        help=(
            "Permit an apply that removes an already-applied stage, or that replaces the pre-v0.3 shared "
            "namespace ('lakehouse') with the current one, destroying its SeaweedFS/PostgreSQL/Polaris state."
        ),
    ),
    allow_platform_reset: bool = typer.Option(
        False,
        "--allow-platform-reset",
        help=(
            "Local provider: when the platform runs in the cluster but its Terraform state here does not hold it, "
            "delete the platform and every namespace it owns, PVCs included, and deploy it again empty."
        ),
    ),
    no_github_connect: bool = typer.Option(
        False,
        "--no-github-connect",
        help="With issuer: github, fail on a missing OAuth Secret instead of creating the GitHub App inline.",
    ),
) -> None:
    """Deploy a provider's lifecycle, or a single phase of it."""
    from olf.common.deployment.errors import DeploymentError

    context = _build_context(
        provider,
        profile=profile,
        namespace=namespace,
        stage=stage,
        cluster_name=cluster_name,
        kubeconfig_path=kubeconfig_path,
        project_root=project_root,
        allow_stage_removal=allow_stage_removal,
        allow_platform_reset=allow_platform_reset,
        github_connect=not no_github_connect,
    )
    _require_platform_version(context)
    _warn_overrides(context)
    engine = _build_engine(context, var_file=var_file)
    resolved_phase = _resolve_phase(phase, valid=("all", "foundation", "prefetch", "platform", "artifacts"))
    try:
        engine.deploy(resolved_phase)
    except DeploymentError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc


def plan(
    provider: str = typer.Option("", "--provider", help=PROVIDER_HELP),
    profile: str = typer.Option("", "--profile", help="Deprecated single-DEV preset shorthand: 'full' or 'slim'."),
    phase: str = typer.Option("all", "--phase", help="'all', 'foundation', or 'platform'."),
    namespace: str = typer.Option("", "--namespace", help="Kubernetes namespace override."),
    stage: str = typer.Option("", "--stage", help="Stage to select: dev, uat, or prod. Defaults to dev."),
    cluster_name: str = typer.Option("", "--cluster-name", help="Local kind cluster name override."),
    kubeconfig_path: str = typer.Option("", "--kubeconfig-path", help="Kubeconfig file path override."),
    project_root: str = typer.Option(
        "", "--project-root", help="Writable project root; defaults to the current directory."
    ),
    var_file: str = typer.Option("", "--var-file", help="Terraform tfvars file override."),
    allow_stage_removal: bool = typer.Option(
        False,
        "--allow-stage-removal",
        help=(
            "Permit an apply that removes an already-applied stage, or that replaces the pre-v0.3 shared "
            "namespace ('lakehouse') with the current one, destroying its SeaweedFS/PostgreSQL/Polaris state."
        ),
    ),
    detailed_exitcode: bool = typer.Option(False, "--detailed-exitcode", help="Return 2 when changes are pending."),
    json_output: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Plan Terraform-managed deployment phases without applying them."""
    from olf.common.deployment.errors import DeploymentError

    with _progress_to_stderr(json_output):
        context = _build_context(
            provider,
            profile=profile,
            namespace=namespace,
            stage=stage,
            cluster_name=cluster_name,
            kubeconfig_path=kubeconfig_path,
            project_root=project_root,
            allow_stage_removal=allow_stage_removal,
        )
        _require_platform_version(context)
        _warn_overrides(context)
        engine = _build_engine(context, var_file=var_file)
        resolved_phase = _resolve_phase(phase, valid=("all", "foundation", "platform"))
        try:
            changes = engine.plan(resolved_phase)
        except DeploymentError as exc:
            raise typer.Exit(code=fail(str(exc))) from exc
    message = "Terraform changes are pending." if changes else "Terraform reports no changes."
    upgrade = engine.kubernetes_upgrade
    if json_output:
        deploy_command = "olf infra deploy" + ("" if phase == "all" else f" --phase {phase}")
        check = {
            "id": f"terraform-plan:{phase}",
            "status": "changes" if changes else "pass",
            "message": message,
            "remedy": f"Apply with `{deploy_command}` and the same options." if changes else None,
        }
        checks = [check]
        if upgrade:
            message = f"Kubernetes upgrade: {upgrade}"
            checks.append({"id": "kubernetes-upgrade", "status": "changes", "message": message})
        typer.echo(json.dumps({"command": "infra plan", "ok": True, "changes": changes, "checks": checks}, indent=2))
    else:
        typer.echo(message)
        if upgrade:
            typer.echo(f"Kubernetes upgrade: {upgrade}")
    if changes and detailed_exitcode:
        raise typer.Exit(code=2)


def doctor(
    provider: str = typer.Option("", "--provider", help=PROVIDER_HELP),
    profile: str = typer.Option("", "--profile", help="Deprecated single-DEV preset shorthand: 'full' or 'slim'."),
    phase: str = typer.Option("all", "--phase", help="'all', 'foundation', 'platform', or 'artifacts'."),
    namespace: str = typer.Option("", "--namespace", help="Kubernetes namespace override."),
    stage: str = typer.Option("", "--stage", help="Stage to select: dev, uat, or prod. Defaults to dev."),
    cluster_name: str = typer.Option("", "--cluster-name", help="Local kind cluster name override."),
    kubeconfig_path: str = typer.Option("", "--kubeconfig-path", help="Kubeconfig file path override."),
    project_root: str = typer.Option(
        "", "--project-root", help="Writable project root; defaults to the current directory."
    ),
    var_file: str = typer.Option("", "--var-file", help="Terraform tfvars file override."),
    json_output: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Check host tools, source inputs, and provider authentication without mutating deployment state."""
    from olf.common.deployment.errors import DeploymentError

    with _progress_to_stderr(json_output):
        context = _build_context(
            provider,
            profile=profile,
            namespace=namespace,
            stage=stage,
            cluster_name=cluster_name,
            kubeconfig_path=kubeconfig_path,
            project_root=project_root,
        )
        engine = _build_engine(context, var_file=var_file)
        resolved_phase = _resolve_phase(phase, valid=("all", "foundation", "platform", "artifacts"))
        try:
            report = engine.doctor(resolved_phase)
        except DeploymentError as exc:
            raise typer.Exit(code=fail(str(exc))) from exc
    if json_output:
        typer.echo(json.dumps({"command": "infra doctor", **report.as_dict()}, indent=2))
    else:
        typer.echo(report.render())
    if not report.ok:
        raise typer.Exit(code=1)


def destroy(
    provider: str = typer.Option("", "--provider", help=PROVIDER_HELP),
    profile: str = typer.Option("", "--profile", help="Deprecated single-DEV preset shorthand: 'full' or 'slim'."),
    phase: str = typer.Option("all", "--phase", help="'all', 'platform', or 'foundation'."),
    namespace: str = typer.Option("", "--namespace", help="Kubernetes namespace override."),
    stage: str = typer.Option("", "--stage", help="Stage to select: dev, uat, or prod. Defaults to dev."),
    cluster_name: str = typer.Option("", "--cluster-name", help="Local kind cluster name override."),
    kubeconfig_path: str = typer.Option("", "--kubeconfig-path", help="Local kubeconfig file path override."),
    project_root: str = typer.Option(
        "", "--project-root", help="Writable project root; defaults to the current directory."
    ),
    var_file: str = typer.Option("", "--var-file", help="Terraform tfvars file override."),
    force: bool = typer.Option(False, "--force", help="Destroy the foundation even if platform resources remain."),
    yes: bool = typer.Option(False, "--yes", help="Confirm the destroy on a cluster olf did not create (onprem)."),
    empty_buckets: bool = typer.Option(
        False,
        "--empty-buckets",
        help="Scaleway and OVHcloud: delete every object in the data and ops buckets without asking first.",
    ),
) -> None:
    """Tear down a provider's lifecycle, or a single phase of it."""
    from olf.common.deployment.errors import DeploymentError
    from olf.infra.deployment.engine import DeploymentPhase

    context = _build_context(
        provider,
        profile=profile,
        namespace=namespace,
        stage=stage,
        cluster_name=cluster_name,
        kubeconfig_path=kubeconfig_path,
        project_root=project_root,
    )
    _require_platform_version(context)
    engine = _build_engine(context, var_file=var_file)
    resolved_phase = _resolve_phase(phase, valid=("all", "platform", "foundation"))
    if not context.has_foundation and resolved_phase != DeploymentPhase.FOUNDATION and not yes:
        owned = ", ".join(context.owned_namespaces)
        notice = (
            f"This deletes the namespaces labelled as OpenLakeForge's for profile "
            f"'{context.topology.profile_name}' (of {owned}) on kube context '{context.kube_context}', with their "
            "PVCs; PVs follow the StorageClass reclaim policy. If one of them exists without olf's labels, "
            "destroy refuses and changes nothing."
        )
        if not sys.stdin.isatty():
            raise typer.Exit(code=fail(f"{notice} Re-run with --yes to confirm."))
        if not typer.confirm(f"{notice} Continue?"):
            raise typer.Exit(code=fail("destroy cancelled"))
    # Only a cloud destroy that finds data in its buckets calls this; None (no flag, no TTY) makes it refuse.
    confirm_empty: Callable[[str], bool] | None = None
    if empty_buckets:
        confirm_empty = lambda _: True  # noqa: E731 - the flag is the confirmation
    elif sys.stdin.isatty():
        confirm_empty = typer.confirm
    try:
        engine.destroy(resolved_phase, force=force, confirm_empty=confirm_empty)
    except DeploymentError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc


def status(
    provider: str = typer.Option("", "--provider", help=PROVIDER_HELP),
    namespace: str = typer.Option("", "--namespace", help="Kubernetes namespace override."),
    stage: str = typer.Option("", "--stage", help="Stage to select: dev, uat, or prod. Defaults to dev."),
    cluster_name: str = typer.Option("", "--cluster-name", help="Local kind cluster name override."),
    kubeconfig_path: str = typer.Option("", "--kubeconfig-path", help="Local kubeconfig file path override."),
    project_root: str = typer.Option(
        "", "--project-root", help="Writable project root; defaults to the current directory."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit service URLs and resource status as JSON."),
) -> None:
    """Print service URLs and pod/service/PVC status for the deployed namespaces."""
    from olf.common.deployment.errors import DeploymentError

    context = _build_context(
        provider,
        profile="",
        namespace=namespace,
        stage=stage,
        cluster_name=cluster_name,
        kubeconfig_path=kubeconfig_path,
        project_root=project_root,
    )
    engine = _build_engine(context, var_file="")
    try:
        report = engine.status()
    except DeploymentError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    typer.echo(json.dumps(report.as_dict(), indent=2) if json_output else report.render())


def forward(
    provider: str = typer.Option("", "--provider", help=PROVIDER_HELP),
    profile: str = typer.Option("", "--profile", help="Deprecated single-DEV preset shorthand: 'full' or 'slim'."),
    namespace: str = typer.Option("", "--namespace", help="Kubernetes namespace override."),
    stage: str = typer.Option("", "--stage", help="Stage to select: dev, uat, or prod. Defaults to dev."),
    cluster_name: str = typer.Option("", "--cluster-name", help="Local kind cluster name override."),
    kubeconfig_path: str = typer.Option("", "--kubeconfig-path", help="Local kubeconfig file path override."),
    project_root: str = typer.Option(
        "", "--project-root", help="Writable project root; defaults to the current directory."
    ),
) -> None:
    """Start port-forwards for the deployed services (Ctrl-C to stop all)."""
    from olf.common.deployment.errors import DeploymentError

    context = _build_context(
        provider,
        profile=profile,
        namespace=namespace,
        stage=stage,
        cluster_name=cluster_name,
        kubeconfig_path=kubeconfig_path,
        project_root=project_root,
    )
    engine = _build_engine(context, var_file="")
    try:
        engine.forward()
    except DeploymentError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
