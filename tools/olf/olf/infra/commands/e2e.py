"""End-to-end environment validation."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

import typer

from olf.common.log import fail
from olf.infra.commands._shared import applied_runtime_environment, deployment_context, deployment_context_for_profile

app = typer.Typer(help="End-to-end environment validation.")
durability_app = typer.Typer(help="Read-only check that data survived an upgrade or a restore; launches no pipeline.")
app.add_typer(durability_app, name="durability")

_STAGE = typer.Option("", "--stage", help="Stage to read: dev, uat, or prod. Defaults to dev.")
_FILE = typer.Option("", "--file", "-f", help="Deployment Profile v1 path the deployment was created from.")
_ROOT = typer.Option("", "--project-root", help="Writable project root; defaults to the current directory.")


@app.command("run")
def e2e_run(
    env: str = typer.Option(
        "",
        "--env",
        help="Environment to validate: local, azure, aws, onprem, scaleway, or ovhcloud. Defaults to the Deployment "
        "Profile's spec.provider.type.",
    ),
    suite: str = typer.Option("", "--suite", help="Suite to run: full or smoke. Defaults to full."),
    checks: str = typer.Option(
        "all",
        "--checks",
        envvar="OLF_E2E_CHECKS",
        help="Full-suite checks: 'core' skips the drills (Polaris and Traefik restart recovery, certificate renewal, "
        "network flows and RBAC, break-glass, perimeter latency, issuer outage, secret rotation); 'all' runs them.",
    ),
    group: list[str] = typer.Option(
        [],
        "--group",
        help="Part of the full suite to run after the product pipelines; repeatable: data, access, recovery, "
        "governance, analytics, observability, logs, query, isolation or measurements. Defaults to every group. "
        "Combines with --checks.",
    ),
    stage: str = typer.Option("", "--stage", help="Stage to validate: dev, uat, or prod. Defaults to dev."),
    profile: str = typer.Option(
        "",
        "--profile",
        help="Deprecated single-DEV preset shorthand: 'full' or 'slim'. "
        "Pass the value `olf infra deploy --profile` used.",
    ),
    profile_file: str = typer.Option(
        "",
        "--file",
        "-f",
        help="Deployment Profile v1 path the deployment was created from. Omit when the project-root "
        "openlakeforge.yaml is authoritative.",
    ),
    project_root: str = typer.Option(
        "", "--project-root", help="Writable project root; defaults to the current directory."
    ),
) -> None:
    """Run end-to-end validation for a deployed OpenLakeForge environment.

    Self-sufficient: resolves and applies the provider-contract environment
    itself in-process, so `olf infra e2e run --env aws` needs
    no shell wrapper around it.

    Resolves the same installed-vs-source runtime layout `olf infra deploy` does
    (`deployment_context`) - an installed distribution's Terraform roots,
    kubeconfig, and descriptors live under `OLF_HOME`/the extracted payload,
    not the caller's current directory, so validating the deployment just
    created requires the identical path resolution `olf infra deploy` used.

    `-f` names the Deployment Profile the deployment was applied from, the
    same way `olf infra platform apply -f` and `olf infra project deploy -f` do.
    """
    from olf.common.deployment.errors import DeploymentError
    from olf.infra import e2e
    from olf.infra.e2e._shell import ENVIRONMENTS, Group

    valid_suites = {"", "full", "smoke"}
    if env and env not in ENVIRONMENTS:
        raise typer.Exit(code=fail(f"unknown --env {env!r}; expected one of: {', '.join(sorted(ENVIRONMENTS))}."))
    if checks not in {"core", "all"}:
        raise typer.Exit(code=fail(f"unknown --checks {checks!r}; expected 'core' or 'all'."))
    if suite not in valid_suites:
        raise typer.Exit(code=fail(f"unknown --suite {suite!r}; expected 'full' or 'smoke'."))

    groups = get_args(Group)
    if unknown := [name for name in group if name not in groups]:
        raise typer.Exit(code=fail(f"unknown --group {', '.join(unknown)}; expected one of: {', '.join(groups)}."))
    if group and suite == "smoke":
        raise typer.Exit(code=fail("--group selects parts of the full suite, not of --suite smoke."))

    # A v3 contract records the profile name the deployment resolved, and
    # `_parse_v3` refuses a contract whose name disagrees with the topology
    # this command resolves. `-f` is what lets a deployment driven from a
    # profile elsewhere - `olf infra platform apply -f`, `olf infra project deploy -f` -
    # be validated against that same file instead of the project root, and
    # `--profile` does the same for `olf infra deploy --profile`, whose shorthand
    # topology is named "legacy" rather than after the project profile.
    if profile and profile_file:
        raise typer.Exit(code=fail("--profile and --file are mutually exclusive."))
    if profile_file:
        context = deployment_context_for_profile(profile_file, stage=stage)
        if env and context.provider.value != env:
            raise typer.Exit(
                code=fail(f"{profile_file} targets provider {context.provider.value!r}, not --env {env!r}.")
            )
    else:
        context = deployment_context(
            env, profile=profile, namespace="", cluster_name="", project_root=project_root, stage=stage
        )
    # Without --env the profile's provider is the environment (no profile at all resolves to local).
    env = env or context.provider.value
    if env not in ENVIRONMENTS:
        raise typer.Exit(
            code=fail(f"no e2e environment for provider {env!r}; expected one of: {', '.join(sorted(ENVIRONMENTS))}.")
        )
    try:
        with applied_runtime_environment(context, env=env) as contract:
            e2e.run(
                env,
                suite=suite or None,  # type: ignore[arg-type]
                checks=checks,  # type: ignore[arg-type]
                groups=tuple(group),  # type: ignore[arg-type]  # each name was checked against Group above
                namespace=context.namespace,
                shared_namespace=context.shared_namespace,
                kube_context=contract.kube_context,
                repo_root=context.paths.repo_root,
                distribution_root=context.paths.distribution_root,
                deployment=context,
                environ=contract,
            )
    except (e2e.E2EError, DeploymentError) as exc:
        # DeploymentError covers a managed-toolchain provisioning failure
        # raised while resolving the provider-contract environment,
        # before e2e.run() (and its own E2EError-only preflight) is ever
        # reached - it must fail the same clean way, not escape as a raw
        # traceback.
        raise typer.Exit(code=fail(str(exc))) from exc


@app.command("stage-buckets")
def e2e_stage_buckets(
    stage: str = typer.Option(..., "--stage", help="Stage whose buckets to list: dev, uat, or prod."),
    layers: str = typer.Option("bronze,silver,gold", "--layers", help="Comma-separated lakehouse layers to list."),
    namespace: str = typer.Option("olf-system", "--namespace", help="Namespace of the platform's SeaweedFS."),
) -> None:
    """Print `<bucket>/<key>` -> ETag for a stage's buckets as sorted JSON.

    The nightly lists PROD's buckets before and after a promotion and diffs the
    two; promotion must copy no data. Needs a deployed local stack and the
    kube context it uses (`KUBE_CONTEXT`/`KUBECONFIG`).
    """
    import json

    from olf.common import contract_state
    from olf.common.deployment.errors import DeploymentError
    from olf.infra.e2e import E2EError
    from olf.infra.e2e._isolation import stage_bucket_objects

    # The local platform's state, unless OPENLAKEFORGE_PROVIDER_CONTRACTS_FILE
    # (the nightly exports it) points at a copy.
    context = deployment_context("local", profile="", namespace="", cluster_name="", project_root="", stage="")
    try:
        contracts = contract_state.load_provider_contracts(
            str(context.paths.platform_terraform_dir), environ=context.command_env(base=os.environ)
        )
        if contracts is None:
            raise typer.Exit(code=fail("no provider contracts found; deploy the stack first."))
        objects = stage_bucket_objects(
            contracts, stage, tuple(layer.strip() for layer in layers.split(",") if layer.strip()), namespace=namespace
        )
    except (E2EError, DeploymentError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc
    print(json.dumps(objects, indent=1, sort_keys=True))


def _run_on_local_stage(
    action: Callable[[Any], None],
    *,
    stage: str,
    profile_file: str,
    project_root: str,
    providers: tuple[str, ...] = ("local",),
) -> None:
    """Run `action` on a deployed stage. `providers` are the ones a `-f` profile may target; no profile is local."""
    from olf.common.deployment.errors import DeploymentError
    from olf.infra import e2e

    if profile_file:
        context = deployment_context_for_profile(profile_file, stage=stage)
        if context.provider.value not in providers:
            supported = ", ".join(providers)
            raise typer.Exit(
                code=fail(f"{profile_file} targets provider {context.provider.value!r}; supported: {supported}.")
            )
    else:
        context = deployment_context(
            "local", profile="", namespace="", cluster_name="", project_root=project_root, stage=stage
        )
    env = context.provider.value
    try:
        with applied_runtime_environment(context, env=env) as contract:
            action(
                e2e.connect(
                    env,
                    namespace=context.namespace,
                    shared_namespace=context.shared_namespace,
                    kube_context=contract.kube_context,
                    repo_root=context.paths.repo_root,
                    distribution_root=context.paths.distribution_root,
                    deployment=context,
                    environ=contract,
                )
            )
    except (e2e.E2EError, DeploymentError) as exc:
        raise typer.Exit(code=fail(str(exc))) from exc


def _run_durability(action: str, path: str, *, stage: str, profile_file: str, project_root: str) -> None:
    from olf.infra import e2e

    run = e2e.capture_to_file if action == "capture" else e2e.verify_file
    _run_on_local_stage(
        lambda cfg: run(cfg, Path(path)),
        stage=stage,
        profile_file=profile_file,
        project_root=project_root,
        providers=("local", "scaleway", "ovhcloud"),
    )


@durability_app.command("capture")
def durability_capture(
    output: str = typer.Option(..., "--output", help="Baseline file to write."),
    stage: str = _STAGE,
    profile_file: str = _FILE,
    project_root: str = _ROOT,
) -> None:
    """Record a stage's tables, runs, dashboards, entities, activation pointers and objects.

    The baseline holds counts, ids and names, and is refused if it holds a Secret value.
    """
    _run_durability("capture", output, stage=stage, profile_file=profile_file, project_root=project_root)


@durability_app.command("verify")
def durability_verify(
    baseline: str = typer.Option(..., "--baseline", help="Baseline file `capture` wrote."),
    stage: str = _STAGE,
    profile_file: str = _FILE,
    project_root: str = _ROOT,
) -> None:
    """Report everything the baseline held that is missing or changed; exits non-zero if anything is."""
    _run_durability("verify", baseline, stage=stage, profile_file=profile_file, project_root=project_root)


stage_drill_app = typer.Typer(
    help="Assertions between the deploys of the stage lifecycle drill: what each stage must and must not hold."
)
app.add_typer(stage_drill_app, name="stage-drill")

_PRESENT = typer.Option([], "--present", help="Stage that must have it; repeatable.")
_ABSENT = typer.Option([], "--absent", help="Stage that must not have it; repeatable.")


def _run_stage_drill_check(
    check: str, present: list[str], absent: list[str], *, stage: str, profile_file: str, project_root: str
) -> None:
    from olf.common.profile import StageName
    from olf.infra.e2e import _stage_drill

    known = {item.value for item in StageName}
    for name in (*present, *absent):
        if name not in known:
            raise typer.Exit(code=fail(f"unknown stage {name!r}; expected one of: {', '.join(sorted(known))}."))
    if not (present or absent):
        raise typer.Exit(code=fail("name at least one stage with --present or --absent."))
    run = getattr(_stage_drill, f"check_{check}")
    _run_on_local_stage(
        lambda cfg: run(cfg, present, absent), stage=stage, profile_file=profile_file, project_root=project_root
    )


@stage_drill_app.command("crawl")
def stage_drill_crawl(
    present: list[str] = _PRESENT,
    absent: list[str] = _ABSENT,
    stage: str = _STAGE,
    profile_file: str = _FILE,
    project_root: str = _ROOT,
) -> None:
    """Check the Trino crawl's Polaris credential copy (`polaris-om-creds`) and its CronJob and Jobs per stage.

    A stage with governance on must hold the Secret and the CronJob; one with it off must hold none of the Secret,
    the CronJob and the Jobs. `--stage` selects the deployment to read, not a stage to check.
    """
    _run_stage_drill_check("crawl", present, absent, stage=stage, profile_file=profile_file, project_root=project_root)


@stage_drill_app.command("namespaces")
def stage_drill_namespaces(
    present: list[str] = _PRESENT,
    absent: list[str] = _ABSENT,
    stage: str = _STAGE,
    profile_file: str = _FILE,
    project_root: str = _ROOT,
) -> None:
    """Check that each stage's namespace exists, or is gone after `--allow-stage-removal`."""
    _run_stage_drill_check(
        "namespaces", present, absent, stage=stage, profile_file=profile_file, project_root=project_root
    )


