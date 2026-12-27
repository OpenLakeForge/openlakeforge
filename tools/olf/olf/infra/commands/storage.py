"""`olf infra storage report` -- what a stage's layers store: bytes, objects and file sizes."""

from __future__ import annotations

import contextlib
import json
import sys

import typer

from olf.common.log import fail
from olf.infra.commands._shared import applied_runtime_environment, deployment_context_for_profile

app = typer.Typer(help="Report what the object store holds.")


@app.command("report")
def storage_report_command(
    stage: str = typer.Option("", "--stage", help="Stage to report: dev, uat, or prod. Defaults to dev."),
    json_output: bool = typer.Option(
        False, "--json", help="Print the report as JSON on stdout; progress goes to stderr."
    ),
    profile_file: str = typer.Option(
        "openlakeforge.yaml", "--profile-file", "-f", help="Deployment Profile the deployment was applied from."
    ),
) -> None:
    """Report bytes, object count and file sizes of a stage's Bronze, Silver, Gold and ops storage.

    Read-only, run by the stage's user-code pod with its own S3 identity. For ops, only the stage's
    `activations/<stage>/` part is counted. Figures are what the object store lists: they include files
    Iceberg no longer references until maintenance removes them, and exclude old object versions on AWS.
    Not supported on azure.
    """
    from olf.common.deployment.errors import DeploymentError
    from olf.common.provider_contracts import ProviderContractError
    from olf.infra import storage_report
    from olf.infra.e2e._runner import configure_kubeconfig, prepare_config, prepare_kube_context
    from olf.infra.stage_run import StageError

    context = deployment_context_for_profile(profile_file, stage=stage)
    provider = context.provider.value
    if provider == "azure":
        raise typer.Exit(code=fail("olf infra storage report does not support the azure provider."))
    progress = contextlib.redirect_stdout(sys.stderr) if json_output else contextlib.nullcontext()
    try:
        with progress, applied_runtime_environment(context, env=provider) as contract:
            cfg = prepare_config(
                provider,
                suite=None,
                namespace=context.namespace,
                shared_namespace=context.shared_namespace,
                kube_context=contract.kube_context,
                repo_root=context.paths.repo_root,
                distribution_root=context.paths.distribution_root,
                environ=contract,
            )
            prepare_kube_context(cfg, configure_kubeconfig(cfg))
            report = storage_report.run_report(cfg, stage=context.stage.value)
    except (StageError, DeploymentError, ProviderContractError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    typer.echo(json.dumps(report.as_dict(), indent=2) if json_output else storage_report.render(report))
