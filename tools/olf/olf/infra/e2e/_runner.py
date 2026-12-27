"""E2E configuration/runner: environment setup, suite dispatch, and the
full-suite assertion inventory.

Composition root of the `olf.infra.e2e` package -- it is the only submodule that
imports from every capability module, to sequence them into `run()`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from openlakeforge_core import inventory_for

from olf.common import log
from olf.common.contract_state import contract_terraform_dir
from olf.common.project import ProjectSpec
from olf.infra.dagster_jobs import launch_and_poll_dagster_jobs
from olf.infra.e2e._alerts import check_alert_delivery
from olf.infra.e2e._artifacts import check_ops_artifacts
from olf.infra.e2e._assertions import (
    check_openmetadata_assets,
    check_openmetadata_crawled_descriptions,
    check_openmetadata_drift,
    check_openmetadata_product_sla,
    check_openmetadata_redeploy_is_idempotent,
    check_superset_dashboards,
)
from olf.infra.e2e._break_glass import check_break_glass
from olf.infra.e2e._context import check_context_reads
from olf.infra.e2e._credential_preservation import check_credential_preservation
from olf.infra.e2e._duckdb import DUCKDB_CHECKS, duckdb_selected
from olf.infra.e2e._duckdb_limits import DUCKDB_LIMIT_CHECKS
from olf.infra.e2e._duckdb_security import DUCKDB_SECURITY_CHECKS
from olf.infra.e2e._exit_chain import (
    check_drift_reports_stale_and_deletes_nothing,
    check_exit_chain,
    check_human_edits_survive_a_redeploy,
    check_stage_governance_isolation,
    check_stopped_schedule_is_not_applicable,
)
from olf.infra.e2e._glossary import check_glossary_publication
from olf.infra.e2e._gold_conformance import check_gold_conformance, check_gold_killed_build
from olf.infra.e2e._health import check_pods_ready
from olf.infra.e2e._ingress import (
    check_certificate_renewal,
    check_portal_lists_routes,
    check_signed_out_page,
    check_traefik_restart_recovery,
)
from olf.infra.e2e._isolation import check_stage_isolation
from olf.infra.e2e._issuer_outage import check_issuer_outage
from olf.infra.e2e._layers import Layer, configured_layers
from olf.infra.e2e._log_collector import check_collector_restart, check_short_lived_pod_output
from olf.infra.e2e._log_delivery import check_delivery_signals_follow_an_outage, check_spool_limit_is_the_loss_point
from olf.infra.e2e._log_footprint import check_collection_footprint
from olf.infra.e2e._log_retention import check_archive_retention
from olf.infra.e2e._maintenance import check_iceberg_maintenance
from olf.infra.e2e._metrics import check_metrics_cardinality, check_metrics_off, check_metrics_reads
from olf.infra.e2e._metrics_drills import check_metrics_footprint, check_metrics_outage
from olf.infra.e2e._network import check_network_and_rbac
from olf.infra.e2e._owners import check_openmetadata_owners
from olf.infra.e2e._perimeter import check_perimeter
from olf.infra.e2e._perimeter_latency import check_perimeter_latency
from olf.infra.e2e._preflight import check_aws_provider_contracts, check_aws_storage_and_glue
from olf.infra.e2e._profiling import check_openmetadata_profiles
from olf.infra.e2e._quality_evidence import check_real_quality_evidence
from olf.infra.e2e._quality_publication import check_quality_publication
from olf.infra.e2e._quality_writer import check_quality_writer_permissions
from olf.infra.e2e._rotation import check_secret_rotation
from olf.infra.e2e._run_drilldown import check_failed_run_drilldown
from olf.infra.e2e._secret_exposure import check_secret_exposure
from olf.infra.e2e._semantic import check_openmetadata_semantic_publication
from olf.infra.e2e._shell import (
    ENVIRONMENTS,
    Checks,
    E2EConfig,
    E2EError,
    Environment,
    Group,
    Suite,
    _run,
    _run_retry,
    cfg_environ,
    load_provider_contracts_or_raise,
    terraform_output,
    terraform_output_json,
)
from olf.infra.e2e._silver_serialization import check_silver_writes_serialized
from olf.infra.e2e._sla import check_sla_compliance
from olf.infra.e2e._storage_report import check_storage_report
from olf.infra.e2e._token_lifetime import check_gold_outlasts_polaris_token
from olf.infra.e2e._trino import (
    check_catalog_namespaces,
    check_polaris_restart_recovery,
    check_trino_catalog,
    check_trino_product_tables_and_marts,
    check_trino_tables_and_marts,
)
from olf.infra.e2e._upload_cleanup import check_upload_cleanup
from olf.infra.e2e._walkthrough import check_operator_journey_screenshots
from olf.infra.k8s import _kubectl_executable


@dataclass(frozen=True)
class FullAssertion:
    """One full-suite assertion and the optional platform layer it needs."""

    label: str
    check: Callable[[E2EConfig], None]
    # None runs whichever groups are selected: what every group needs, and the scan for leaked credentials.
    group: Group | None
    layer: Layer | None = None
    tier: Literal["core", "drill"] = "core"


def connect(
    env: Environment,
    *,
    suite: Suite | None = None,
    checks: Checks = "all",
    groups: tuple[Group, ...] = (),
    namespace: str = "olf-dev",
    shared_namespace: str = "",
    kube_context: str = "",
    repo_root: Path | None = None,
    distribution_root: Path | None = None,
    deployment: Any = None,
    environ: Mapping[str, str],
) -> E2EConfig:
    """The config for a run, with its tools checked and its kube context ready."""
    cfg = prepare_config(
        env,
        suite=suite,
        namespace=namespace,
        shared_namespace=shared_namespace,
        kube_context=kube_context,
        repo_root=repo_root,
        distribution_root=distribution_root,
        environ=environ,
    )
    cfg = dataclasses.replace(cfg, deployment=deployment, checks=checks, groups=groups)
    check_commands(cfg)
    kubeconfig = configure_kubeconfig(cfg)
    # kubectl does not expand "~": checks run with cfg.environ, so it carries the resolved path.
    # The context of a remote-state cloud may come from the foundation: helpers that read only cfg.environ need it too.
    resolved = {}
    if cfg.spec.kube_cloud in _REMOTE_FOUNDATION_CLOUDS and not environ.get("KUBE_CONTEXT"):
        resolved["KUBE_CONTEXT"] = cfg.kube_context
    cfg = dataclasses.replace(cfg, environ={**environ, **resolved, "KUBECONFIG": str(kubeconfig)})
    prepare_kube_context(cfg, kubeconfig)
    return cfg


def run(
    env: Environment,
    *,
    suite: Suite | None = None,
    checks: Checks = "all",
    groups: tuple[Group, ...] = (),
    namespace: str = "olf-dev",
    shared_namespace: str = "",
    kube_context: str = "",
    repo_root: Path | None = None,
    distribution_root: Path | None = None,
    deployment: Any = None,
    profile_file: Path | None = None,
    environ: Mapping[str, str],
) -> None:
    cfg = connect(
        env,
        suite=suite,
        checks=checks,
        groups=groups,
        namespace=namespace,
        shared_namespace=shared_namespace,
        kube_context=kube_context,
        repo_root=repo_root,
        distribution_root=distribution_root,
        deployment=deployment,
        environ=environ,
    )
    cfg = dataclasses.replace(cfg, profile_file=profile_file)
    check_pods_ready(cfg)
    if cfg.suite == "smoke":
        run_smoke(cfg)
    else:
        # An unapplied root leaves the gates to the environment table; a broken
        # named contract file (ProviderContractError) fails closed.
        with contextlib.suppress(E2EError):
            cfg = dataclasses.replace(cfg, provider_contracts=load_provider_contracts_or_raise(cfg))
        if cfg.spec.smoke_preflight:
            run_smoke(cfg)
        run_full(cfg)
    log.info(f"{cfg.env.capitalize()} OpenLakeForge {cfg.suite} e2e validation passed.")


def default_suite(_env: Environment) -> Suite:
    return "full"


def prepare_config(
    env: Environment,
    *,
    suite: Suite | None,
    namespace: str,
    kube_context: str,
    shared_namespace: str = "",
    repo_root: Path | None,
    distribution_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> E2EConfig:
    """`repo_root` (descriptor discovery, Superset report dirs) and
    `distribution_root` (foundation/contract Terraform roots) are distinct:
    an installed distribution's writable project root defaults to the
    bundled demo, while its Terraform roots live in the read-only payload
    extracted under `OLF_HOME` - they only coincide in source-mode
    checkouts, where `distribution_root` defaults to `repo_root`.
    """
    source = os.environ if environ is None else environ
    legacy_project_root = source.get("OPENLAKEFORGE_REPO_ROOT", ".")
    default_project_root = Path(source.get("OPENLAKEFORGE_PROJECT_ROOT", legacy_project_root))
    default_distribution_root = Path(source.get("OLF_DISTRIBUTION_ROOT", default_project_root))
    project = ProjectSpec(
        root=repo_root or default_project_root,
        distribution_root=distribution_root or repo_root or default_distribution_root,
    )
    root = project.root
    dist_root = project.distribution_root
    actual_suite = suite or default_suite(env)
    inventory = inventory_for(root)
    spec = ENVIRONMENTS.get(env)
    if spec is None:
        raise E2EError(f"unsupported e2e environment: {env}")
    kube_context = kube_context or source.get("KUBE_CONTEXT", spec.default_context(source, None))
    if not kube_context and spec.name == "onprem":
        raise E2EError("onprem e2e needs the profile's spec.provider.cluster.context; run it with -f <profile>.")
    if not kube_context and spec.kube_cloud in _REMOTE_FOUNDATION_CLOUDS:
        kube_context = terraform_output(
            dist_root / spec.foundation, "kube_context", environ=_foundation_environ(spec.kube_cloud, source)
        )
    return E2EConfig(
        env=env,
        suite=actual_suite,
        namespace=namespace,
        shared_namespace=shared_namespace,
        kube_context=kube_context,
        repo_root=root,
        distribution_root=dist_root,
        foundation_terraform_dir=dist_root / spec.foundation,
        contract_terraform_dir=contract_terraform_dir(source, dist_root / spec.contract),
        inventory=inventory,
        environ=environ,
        aws_region=source.get("AWS_REGION") if spec.aws_region else None,
        dagster_local_port=int(source.get("DAGSTER_LOCAL_PORT", "13000")),
        superset_local_port=int(source.get("SUPERSET_LOCAL_PORT", "18088")),
        openmetadata_local_port=int(source.get("OPENMETADATA_LOCAL_PORT", "18585")),
        seaweedfs_local_port=int(source.get("SEAWEEDFS_LOCAL_PORT", "19000")) if spec.seaweedfs else None,
    )


def check_commands(cfg: E2EConfig) -> None:
    from olf.common.deployment.errors import ExecutableNotFoundError, ToolchainError
    from olf.common.tooling.resolver import build_resolver

    missing: list[str] = []
    resolver = build_resolver(environ=cfg.environ)
    for managed_tool in ("kubectl", "terraform"):
        try:
            resolver.resolve(managed_tool)
        except ExecutableNotFoundError:
            missing.append(managed_tool)
        except ToolchainError as exc:
            # A managed tool that couldn't be provisioned (bad digest,
            # broken download, unwritable cache) is a different failure
            # from "not found", but `olf infra e2e run` only catches E2EError -
            # surface it there too, with the actionable reason, instead of
            # letting it escape as a raw traceback.
            missing.append(f"{managed_tool} ({exc})")

    if missing:
        raise E2EError(f"missing required command(s): {', '.join(missing)}")


_REMOTE_FOUNDATION_CLOUDS = ("scaleway", "ovhcloud")


def _foundation_environ(provider: str, environ: Mapping[str, str]) -> dict[str, str]:
    """The foundation is in remote state: reading it needs the state bucket's keys too."""
    from olf.common.terraform_state import backend_credentials

    return {**environ, **backend_credentials(provider, environ)}


