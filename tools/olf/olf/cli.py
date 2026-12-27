"""The olf CLI: entrypoint for OpenLakeForge deployment tooling.

Command groups live in `olf.common.commands.*`; this module only constructs the
root Typer application, registers each group, and wires `main()`.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable

import typer
from typer.models import CommandInfo, TyperInfo

import olf
from olf.common.commands import (
    alert,
    checks,
    contracts,
    diagnostics,
    distribution,
    domain,
    images,
    init,
    layers,
    product,
    profile,
    project,
    release,
    report,
    source,
    toolchain,
)
from olf.common.moved import moved_alias
from olf.infra.commands import (
    access,
    artifacts,
    auth,
    backup,
    break_glass,
    catalog,
    dbt,
    deployment,
    e2e,
    github,
    openmetadata,
    platform,
    query,
    restore,
    secrets,
    smoke,
    superset,
)
from olf.infra.commands import alerts as infra_alerts
from olf.infra.commands import diagnostics as infra_diagnostics
from olf.infra.commands import images as infra_images
from olf.infra.commands import maintenance as infra_maintenance
from olf.infra.commands import product as infra_product
from olf.infra.commands import project as infra_project
from olf.infra.commands import source as infra_source
from olf.infra.commands import state as infra_state
from olf.infra.commands import storage as infra_storage
from olf.platform import buckets as platform_buckets
from olf.platform import commands as platform_commands
from olf.platform import context as platform_context
from olf.platform import health as platform_health
from olf.platform import query as platform_query
from olf.platform import reads as platform_reads
from olf.platform import usage as platform_usage
from olf.platform import writes as platform_writes

app = typer.Typer(
    name="olf",
    help="OpenLakeForge deployment tooling.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
infra_app = typer.Typer(
    help="Commands that need cluster or cloud permissions.",
    no_args_is_help=True,
)


def _moved_command(info: CommandInfo, path: str) -> CommandInfo:
    assert info.callback is not None
    alias = copy.copy(info)
    alias.hidden = True
    name = info.name or typer.main.get_command_name(info.callback.__name__)
    alias.callback = moved_alias(info.callback, f"olf infra {path} {name}")
    return alias


def _moved_group(info: TyperInfo, path: str) -> TyperInfo:
    alias = copy.copy(info)
    alias.hidden = True
    assert info.typer_instance is not None
    name = info.name or info.typer_instance.info.name
    alias.typer_instance = _moved_typer(info.typer_instance, f"{path} {name}")
    return alias


def _moved_typer(group: typer.Typer, path: str) -> typer.Typer:
    alias = copy.copy(group)
    alias.registered_commands = [_moved_command(c, path) for c in group.registered_commands]
    alias.registered_groups = [_moved_group(g, path) for g in group.registered_groups]
    return alias


def _infra_group(group: typer.Typer, name: str, *, common: typer.Typer | None = None) -> None:
    """Register an infra group under `olf infra` and at its pre-2b top-level path.

    The old path is a hidden alias that warns on stderr and then runs the same
    callback. When `common` also owns commands in that group (`project
    validate`), the old path is the common group with the infra commands added
    hidden, since Typer cannot merge two apps registered under one name.
    """
    infra_app.add_typer(group, name=name)
    legacy = _moved_typer(group, name)
    if common is None:
        app.add_typer(legacy, name=name, hidden=True)
        return
    legacy.info = common.info
    # A name the common group owns is its command, never an alias to the infra one (ADR 0020's exceptions).
    owned = {info.name for info in common.registered_commands}
    legacy.registered_commands = [
        *common.registered_commands,
        *(info for info in legacy.registered_commands if info.name not in owned),
    ]
    legacy.registered_groups = [*common.registered_groups, *legacy.registered_groups]
    app.add_typer(legacy, name=name)


def _infra_command(name: str, callback: Callable[..., None]) -> None:
    infra_app.command(name)(callback)
    app.command(name, hidden=True)(moved_alias(callback, f"olf infra {name}"))


# `domain` and `product` are common groups whose `new` scaffolds; their `list` is a platform read of what the
# deployment governs, as the signed-in person. Added before the groups are registered: `_infra_group` copies the
# common group's commands when it runs.
domain.app.command("list")(platform_reads.domain_list)
product.app.command("list")(platform_reads.product_list)
product.app.command("context")(platform_context.product_context)
platform_context.glossary_app.command("search")(platform_context.glossary_search)
platform_context.glossary_app.command("show")(platform_context.glossary_show)
platform_context.metric_app.command("list")(platform_context.metric_list)
platform_context.metric_app.command("show")(platform_context.metric_show)
# `report import|export` are platform commands through the API, the second exception ADR 0020 names after
# `olf query`: their pre-2b aliases to `olf infra report import|export` end, and the infra commands stay there.
report.app.command("import")(platform_writes.report_import)
report.app.command("export")(platform_writes.report_export)

app.add_typer(infra_app, name="infra")

app.add_typer(checks.app, name="check")
app.add_typer(distribution.app, name="distribution")
app.add_typer(layers.app, name="layers")
app.add_typer(release.app, name="release")
app.add_typer(source.app, name="source")
app.add_typer(domain.app, name="domain")
app.add_typer(platform_context.glossary_app, name="glossary")
app.add_typer(platform_context.metric_app, name="metric")
app.add_typer(alert.app, name="alert")
app.add_typer(profile.app, name="profile")
app.add_typer(toolchain.app, name="toolchain")

_infra_group(access.app, "access")
_infra_group(github.app, "github")
_infra_group(secrets.app, "secrets")
app.add_typer(contracts.app, name="contracts")
_infra_group(dbt.app, "dbt")
_infra_group(infra_diagnostics.app, "diagnostics", common=diagnostics.app)
_infra_group(infra_images.app, "images", common=images.app)
_infra_group(catalog.app, "catalog")
_infra_group(artifacts.app, "artifacts")
_infra_group(auth.app, "auth")
_infra_group(superset.app, "superset")
_infra_group(superset.report_app, "report", common=report.app)
# `report validate` moved from infra to common. Added after
# `_infra_group` copied the group, so only `olf infra report` gains the alias.
superset.report_app.command("validate", hidden=True)(moved_alias(report.validate, "olf report validate"))
_infra_group(openmetadata.app, "openmetadata")
_infra_group(e2e.app, "e2e")
_infra_group(smoke.app, "smoke")
_infra_group(infra_product.app, "product", common=product.app)
_infra_group(infra_project.app, "project", common=project.app)
_infra_group(platform.app, "platform")
# Born after the 2b move: there is no pre-2b top-level path to alias.
infra_app.add_typer(infra_source.app, name="source")
infra_app.add_typer(infra_alerts.app, name="alerts")
infra_app.add_typer(infra_maintenance.app, name="maintenance")
infra_app.add_typer(infra_state.app, name="state")
infra_app.add_typer(infra_storage.app, name="storage")

_infra_command("deploy", deployment.deploy)
_infra_command("plan", deployment.plan)
_infra_command("doctor", deployment.doctor)
_infra_command("destroy", deployment.destroy)
_infra_command("status", deployment.status)
_infra_command("forward", deployment.forward)
_infra_command("break-glass", break_glass.break_glass_command)
infra_app.command("restore")(restore.restore)
infra_app.command("query")(query.query)
# Born after the 2b move: there is no pre-2b top-level path to alias.
infra_app.command("backup")(backup.backup)
app.command("init")(init.initialize)
# A person's own queries (ADR 0019); `olf infra query` keeps the workload path. The pre-2b alias
# `olf query` -> `olf infra query` ends here, the one exception ADR 0020 names.
app.command("query")(platform_query.query)
app.command("login")(platform_commands.login)
app.command("whoami")(platform_commands.whoami)
app.command("logout")(platform_commands.logout)
# Platform reads, each a client of the platform API (ADR 0021).
platform_reads.jobs_app.command("usage")(platform_usage.jobs_usage)
app.add_typer(platform_reads.jobs_app, name="jobs")
app.command("health")(platform_health.health)
app.add_typer(platform_health.pipelines_app, name="pipelines")
platform_reads.runs_app.command("launch")(platform_writes.runs_launch)
app.add_typer(platform_reads.runs_app, name="runs")
app.add_typer(platform_buckets.bucket_app, name="bucket")
app.command("logs")(platform_reads.logs)


@app.callback()
def _root() -> None:
    """OpenLakeForge deployment tooling."""


@app.command()
def version(
    json_output: bool = typer.Option(False, "--json", help="Render package and payload identity as JSON."),
) -> None:
    """Print the tooling and active distribution version."""
    if not json_output:
        typer.echo(olf.__version__)
        return
    from olf.common.commands.distribution import version_payload
    from olf.common.distribution import DistributionError

    try:
        payload = json.loads(version_payload())
    except DistributionError as exc:
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps({"package_version": olf.__version__, **payload}, sort_keys=True))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