@stage_drill_app.command("principals")
def stage_drill_principals(
    present: list[str] = _PRESENT,
    absent: list[str] = _ABSENT,
    stage: str = _STAGE,
    profile_file: str = _FILE,
    project_root: str = _ROOT,
) -> None:
    """Check each stage's Polaris principals: olf-<stage>-processing, deployer-<stage>, trino-catalog-<stage>.

    A removed stage must have none of its principals (`--allow-stage-removal` revokes them); a re-enabled one
    has them again.
    """
    _run_stage_drill_check(
        "principals", present, absent, stage=stage, profile_file=profile_file, project_root=project_root
    )


@app.command("registry-pull")
def registry_pull(
    allow_public: bool = typer.Option(
        False,
        "--allow-public",
        help="Run even when the image answers an anonymous pull. The check then proves the mechanism, not that "
        "a private image is pullable.",
    ),
    static_only: bool = typer.Option(
        False,
        "--static-only",
        help="Only check the pod specs and the image's visibility; remove nothing from the nodes and launch no run.",
    ),
    stage: str = _STAGE,
    profile_file: str = _FILE,
    project_root: str = _ROOT,
) -> None:
    """Prove the stage's user-code pods pull the project image through its pull Secret.

    Reads the image from the stage's active revision and the Secret from `spec.project.image.pull_secret_ref`.
    Checks that every workload running the image, and the `dagster` ServiceAccount Floe Jobs inherit from, list the
    Secret. Unless --static-only, it then removes the image from every kind node (with no host Docker credentials),
    restarts the code locations, launches one run, and reschedules the code locations onto another node, requiring a
    real pull each time. Fails for a public image, which would pull without the Secret, unless --allow-public.
    Run it before a restore drill: it launches a run. Never prints a Secret's value.
    """
    from olf.infra.e2e._registry_pull import check

    _run_on_local_stage(
        lambda cfg: check(cfg, allow_public=allow_public, static_only=static_only),
        stage=stage,
        profile_file=profile_file,
        project_root=project_root,
    )