def prepare_kube_context(cfg: E2EConfig, kubeconfig: Path) -> None:
    if cfg.spec.reuse_ready_context and kube_context_is_ready(cfg.kube_context, environ=cfg.environ):
        return

    if cfg.spec.kube_cloud == "azure":
        if cfg.foundation_terraform_dir is None:
            raise E2EError("Azure e2e requires a foundation Terraform directory.")
        resource_group = terraform_output(cfg.foundation_terraform_dir, "resource_group_name", environ=cfg.environ)
        cluster_name = terraform_output(cfg.foundation_terraform_dir, "cluster_name", environ=cfg.environ)
        from olf.infra.tooling.azure import AzureSdk

        AzureSdk().aks_get_credentials(
            cluster_name,
            resource_group=resource_group,
            kubeconfig_path=kubeconfig,
            overwrite=True,
            env=cfg.environ,
        )
    elif cfg.spec.kube_cloud == "aws":
        if cfg.foundation_terraform_dir is None:
            raise E2EError("AWS e2e requires a foundation Terraform directory.")
        region = terraform_output(cfg.foundation_terraform_dir, "aws_region", environ=cfg.environ)
        cluster_name = terraform_output(cfg.foundation_terraform_dir, "cluster_name", environ=cfg.environ)
        from olf.infra.tooling.aws import AwsSdk

        AwsSdk().eks_update_kubeconfig(
            cluster_name, region=region, kubeconfig_path=kubeconfig, alias=cfg.kube_context, env=cfg.environ
        )
    elif cfg.spec.kube_cloud == "scaleway":
        if cfg.foundation_terraform_dir is None:
            raise E2EError("Scaleway e2e requires a foundation Terraform directory.")
        from olf.common.tooling.toolkit import Toolkit
        from olf.infra.deployment.cloud.backend import FoundationFacts
        from olf.infra.deployment.cloud.scaleway import ScalewayBackend

        environ = _foundation_environ("scaleway", cfg_environ(cfg))
        foundation = cfg.foundation_terraform_dir
        foundation_context = terraform_output(foundation, "kube_context", environ=environ)
        # The backend writes the kubeconfig from the API: the facts name the cluster and its region.
        ScalewayBackend(environ).update_kubeconfig(
            Toolkit.default(),
            FoundationFacts(
                cluster_name=terraform_output(foundation, "cluster_name", environ=environ),
                kube_context=foundation_context,
                project_code_repository="",
                scaleway_region=terraform_output_json(foundation, "foundation_contract", environ=environ)["region"],
            ),
            kubeconfig_path=kubeconfig,
            env=environ,
        )
        _select_context(kubeconfig, foundation_context, cfg.kube_context)
    elif cfg.spec.kube_cloud == "ovhcloud":
        if cfg.foundation_terraform_dir is None:
            raise E2EError("OVHcloud e2e requires a foundation Terraform directory.")
        from olf.common.tooling.toolkit import Toolkit
        from olf.infra.deployment.cloud.ovhcloud import OvhcloudBackend

        environ = _foundation_environ("ovhcloud", cfg_environ(cfg))
        tools, backend = Toolkit.default(), OvhcloudBackend(environ)
        # The foundation publishes the kubeconfig as a sensitive output; the backend writes it, mode 0600.
        facts = backend.resolve_foundation_facts(
            tools, foundation_terraform_dir=cfg.foundation_terraform_dir, env=environ
        )
        backend.update_kubeconfig(tools, facts, kubeconfig_path=kubeconfig, env=environ)
        _select_context(kubeconfig, facts.kube_context, cfg.kube_context)
    _run_retry(
        [_kubectl_executable(cfg.environ), "cluster-info", "--context", cfg.kube_context],
        capture=True,
        attempts=6,
        delay=5,
        env=cfg.environ,
    )


