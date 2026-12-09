"""`olf infra state init|status`: the remote Terraform state bucket of a cloud deployment (#1599)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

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
                raise DeploymentError(
                    "`olf infra state init` does not support onprem's S3 backend yet (#1757): the bucket is yours to "
                    "create with versioning enabled, and `olf infra state status` reports it."
                )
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
        backend = deployment_state_backend(provider, profile.name, profile.provider.region, os.environ)
        credentials = backend_credentials(provider, os.environ)
        if create:
            status = ensure_versioned_bucket(backend, credentials, os.environ)
        else:
            status = state_status(backend, s3_client(backend, credentials))
    except (DeploymentProfileError, DeploymentError, OSError, ClientError, BotoCoreError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    typer.echo(json.dumps(status.as_dict(), indent=2))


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
