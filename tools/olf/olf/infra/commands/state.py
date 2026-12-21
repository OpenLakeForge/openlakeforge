"""`olf infra state init|status`: the remote Terraform state bucket of a cloud deployment (#1599)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from olf.common.log import fail

if TYPE_CHECKING:
    from olf.common.profile import DeploymentProfile

app = typer.Typer(help="The remote Terraform state of a cloud deployment.")

_PROJECT_ROOT = typer.Option("", "--project", "--project-root", help="Project root; defaults to the current directory.")


def _run(project_root: str, *, create: bool) -> None:
    from botocore.exceptions import BotoCoreError, ClientError

    from olf.common.deployment.errors import DeploymentError
    from olf.common.distribution import runtime_layout
    from olf.common.profile import DeploymentProfileError, load_deployment_profile, resolve_topology
    from olf.common.terraform_state import (
        STATE_PROVIDERS,
        backend_credentials,
        onprem_state_backend,
        onprem_state_credentials,
        s3_client,
        state_status,
        with_account,
    )
    from olf.infra.deployment.cloud.state import deployment_state_backend, ensure_versioned_bucket

    root = Path(project_root or ".").resolve()
    try:
        layout = runtime_layout({**os.environ, "OPENLAKEFORGE_PROJECT_ROOT": str(root)})
        profile = load_deployment_profile(root / "openlakeforge.yaml", distribution_root=layout.distribution_root)
        provider = profile.provider.type.value
        topology = resolve_topology(profile) if provider == "onprem" else None
        if topology and topology.state_store:
            if create:
                _run_s3_init(project_root)
                return
            store = topology.state_store
            backend = onprem_state_backend(
                profile.name, endpoint=store.endpoint, bucket=store.bucket, region=store.region
            )
            status = state_status(backend, s3_client(backend, onprem_state_credentials(os.environ)), ("platform",))
            typer.echo(json.dumps(status.as_dict(), indent=2))
            return
        if topology and topology.remote_state:
            _run_kubernetes(root, profile, create=create)
            return
        if provider not in STATE_PROVIDERS:
            typer.echo(f"Provider '{provider}' keeps its Terraform state locally: there is no remote state.")
            return
        environ = with_account(provider, profile.provider.account, os.environ)
        backend = deployment_state_backend(provider, profile.name, profile.provider.region, environ)
        credentials = backend_credentials(provider, environ)
        if create:
            status = ensure_versioned_bucket(backend, credentials, environ)
        else:
            status = state_status(backend, s3_client(backend, credentials))
    except (DeploymentProfileError, DeploymentError, OSError, ClientError, BotoCoreError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    typer.echo(json.dumps(status.as_dict(), indent=2))


def _run_s3_init(project_root: str) -> None:
    """Onprem's S3 backend. `init` only checks: the bucket is the customer's, and a second writer must be refused."""
    from botocore.exceptions import BotoCoreError, ClientError

    from olf.common.deployment.errors import DeploymentError
    from olf.common.profile import DeploymentProfileError
    from olf.common.terraform_state import conditional_writes_honoured, onprem_state_credentials, s3_client
    from olf.infra.deployment.local.platform import _require_s3_state

    try:
        config, _tools, env = _onprem_platform(project_root)
        # Local state may exist: `init` moves nothing, and a deploy refuses it by itself.
        status = _require_s3_state(config, env, allow_local_state=True)
        backend = status.backend
        client = s3_client(backend, onprem_state_credentials({**os.environ, **env}))
        honoured = conditional_writes_honoured(backend, client)
    except (DeploymentProfileError, DeploymentError, OSError, ClientError, BotoCoreError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    report = {
        "backend": "s3",
        "endpoint": backend.endpoint,
        "bucket": backend.bucket,
        "key": backend.key("platform"),
        "versioning": status.versioning,
        "conditional_writes": honoured,
    }
    typer.echo(json.dumps(report, indent=2))
    if not honoured:
        raise typer.Exit(
            code=fail(
                f"the store at {backend.endpoint} accepted a second conditional write, so it would not stop two "
                "operators: it is not a supported Terraform state store."
            )
        )


def _run_kubernetes(root: Path, profile: DeploymentProfile, *, create: bool) -> None:
    """Onprem's Kubernetes backend. `init` only checks: the namespace is the customer's to create."""
    from olf.common.deployment.errors import DeploymentError
    from olf.common.deployment.local.config import LocalDeploymentConfig
    from olf.common.profile import resolve_topology
    from olf.common.tooling.toolkit import Toolkit
    from olf.infra.commands._shared import deployment_context_for_profile
    from olf.infra.deployment.local.kube_state import check_kubernetes_state_access, kubernetes_state_status

    path = root / "openlakeforge.yaml"
    try:
        stages = resolve_topology(profile).stages
        context = deployment_context_for_profile(str(path), stage=next(s.name.value for s in stages if s.enabled))
        config = LocalDeploymentConfig.from_environment(context.command_env(base=os.environ), context=context)
        tools = Toolkit.default(environ=context.command_env(base=os.environ))
        if not create:
            typer.echo(json.dumps(kubernetes_state_status(config, tools, context.command_env()), indent=2))
            return
        report, missing = check_kubernetes_state_access(config, tools, context.command_env())
    except DeploymentError as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    typer.echo(json.dumps(report, indent=2))
    if missing:
        raise typer.Exit(code=fail(f"the current identity cannot {', '.join(missing)} in '{report['namespace']}'."))


@app.command("init")
def init(project_root: str = _PROJECT_ROOT) -> None:
    """Create the state bucket if it is missing, keep object versions and close it to other principals."""
    _run(project_root, create=True)


@app.command("status")
def status(project_root: str = _PROJECT_ROOT) -> None:
    """Report the state bucket: whether it exists, its versioning and policy, and which scopes hold a state or lock."""
    _run(project_root, create=False)


def _onprem_platform(project_root: str):
    """Config, tools and environment of an onprem platform root; export and restore handle onprem's state only."""
    from olf.common.deployment.errors import DeploymentPreconditionError
    from olf.common.deployment.local.config import LocalDeploymentConfig
    from olf.common.distribution import runtime_layout
    from olf.common.profile import load_deployment_profile, resolve_topology
    from olf.common.tooling.toolkit import Toolkit
    from olf.infra.commands._shared import deployment_context_for_profile

    root = Path(project_root or ".").resolve()
    path = root / "openlakeforge.yaml"
    layout = runtime_layout({**os.environ, "OPENLAKEFORGE_PROJECT_ROOT": str(root)})
    profile = load_deployment_profile(path, distribution_root=layout.distribution_root)
    if profile.provider.type.value != "onprem":
        raise DeploymentPreconditionError("`state export` and `state restore` support onprem deployments only.")
    stage = next(s.name.value for s in resolve_topology(profile).stages if s.enabled)
    context = deployment_context_for_profile(str(path), stage=stage)
    env = context.command_env(base=os.environ)
    config = LocalDeploymentConfig.from_environment(env, context=context)
    return config, Toolkit.default(environ=env), context.command_env()