def _select_context(kubeconfig: Path, foundation_context: str, wanted: str) -> None:
    if wanted == foundation_context:
        return
    # The foundation's name only located the cluster; the run selects its own.
    import yaml

    document = yaml.safe_load(kubeconfig.read_text(encoding="utf-8"))
    for context in document["contexts"]:
        if context["name"] == foundation_context:
            context["name"] = wanted
    document["current-context"] = wanted
    # Rewritten in place: the file keeps the 0600 the backend created it with.
    kubeconfig.write_text(yaml.safe_dump(document), encoding="utf-8")


def configure_kubeconfig(cfg: E2EConfig) -> Path:
    source = os.environ if cfg.environ is None else cfg.environ
    provider_override = source.get(f"{cfg.env.upper()}_KUBECONFIG_PATH")
    # These clouds' kubeconfig is written whole, so it never goes into a file the operator selected with KUBECONFIG.
    configured_path = (
        provider_override
        if cfg.spec.kube_cloud in _REMOTE_FOUNDATION_CLOUDS
        else source.get("KUBECONFIG") or provider_override
    )
    kubeconfig = (
        Path(configured_path).expanduser()
        if configured_path
        else cfg.repo_root / ".tmp/kubeconfigs" / f"{cfg.env}.yaml"
    )
    kubeconfig = kubeconfig.resolve()
    kubeconfig.parent.mkdir(parents=True, exist_ok=True)
    return kubeconfig


