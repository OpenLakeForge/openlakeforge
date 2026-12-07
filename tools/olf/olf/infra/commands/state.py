"""`olf infra state init|status`: the remote Terraform state bucket of a cloud deployment (#1599)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer

from olf.common.log import fail

app = typer.Typer(help="The remote Terraform state of a cloud deployment.")

_PROJECT_ROOT = typer.Option("", "--project", "--project-root", help="Project root; defaults to the current directory.")


def _run(project_root: str, *, create: bool) -> None:
    from botocore.exceptions import ClientError

    from olf.common.deployment.errors import DeploymentError
    from olf.common.distribution import runtime_layout
    from olf.common.profile import DeploymentProfileError, load_deployment_profile
    from olf.common.terraform_state import STATE_PROVIDERS, backend_credentials, s3_client, state_status
    from olf.infra.deployment.cloud.state import deployment_state_backend, ensure_versioned_bucket

    root = Path(project_root or ".").resolve()
    try:
        layout = runtime_layout({**os.environ, "OPENLAKEFORGE_PROJECT_ROOT": str(root)})
        profile = load_deployment_profile(root / "openlakeforge.yaml", distribution_root=layout.distribution_root)
        provider = profile.provider.type.value
        if provider not in STATE_PROVIDERS:
            typer.echo(f"Provider '{provider}' keeps its Terraform state locally: there is no remote state.")
            return
        backend = deployment_state_backend(provider, profile.name, profile.provider.region, os.environ)
        credentials = backend_credentials(provider, os.environ)
        if create:
            status = ensure_versioned_bucket(backend, credentials, os.environ)
        else:
            status = state_status(backend, s3_client(backend, credentials))
    except (DeploymentProfileError, DeploymentError, OSError, ClientError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    typer.echo(json.dumps(status.as_dict(), indent=2))


@app.command("init")
def init(project_root: str = _PROJECT_ROOT) -> None:
    """Create the state bucket if it is missing, keep object versions and close it to other principals."""
    _run(project_root, create=True)


@app.command("status")
def status(project_root: str = _PROJECT_ROOT) -> None:
    """Report the state bucket: whether it exists, its versioning and policy, and which scopes hold a state or lock."""
    _run(project_root, create=False)