@app.command("secret-scan")
def secret_scan(
    paths: list[str] = typer.Option(..., "--path", help="File or directory to scan for Secret values; repeatable."),
    exclude: list[str] = typer.Option(
        [], "--exclude", help="File name to skip wherever it sits, such as the encrypted secrets.enc; repeatable."
    ),
    also_env: list[str] = typer.Option(
        [], "--also-env", help="Name of an environment variable whose value must not appear either; repeatable."
    ),
    stage: str = _STAGE,
    profile_file: str = _FILE,
    project_root: str = _ROOT,
) -> None:
    """Fail if the cluster or the given files hold the value of a platform Secret.

    Scans what `olf infra e2e run` scans (Terraform state, ConfigMaps, diagnostics and pod logs) and then the files
    under each --path. A failure names the file and the Secret, never the value. Launches no pipeline.
    """
    from olf.infra.e2e._secret_exposure import check_files_for_exposure, check_secret_exposure

    extra = {f"environment variable {name}": os.environ.get(name, "") for name in also_env}

    def scan(cfg: Any) -> None:
        check_secret_exposure(cfg)
        check_files_for_exposure(cfg, [Path(path) for path in paths], exclude=exclude, extra=extra)

    _run_on_local_stage(scan, stage=stage, profile_file=profile_file, project_root=project_root)