def kube_context_is_ready(kube_context: str, *, environ: Mapping[str, str] | None = None) -> bool:
    try:
        _run([_kubectl_executable(environ), "cluster-info", "--context", kube_context], capture=True, env=environ)
    except E2EError:
        return False
    return True


def run_smoke(cfg: E2EConfig) -> None:
    if cfg.spec.smoke_preflight:
        check_aws_provider_contracts(cfg)
        check_aws_storage_and_glue(cfg)
    check_trino_catalog(cfg)
    check_catalog_namespaces(cfg)
    if cfg.spec.kind_drills:
        product = cfg.inventory.default_product
        log.step(f"Running smoke path for descriptor-selected product {product.id}...")
        # The product reads other products' public models, which only their own jobs build.
        needed = {product.id}
        pending = [product.id]
        while pending:
            for producer in cfg.inventory.product_dependencies.producers_by_consumer.get(pending.pop(), ()):
                if producer not in needed:
                    needed.add(producer)
                    pending.append(producer)
        launch_and_poll_dagster_jobs(
            cfg, products=tuple(candidate for candidate in cfg.inventory.products if candidate.id in needed)
        )
        check_trino_product_tables_and_marts(cfg, product)
        check_real_quality_evidence(cfg, product)
    # Slim is the profile that turns metrics off (ADR 0024); it does nothing on a deployment that has them.
    if cfg.spec.kind_drills or cfg.spec.ops_services:
        check_metrics_off(cfg)


