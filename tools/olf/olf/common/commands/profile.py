"""Commands for validating and resolving the OpenLakeForge Deployment Profile."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer

from olf.common.capacity import cpus, gib
from olf.common.capacity import report as capacity_report
from olf.common.developer_overrides import format_overrides, set_overrides
from olf.common.node_sizes import resolve_nodes
from olf.common.profile import (
    ComputeEngine,
    DeploymentProfile,
    DeploymentProfileError,
    Provider,
    load_deployment_profile,
    resolve_project,
    resolve_topology,
)
from olf.common.project import ProjectSpec

app = typer.Typer(help="Validate and resolve the OpenLakeForge Deployment Profile.")


def _load(project: str) -> DeploymentProfile:
    from olf.common.distribution import runtime_layout

    layout = runtime_layout()
    spec = ProjectSpec(root=Path(project), distribution_root=layout.distribution_root)
    return load_deployment_profile(spec.profile_path, distribution_root=spec.distribution_root)


# The providers the beta compatibility promise covers (docs/release/releasing.md#lifecycle-stages).
BETA_PROVIDERS = frozenset({Provider.LOCAL, Provider.ONPREM, Provider.SCALEWAY, Provider.OVHCLOUD})


@app.command("validate")
def validate(
    project: str = typer.Option(..., "--project", help="Explicit writable project root."),
) -> None:
    """Validate the Deployment Profile at `<project>/openlakeforge.yaml`."""
    try:
        profile = _load(project)
    except (DeploymentProfileError, OSError) as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from exc
    typer.echo("Deployment Profile is valid.")
    if profile.provider.type not in BETA_PROVIDERS:
        typer.echo(
            f"Notice: provider '{profile.provider.type.value}' is preview. "
            "The beta compatibility promise covers 'local', 'onprem', 'scaleway' and 'ovhcloud' only."
        )
    if profile.provider.type in (Provider.SCALEWAY, Provider.OVHCLOUD) and profile.provider.account is None:
        typer.echo(
            "Notice: the cloud project comes from the environment. "
            "Set spec.provider.account to pin it, so a shell left on another project cannot deploy or destroy there."
        )
    if profile.provider.type is Provider.AZURE and profile.provider.resource_group is None:
        typer.echo(
            "Notice: no resource group is named. "
            "Set spec.provider.account.resource_group: 'olf infra deploy' on azure refuses without it."
        )
    if profile.platform_version is None:
        typer.echo(
            "Notice: nothing ties this profile to an olf release. "
            "Set spec.platform.version (for example '0.9') to pin it, so a newer olf cannot upgrade the platform."
        )
    if profile.compute_engine is ComputeEngine.SPARK:
        typer.echo("Notice: olf builds the project-code image with Spark; the published image does not install it.")


@app.command("resolve")
def resolve(
    project: str = typer.Option(..., "--project", help="Explicit writable project root."),
    json_output: bool = typer.Option(False, "--json", help="Emit the resolved topology as JSON."),
) -> None:
    """Resolve the Deployment Profile into one effective `DeploymentTopology`."""
    try:
        profile = _load(project)
        resolved_project = resolve_project(profile, os.environ)
    except (DeploymentProfileError, OSError) as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from exc

    topology = resolve_topology(profile)
    from olf.common.distribution import runtime_layout

    root = runtime_layout().distribution_root
    capacity = capacity_report(root, topology)
    nodes = {}
    if topology.provider not in (Provider.LOCAL, Provider.ONPREM):
        nodes = resolve_nodes(root, topology)
    overrides = set_overrides(os.environ, topology.provider.value)
    if json_output:
        report = {
            "project": vars(resolved_project),
            "overrides": [{"name": n, "value": v, "replaces": r} for n, v, r in overrides],
        }
        document = json.loads(topology.render_json()) | report | {"capacity": capacity}
        if nodes:
            document["cluster"]["nodes"] = {key: vars(setting) for key, setting in nodes.items()}
        typer.echo(json.dumps(document, sort_keys=True))
        return

    # An onprem cluster is the operator's own, so only the platform and artifacts phases are olf's to run.
    where = (
        f"cluster={topology.cluster_context} phases=platform,artifacts"
        if topology.cluster_context
        else f"region={topology.region}"
    )
    typer.echo(f"provider={topology.provider.value} {where} preset={topology.preset.value}")
    if topology.account:
        typer.echo(f"account={topology.account}")
    if topology.resource_group:
        typer.echo(f"resource_group={topology.resource_group} create={str(topology.create_resource_group).lower()}")
    typer.echo(f"platform: {topology.platform_version or 'unpinned'}")
    typer.echo(
        f"engines: query={topology.query_engine.value} compute={topology.compute_engine.value} "
        f"maintenance={topology.maintenance_engine.value}"
    )
    typer.echo(f"sizes: storage={topology.storage_size.value} jobs={topology.jobs_size.value}")
    if topology.provider not in (Provider.LOCAL, Provider.ONPREM):
        typer.echo(f"kubernetes: {topology.kubernetes_version}")
    if nodes:
        settings = (
            f"{key}={'unset' if setting.value is None else setting.value} ({setting.source})"
            for key, setting in nodes.items()
        )
        typer.echo(f"nodes: {' '.join(settings)}")
    services, total, largest = capacity["services"], capacity["total"], capacity["largest_pod"]
    typer.echo(
        f"requests: services cpu={cpus(services['cpu'])} memory={gib(services['memory'])}; with one run pod and "
        f"Floe Job per enabled stage cpu={cpus(total['cpu'])} memory={gib(total['memory'])}; "
        f"volumes={gib(total['volume'])}"
    )
    typer.echo(
        f"largest pod: {largest['name']} cpu={cpus(largest['cpu'])} memory={gib(largest['memory'])}"
        + (f" ({largest['stage']})" if largest["stage"] else "")
    )
    if pool := capacity["pool"]:
        typer.echo(
            f"pool: {pool['count']} x {pool['node_type']} cpu={cpus(pool['cpu'] * pool['count'])} "
            f"memory={gib(pool['memory'] * pool['count'])}"
        )
    if topology.access is not None:
        typer.echo(f"portal: {'on' if topology.access.portal_enabled else 'off'}")
    observability = topology.observability
    typer.echo(
        f"observability: archive_retention_days={observability.archive_retention_days} "
        f"log_search={observability.search_enabled} metrics={observability.metrics_enabled} "
        f"grafana={observability.grafana_enabled} alert_receivers={len(observability.alert_receivers)}"
    )
    for stage in topology.stages:
        typer.echo(
            f"  {stage.name.value}: enabled={stage.enabled} "
            f"analytics={stage.capabilities.analytics} governance={stage.capabilities.governance}"
            + (f" query={stage.query_size.value}" if stage.enabled else "")
            + (f" source_egress={','.join(map(str, stage.source_egress_ports))}" if stage.source_egress_ports else "")
        )
    typer.echo(
        f"project: source={resolved_project.source} image={resolved_project.image_repository or 'provider registry'} "
        f"pull_secret={resolved_project.pull_secret_name}"
    )
    typer.echo("overrides: none" if not overrides else "overrides (developer variables set in this shell):")
    for line in format_overrides(overrides):
        typer.echo(f"  {line}")
