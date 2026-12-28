"""Connect GitHub sign-in (`issuer: github`) without a hand-made OAuth App."""

from __future__ import annotations

import typer

from olf.common import log
from olf.common.deployment.errors import DeploymentError
from olf.common.log import fail
from olf.common.provider_traits import provider_traits
from olf.infra.commands._shared import deployment_context

app = typer.Typer(help="GitHub sign-in: create the GitHub App and store its credentials.")


@app.command("connect")
def connect(
    project_root: str = typer.Option(
        "", "--project", "--project-root", help="Project root; defaults to the current directory."
    ),
    cluster_name: str = typer.Option("", "--cluster-name", help="Local kind cluster name override."),
    kubeconfig_path: str = typer.Option("", "--kubeconfig-path", help="Local kubeconfig file path override."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Print the URL instead of opening a browser."),
) -> None:
    """Create the GitHub App for spec.identity.github in your browser and store it as the Secret
    `oauth_app_secret_ref` names, on the local cluster or, for Scaleway and OVHcloud, the one the foundation made.
    Re-running registers a new App, replaces the Secret and restarts Dex; delete the old App yourself.
    """
    from olf.infra import github_app

    context = deployment_context(
        "",
        profile="",
        cluster_name=cluster_name,
        kubeconfig_path=kubeconfig_path,
        project_root=project_root,
    )
    env = None
    try:
        if provider_traits(context.provider).cloud:
            context, env = github_app.cloud_kube_target(context)
        github_app.connect_github(context, no_browser=no_browser, env=env)
        github_app.restart_running_dex(context, env)
    except (github_app.GitHubConnectError, DeploymentError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    log.info(f"Next: olf infra deploy --provider {context.provider.value}")