def run_full(cfg: E2EConfig) -> None:
    enabled_layers = configured_layers(cfg)
    selected: list[FullAssertion] = []
    skipped: list[str] = []
    for assertion in full_assertions(cfg):
        if cfg.groups and assertion.group is not None and assertion.group not in cfg.groups:
            skipped.append(assertion.label)
            continue
        if assertion.tier == "drill" and cfg.checks == "core":
            skipped.append(assertion.label)
            log.info(f"Skipping {assertion.label}: drill, run with --checks all.")
            continue
        if assertion.layer is not None and not enabled_layers[assertion.layer]:
            skipped.append(assertion.label)
            log.info(f"Skipping {assertion.label}: {assertion.layer} layer is disabled.")
            continue
        selected.append(assertion)
    # Checked before the pipelines run: a group left empty here would otherwise pass. A check whose own component is
    # off (metrics, a second stage) still counts: it alone knows, and logs that it skips.
    if empty := [group for group in cfg.groups if all(assertion.group != group for assertion in selected)]:
        raise E2EError(
            f"no check of group {', '.join(empty)} runs on this deployment with --checks {cfg.checks}: "
            "its component is not deployed, or it holds only drills, which need --checks all"
        )
    for assertion in selected:
        try:
            assertion.check(cfg)
        except Exception:
            # A failed run is when logs and diagnostics are most likely to hold a leaked value.
            if cfg.spec.kind_drills and assertion.check is not check_secret_exposure:
                _scan_after_failure(cfg)
            raise
    if skipped:
        log.info("Skipped e2e assertions: " + ", ".join(skipped))


def _scan_after_failure(cfg: E2EConfig) -> None:
    """Best effort: the assertion failure is what the run reports, so a scan problem is only logged."""
    try:
        check_secret_exposure(cfg)
    except Exception as exc:
        log.error(f"Exposure scan after the failed assertion: {exc}")


def _publishes(cfg: E2EConfig, what: Literal["routes", "perimeter", "portal"]) -> bool:
    """Whether the contract publishes routes, an enabled perimeter or the portal route.

    With no contract read, the table's expectation."""
    if cfg.provider_contracts is None:
        return cfg.spec.ingress
    access = cfg.provider_contracts["shared"]["access"]
    if what == "routes":
        return "routes" in access
    if what == "portal":
        return "shared/portal" in access.get("routes", {})
    return bool((access.get("perimeter") or {}).get("enabled"))