@app.command("export")
def export(
    output: Annotated[Path, typer.Option("--output", help="File to write (mode 0600); never replaces a file.")],
    project_root: str = _PROJECT_ROOT,
) -> None:
    """Write onprem's platform Terraform state (`terraform state pull`, or platform.tfstate) to a file."""
    from olf.common.deployment.errors import DeploymentError
    from olf.common.profile import DeploymentProfileError
    from olf.infra.deployment.local.state_transfer import export_state

    try:
        config, tools, env = _onprem_platform(project_root)
        summary = export_state(config, tools, env, output)
    except (DeploymentProfileError, DeploymentError, OSError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    typer.echo(
        f"Exported to {output}: lineage {summary['lineage']}, serial {summary['serial']}, "
        f"{summary['resources']} resources."
    )
    typer.echo("WARNING: the file holds secrets in plain text. Keep it private and delete it when done.")


@app.command("restore")
def restore(
    file: Annotated[Path, typer.Argument(help="A state file written by `olf infra state export`.")],
    yes: bool = typer.Option(False, "--yes", help="Confirm the push."),
    project_root: str = _PROJECT_ROOT,
) -> None:
    """Push a state file to the remote backend: same lineage only, the current state backed up first, never forced."""
    from olf.common.deployment.errors import DeploymentError
    from olf.common.profile import DeploymentProfileError
    from olf.infra.deployment.local.state_transfer import restore_state

    if not yes:
        raise typer.Exit(code=fail("restore replaces the backend's state: pass --yes to confirm."))
    try:
        config, tools, env = _onprem_platform(project_root)
        summary, backup = restore_state(config, tools, env, file)
    except (DeploymentProfileError, DeploymentError, OSError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    typer.echo(f"Restored: lineage {summary['lineage']}, serial {summary['serial']}, {summary['resources']} resources.")
    if backup:
        typer.echo(f"The state it replaced is in {backup} (it holds secrets).")