def full_assertions(cfg: E2EConfig) -> tuple[FullAssertion, ...]:
    """Return the full-suite assertion inventory for the deployed profile."""
    assertions = [
        FullAssertion("Polaris namespaces", check_catalog_namespaces, None),
        FullAssertion("Dagster product pipelines", launch_and_poll_dagster_jobs, None),
        FullAssertion("Silver and Gold tables", check_trino_tables_and_marts, "data"),
        FullAssertion("shared Silver tables written serially", check_silver_writes_serialized, "data"),
        FullAssertion("Silver and Gold maintenance", check_iceberg_maintenance, "data"),
        FullAssertion("storage report against a direct listing", check_storage_report, "data"),
        FullAssertion("Gold build past the Polaris token lifetime", check_gold_outlasts_polaris_token, "data"),
        FullAssertion("Gold engine types and schema evolution", check_gold_conformance, "data"),
    ]
    drills = cfg.spec.kind_drills
    routes = _publishes(cfg, "routes")
    portal = _publishes(cfg, "portal")
    # Sign-in, the issuer-outage drill and rotation land on the portal route, which a portal-off profile does not have.
    perimeter = _publishes(cfg, "perimeter") and portal
    if drills:
        assertions.append(
            FullAssertion("Polaris restart recovery", check_polaris_restart_recovery, "recovery", tier="drill")
        )
        assertions.append(
            FullAssertion("Traefik restart recovery", check_traefik_restart_recovery, "recovery", tier="drill")
        )
        assertions.append(
            FullAssertion("route certificate renewal", check_certificate_renewal, "recovery", tier="drill")
        )
    if cfg.spec.network_policy:
        assertions.append(
            FullAssertion("network flows and service-account RBAC", check_network_and_rbac, "access", tier="drill")
        )
    if routes and portal:
        assertions.append(FullAssertion("landing page routes", check_portal_lists_routes, "access"))
    elif routes:
        assertions.append(FullAssertion("signed-out page", check_signed_out_page, "access"))
    if perimeter:
        assertions.append(FullAssertion("identity sign-in and perimeter role decisions", check_perimeter, "access"))
    if drills:
        assertions.append(FullAssertion("recorded break-glass access", check_break_glass, "access", tier="drill"))
    if perimeter:
        assertions.append(
            FullAssertion(
                "perimeter dashboard latency", check_perimeter_latency, "measurements", layer="analytics", tier="drill"
            )
        )
        assertions.append(FullAssertion("issuer-outage recovery drill", check_issuer_outage, "recovery", tier="drill"))
    assertions.extend(
        [
            FullAssertion("Superset dashboards", check_superset_dashboards, "analytics", layer="analytics"),
            FullAssertion(
                "OpenMetadata governance assets", check_openmetadata_assets, "governance", layer="governance"
            ),
            FullAssertion(
                "OpenMetadata glossary publication", check_glossary_publication, "governance", layer="governance"
            ),
            FullAssertion("OpenMetadata product SLA", check_openmetadata_product_sla, "governance", layer="governance"),
            FullAssertion(
                "OpenMetadata owners, experts and reviewers",
                check_openmetadata_owners,
                "governance",
                layer="governance",
            ),
            FullAssertion(
                "OpenMetadata semantic publication",
                check_openmetadata_semantic_publication,
                "governance",
                layer="governance",
            ),
            FullAssertion(
                "OpenMetadata redeploy writes nothing",
                check_openmetadata_redeploy_is_idempotent,
                "governance",
                layer="governance",
            ),
            FullAssertion("OpenMetadata drift report", check_openmetadata_drift, "governance", layer="governance"),
            FullAssertion(
                "OpenMetadata crawled descriptions",
                check_openmetadata_crawled_descriptions,
                "governance",
                layer="governance",
            ),
            FullAssertion(
                "OpenMetadata profiles follow the policy", check_openmetadata_profiles, "governance", layer="governance"
            ),
            FullAssertion(
                "governed context through the platform API", check_context_reads, "governance", layer="governance"
            ),
            FullAssertion(
                "OpenMetadata quality publication", check_quality_publication, "governance", layer="governance"
            ),
            FullAssertion(
                "OpenMetadata quality writer permissions",
                check_quality_writer_permissions,
                "governance",
                layer="governance",
            ),
            # Before the alert drill, which overwrites the latest run's manifest with synthetic outcomes. Not gated
            # on governance: the Dagster and manifest evidence must hold without OpenMetadata too.
            FullAssertion("real run quality evidence", check_real_quality_evidence, "data"),
            # Also before the alert drill, for the same reason: the quality score is read from the same manifest.
            FullAssertion("observed SLA compliance", check_sla_compliance, "data"),
            # After the SLA read, which these extend, and before the alert drill, for the same manifest reason.
            FullAssertion("v0.7.5 exit chain", check_exit_chain, "governance", layer="governance"),
            FullAssertion(
                "stage governance isolation", check_stage_governance_isolation, "governance", layer="governance"
            ),
            FullAssertion(
                "stopped schedule reads not_applicable",
                check_stopped_schedule_is_not_applicable,
                "governance",
                layer="governance",
            ),
            FullAssertion(
                "drift reports stale and deletes nothing",
                check_drift_reports_stale_and_deletes_nothing,
                "governance",
                layer="governance",
            ),
            FullAssertion(
                "human edits survive a redeploy", check_human_edits_survive_a_redeploy, "governance", layer="governance"
            ),
            FullAssertion("ops bucket artifacts", check_ops_artifacts, "data"),
        ]
    )
    if drills:
        # Local only: the CronJob comes with the SeaweedFS module.
        assertions.append(FullAssertion("unfinished upload cleanup", check_upload_cleanup, "data"))
        # After the pipelines ran, so the run series have points; each skips when metrics are off.
        assertions.append(
            FullAssertion("metrics series through the platform API", check_metrics_reads, "observability")
        )
        assertions.append(FullAssertion("metrics labels and series budget", check_metrics_cardinality, "observability"))
        assertions.append(
            FullAssertion("metrics backend footprint", check_metrics_footprint, "measurements", tier="drill")
        )
        # Scales Prometheus to zero, so it runs after every check that reads it.
        assertions.append(
            FullAssertion("metrics outage reads unavailable", check_metrics_outage, "observability", tier="drill")
        )
        # Each waits out the collector's 5m upload_timeout, so they are drills.
        assertions.append(
            FullAssertion(
                "short-lived pod output in the log archive", check_short_lived_pod_output, "logs", tier="drill"
            )
        )
        assertions.append(
            FullAssertion("log collector restart mid-stream", check_collector_restart, "logs", tier="drill")
        )
        assertions.append(
            FullAssertion("log archive retention in the object store", check_archive_retention, "logs", tier="drill")
        )
        assertions.append(
            FullAssertion(
                "log collector footprint at three log rates", check_collection_footprint, "measurements", tier="drill"
            )
        )
    if drills:
        assertions.append(FullAssertion("alert notifications reach a receiver", check_alert_delivery, "observability"))
        # After the alert drill, whose quality case needs the product's latest run to be a success: this one leaves a
        # failed run as the latest, for the screenshots that follow to show.
        assertions.append(
            FullAssertion(
                "failed run drill-down through the platform API",
                check_failed_run_drilldown,
                "observability",
                tier="drill",
            )
        )
        assertions.append(
            FullAssertion(
                "operator journey screenshots", check_operator_journey_screenshots, "observability", tier="drill"
            )
        )
        # They cut the collector's route to the object store and flush their spools into the stage's current hour, so
        # they run after every check that reads the archive: the drill-down and the screenshots of its logs read a
        # window in that hour, and each read lists and fetches every object in it.
        assertions.append(
            FullAssertion(
                "log archive delivery signals through an outage",
                check_delivery_signals_follow_an_outage,
                "logs",
                tier="drill",
            )
        )
        assertions.append(
            FullAssertion(
                "log archive spool limit is the loss point", check_spool_limit_is_the_loss_point, "logs", tier="drill"
            )
        )
    if drills:
        # Kills the stage's Trino where that is the engine, so it runs after the data checks that query it.
        assertions.append(FullAssertion("Gold build killed mid-write", check_gold_killed_build, "data", tier="drill"))
    if duckdb_selected(cfg):
        # After the pipelines: the checks query the Gold tables they built.
        # The last two checks cut the pods' lifetime short, so every check that uses a live pod runs before them.
        checks = (*DUCKDB_CHECKS[:-2], *DUCKDB_LIMIT_CHECKS, *DUCKDB_SECURITY_CHECKS, *DUCKDB_CHECKS[-2:])
        assertions.extend(FullAssertion(label, check, "query") for label, check in checks)
    assertions.append(FullAssertion("cross-stage isolation", check_stage_isolation, "isolation"))
    if drills:
        # The scan sees only current values, so it runs before the rotation replaces the credential the whole run used.
        assertions.append(FullAssertion("identity credential exposure", check_secret_exposure, None))
        assertions.append(
            FullAssertion(
                "credential preservation across a redeploy", check_credential_preservation, "access", tier="drill"
            )
        )
    if drills and (portal or not _publishes(cfg, "perimeter")):
        assertions.append(FullAssertion("workload secret rotation", check_secret_rotation, "access", tier="drill"))
    return tuple(assertions)
