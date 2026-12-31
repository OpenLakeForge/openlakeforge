from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path
from typing import Any

import lakehouse_code
from dagster import (
    AssetKey,
    AssetOut,
    AssetSelection,
    DagsterRunStatus,
    DefaultScheduleStatus,
    Definitions,
    ExecutorDefinition,
    Failure,
    Field,
    JobDefinition,
    MetadataValue,
    Output,
    RunsFilter,
    ScheduleDefinition,
    define_asset_job,
    in_process_executor,
    job,
    multi_asset,
    op,
)
from dagster_dbt import DagsterDbtTranslator, DbtCliResource, dbt_assets
from floe_dagster.assets import load_floe_assets
from floe_dagster.definitions import build_runner_from_env
from floe_dagster.manifest import ManifestEntity
from openlakeforge_core import full_refresh_scope, inventory_for
from openlakeforge_core.job_profiles import (
    ICEBERG_MAINTENANCE_JOB,
    JOB_SIZES_ENV,
    JobSize,
    SizeCatalog,
    load_job_profiles,
    product_job_name,
)
from openlakeforge_core.maintenance import (
    MAINTENANCE_DEFAULTS,
    MAINTENANCE_LAYERS,
    MAINTENANCE_SETTINGS_ENV,
    load_maintenance_policy,
)
from openlakeforge_core.run_usage import DBT_OP_SUFFIX

from openlakeforge_runtime import gold_maintenance, iceberg_maintenance
from openlakeforge_runtime.bronze_csv import BronzeLoadResult
from openlakeforge_runtime.bronze_retry import DEFAULT_BRONZE_RETRY_ATTEMPTS, call_with_transient_retry
from openlakeforge_runtime.dbt.render_profiles import (
    IN_PROCESS_ENGINES,
    compute_engine,
    dbt_environment,
    dbt_executable,
    ensure_baked_manifest,
    resolve_profiles_dir,
)
from openlakeforge_runtime.dbt_build import (
    DbtTest,
    build_by_generation,
    dbt_tests,
    failed_nodes_in,
    generation_args,
    merge_run_results,
    model_dependencies,
    model_sources,
    upstream_models,
    without_deselected_checks,
)
from openlakeforge_runtime.floe_profile import write_profile
from openlakeforge_runtime.oom_hint import OomHintRunner, with_oom_hint
from openlakeforge_runtime.openlakeforge_logging import log_event
from openlakeforge_runtime.polaris_token import GENERATION_PAUSE_TAG, TOKEN_MINTED_MESSAGE, polaris_token_env
from openlakeforge_runtime.run_evidence import (
    _STAGE_ENV,
    _quality_manifest_hooks,
    _retaining_artifacts_on_failure,
    _upload_dbt_artifacts,
    _upload_selected_tests,
)
from openlakeforge_runtime.source_bindings import K8S_CONFIG_TAG, source_binding_tags

__all__ = [
    "ProductDefinitionSpec",
    "ProductCadence",
    "ResolvedProductInputs",
    "SourceDefinitionSpec",
    "build_gold_maintenance_definitions",
    "build_maintenance_definitions",
    "build_product_definitions",
    "build_silver_definitions",
    "build_source_definitions",
    "build_stage_schedules",
]

# The project imported as `lakehouse_code`: beside openlakeforge_runtime/ in the image, but a
# separate root when olf checks a customer project against the distribution.
_LAKEHOUSE_CODE_ROOT = Path(lakehouse_code.__file__).resolve().parent
FLOE_PROJECT = _LAKEHOUSE_CODE_ROOT / "silver" / "floe.yml"
_GOLD_ROOT = _LAKEHOUSE_CODE_ROOT / "gold"
# Names the Floe manifest, and with it each domain's op: without a name the op
# name derives from the project's path and checksum, and every contract edit
# would rename it, cutting the op off from its run history.
_FLOE_MANIFEST_NAME = "openlakeforge"

# Every dbt command renders packages.yml, which names the shared package
# through this variable; a run's `dbt build` inherits it from this process.
for _name, _value in dbt_environment().items():
    os.environ.setdefault(_name, _value)

# Every product run carries its domain under this tag, and the Dagster run queue admits one run per value
# (infra/helm/values/local/dagster.yaml, `tagConcurrencyLimits`). Products of a domain share its Silver tables, and
# each run's Floe Job overwrites the ones it reads (`write_mode: overwrite`): two at once are two concurrent Iceberg
# commits to one table, where the loser fails or replaces the winner's snapshot. The limit is per domain rather than
# per table because Floe's Job is one per domain, and it holds however many products a domain has.
SILVER_DOMAIN_TAG = "openlakeforge/silver-domain"
# The product the job loads, beside its domain: the platform API maps a job to its domain and product from these two
# definition tags, so nothing parses the job name. A job without them belongs to no product.
PRODUCT_TAG = "openlakeforge/product"

# Only PROD carries the recurring-schedule scaffold. DEV and UAT stay manual:
# the same immutable revision is deployed to every stage, so a schedule that
# merely defaulted to stopped would still be present in the DEV instance for
# someone to switch on, and the run it then launched would be a
# production-shaped daily workload against the DEV catalog.
_SCHEDULED_STAGES = frozenset({"prod"})
_DAILY_SCHEDULE_CRON = "0 3 * * *"


@dataclass(frozen=True)
class ProductCadence:
    """When a product's PROD schedule fires; `cron=None` declares the product manual-only.

    A cadence does not switch the schedule on by itself: it ships `STOPPED` unless `enabled_in_prod` is set. The
    flag sets the schedule's default status, so the repository records whether PROD is meant to run. It is not a
    lock: a status set in the Dagster UI overrides it until it is reset with Dagster's "reset to default schedule
    status" action, so the health cross-check should flag a mismatch.
    Dagster rejects an invalid cron or timezone when the definitions load, which fails `olf check project-code`.
    """

    cron: str | None = _DAILY_SCHEDULE_CRON
    timezone: str = "UTC"
    enabled_in_prod: bool = False

    def __post_init__(self) -> None:
        if self.enabled_in_prod and self.cron is None:
            raise ValueError("ProductCadence(cron=None) is manual-only, so it cannot set enabled_in_prod=True")


@dataclass(frozen=True)
class ResolvedProductInputs:
    """The assets a product's job selects, once the spec's omitted lists are filled from the project."""

    silver_inputs: tuple[str, ...]
    bronze_inputs: tuple[tuple[str, str], ...]
    gold_assets: tuple[str, ...]


@dataclass(frozen=True)
class ProductDefinitionSpec:
    """A product pipeline: `domain` and `product` are enough.

    Each list defaults to what the project already declares, and an explicit
    value wins over the default:

    - `gold_assets`: the models in the product's folder of the Gold dbt
      project (ADR 0004);
    - `silver_inputs`: the domain's Silver tables those models read;
    - `bronze_inputs`: the Bronze resource each of `silver_inputs` reads, from
      the domain's Floe entities;
    - `cadence`: the PROD schedule's cron and timezone, and whether it runs; absent means daily at 03:00 UTC, stopped.
    """

    domain: str
    product: str
    silver_inputs: tuple[str, ...] | None = None
    bronze_inputs: tuple[tuple[str, str], ...] | None = None
    gold_assets: tuple[str, ...] | None = None
    cadence: ProductCadence | None = None

    @property
    def job_name(self) -> str:
        return product_job_name(self.product)

    @property
    def dbt_project_dir(self) -> Path:
        return _LAKEHOUSE_CODE_ROOT / "gold"

    @property
    def dbt_select(self) -> str:
        # A product folder is a dbt group (ADR 0004). dagster-dbt resolves a `path:` selector
        # without the project directory, so it would match nothing.
        return f"group:{self.product}"

    def resolve(self, manifest_path: Path | None = None) -> ResolvedProductInputs:
        """The effective inputs; `manifest_path` defaults to the Gold project's baked dbt manifest."""
        manifest: dict = {}
        if self.gold_assets is None or self.silver_inputs is None:
            path = manifest_path or ensure_baked_manifest(self.dbt_project_dir)
            if not path.is_file():
                raise ValueError(
                    f"product {self.product!r}: no dbt manifest at {path}; "
                    "pass gold_assets and silver_inputs explicitly or build the dbt project's manifest"
                )
            manifest = json.loads(path.read_text())
        models = _product_models(manifest, self.product)
        gold = self.gold_assets
        if gold is None:
            gold = tuple(sorted({model["name"] for model in models}))
            if not gold:
                raise ValueError(
                    f"product {self.product!r}: the Gold dbt project has no models under models/{self.product}/"
                )
        silver = self.silver_inputs
        if silver is None:
            # Empty for a product that reads only other products' public marts through ref().
            silver = self._read_silver_tables(manifest, models)
        bronze = self.bronze_inputs
        if bronze is None:
            bronze = self._floe_bronze_inputs(silver)
        return ResolvedProductInputs(silver_inputs=tuple(silver), bronze_inputs=tuple(bronze), gold_assets=tuple(gold))

    def _read_silver_tables(self, manifest: dict, models: list[dict]) -> tuple[str, ...]:
        """The Silver the product's build reads: its models' sources, and those of the tests that run with them.

        A test runs with the product when one of its parents is a product model (eager selection, as
        `dbt_build.dbt_tests` schedules it); a relationships test can read a source no model does.
        """
        sources = manifest.get("sources", {})
        model_ids = {model.get("unique_id") for model in models} - {None}
        tests = [
            node
            for node in manifest.get("nodes", {}).values()
            if node.get("resource_type") == "test" and model_ids & set(node.get("depends_on", {}).get("nodes", ()))
        ]
        read = [
            sources[parent]
            for node in (*models, *tests)
            for parent in node.get("depends_on", {}).get("nodes", ())
            if parent in sources
        ]
        foreign = sorted(
            {f"{source['source_name']}.{source['name']}" for source in read if source["source_name"] != self.domain}
        )
        if foreign:
            raise ValueError(
                f"product {self.product!r} of domain {self.domain!r} reads {foreign}: "
                "a product reads its own domain's Silver, or another product's public mart through ref()"
            )
        return tuple(sorted({source["name"] for source in read}))

    def _floe_bronze_inputs(self, silver: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
        inventory = inventory_for(_LAKEHOUSE_CODE_ROOT)
        domain = next((candidate for candidate in inventory.domains if candidate.name == self.domain), None)
        if domain is None:
            raise ValueError(f"product {self.product!r}: the project declares no domain {self.domain!r}")
        entities = {entity.name: (entity.source, entity.resource) for entity in inventory.floe_entities(domain)}
        missing = [name for name in silver if name not in entities]
        if missing:
            raise ValueError(
                f"product {self.product!r}: dbt sources {missing} are not Floe entities of domain {self.domain!r}. "
                "A dbt source takes its Silver table's name; if the source is renamed (an `identifier:` override) "
                "or reads another table, pass silver_inputs explicitly"
            )
        return tuple(entities[name] for name in silver)


def _product_models(manifest: dict, product: str) -> list[dict]:
    """The project's own models in `models/<product>/`; a package's models are no product's.

    A model's fqn is the project name, then its folders under `models/`, then its name.
    """
    project = manifest.get("metadata", {}).get("project_name")
    return [
        node
        for node in manifest.get("nodes", {}).values()
        if node["resource_type"] == "model"
        and project in (None, node.get("package_name"))
        and len(node.get("fqn", ())) > 2
        and node["fqn"][1] == product
    ]


@dataclass(frozen=True)
class SourceDefinitionSpec:
    source: str
    resources: tuple[str, ...]
    bronze_loader: Callable[[tuple[str, ...]], dict[str, BronzeLoadResult]]
    # Retries of the loader after a transient network error (see `bronze_retry`); 0 turns them off.
    bronze_retry_attempts: int = DEFAULT_BRONZE_RETRY_ATTEMPTS


def build_source_definitions(spec: SourceDefinitionSpec) -> Definitions:
    @multi_asset(
        name=f"{spec.source}_bronze_resources",
        outs={
            resource: AssetOut(
                key=AssetKey([spec.source, resource]),
                # Subset jobs intentionally omit resources owned by the same
                # source. Dagster therefore must not require every output from
                # the shared source multi-asset on each product run.
                is_required=False,
            )
            for resource in spec.resources
        },
        group_name=spec.source,
        can_subset=True,
    )
    def bronze_resources(context):
        # A full refresh re-ingests the Bronze already landed and never
        # re-extracts, so the loader always runs incrementally. The tags are
        # still read here, before anything loads, so malformed ones fail the
        # run at its first step.
        full_refresh_scope(context.run.tags)
        previous_run_id = os.environ.get("DAGSTER_RUN_ID")
        os.environ["DAGSTER_RUN_ID"] = context.run_id
        try:
            selected = tuple(
                resource
                for resource in spec.resources
                if context.selected_output_names is None or resource in context.selected_output_names
            )
            results = call_with_transient_retry(
                lambda: spec.bronze_loader(selected),
                retries=spec.bronze_retry_attempts,
                on_retry=lambda retry, exc, delay: context.log.warning(
                    f"Bronze load of {spec.source} failed transiently ({type(exc).__name__}); "
                    f"retry {retry} of {spec.bronze_retry_attempts} in {delay:.0f} s"
                ),
            )
        finally:
            if previous_run_id is None:
                os.environ.pop("DAGSTER_RUN_ID", None)
            else:
                os.environ["DAGSTER_RUN_ID"] = previous_run_id
        for entity, result in results.items():
            log_event(
                context.log,
                message="Loaded Bronze source",
                service="dagster",
                tool="dlt",
                source=spec.source,
                dagster_run_id=context.run_id,
                entity=entity,
                asset_key=f"{spec.source}/{entity}",
                rows=result.rows,
                uri=result.uri,
            )
            yield Output(
                value=None,
                output_name=entity,
                metadata={
                    "rows": MetadataValue.int(result.rows),
                    "bronze_uri": MetadataValue.url(result.uri),
                    "source_file": MetadataValue.path(result.source_file),
                },
            )

    return Definitions(assets=[bronze_resources])


def _stage() -> str:
    return os.environ.get(_STAGE_ENV, "").strip().lower()


@cache
def _size_catalog() -> SizeCatalog | None:
    catalog = os.environ.get(JOB_SIZES_ENV)
    return SizeCatalog.from_json(catalog) if catalog else None


@cache
def _job_sizes() -> dict[str, JobSize]:
    """The size of each job `jobs.yml` sizes on this pod's stage; a job left out keeps the platform's.

    Without the catalog activation hands the pods, nothing is sized: the run would otherwise fail on a value only
    activation knows.
    """
    sizes = _size_catalog()
    if sizes is None:
        return {}
    stage = _stage()
    profiles = load_job_profiles(_LAKEHOUSE_CODE_ROOT, inventory_for(_LAKEHOUSE_CODE_ROOT))
    return {job: size for job in profiles.jobs(stage) if (size := profiles.size(job, stage, sizes)) is not None}


def _job_size(job: str) -> JobSize | None:
    """The job's size from `jobs.yml`, else the stage's `spec.jobs.size`.

    An unsized run pod would take the code server's request (`includeConfigInLaunchedRuns`)."""
    catalog = _size_catalog()
    return _job_sizes().get(job) or (catalog.sizes[catalog.default] if catalog else None)


def _run_sized(tags: dict[str, str], size: JobSize | None) -> dict[str, str]:
    """`tags` with the run pod's resources in its `dagster-k8s/config`, beside what that tag already carries."""
    if size is None:
        return tags
    config = json.loads(tags.get(K8S_CONFIG_TAG, "{}"))
    config.setdefault("container_config", {})["resources"] = size.run.kubernetes()
    return {**tags, K8S_CONFIG_TAG: json.dumps(config, sort_keys=True)}


def _product_labels(spec: ProductDefinitionSpec) -> dict[str, str]:
    """The pod labels the log collector reads a record's `domain` and `product` from."""
    return {"openlakeforge.io/domain": spec.domain, "openlakeforge.io/product": spec.product}


def _product_labelled(tags: dict[str, str], spec: ProductDefinitionSpec) -> dict[str, str]:
    """`tags` with the product's labels on the run pod, beside what its `dagster-k8s/config` already carries."""
    config = json.loads(tags.get(K8S_CONFIG_TAG, "{}"))
    config["pod_template_spec_metadata"] = {"labels": _product_labels(spec)}
    return {**tags, K8S_CONFIG_TAG: json.dumps(config, sort_keys=True)}


def _dbt_op_name(product: str) -> str:
    return f"{product}{DBT_OP_SUFFIX}"


def _executor(spec: ProductDefinitionSpec, inputs: ResolvedProductInputs) -> ExecutorDefinition:
    """One process for the whole run, or a Kubernetes Job per step when the engine computes inside the dbt step.

    In one process the steps run one after another, and the heavy work is elsewhere: Silver's in a Floe Kubernetes Job,
    Gold's in the query engine. A pod or process per step would re-import the whole code location (about 6 s) before
    its first line. Floe's own entity concurrency is unaffected: the Job reads it from the profile. dagster-floe's job
    run config would only carry it as a multiprocess setting, which the in-process executor rejects, so the job takes
    none.

    Polars, DuckDB and Spark compute inside the dbt step. In the run pod, the run would hold that memory while the Floe
    Job holds its own, so the dbt step gets a pod of its own, sized by the job's `dbt` part.
    """
    if compute_engine() not in IN_PROCESS_ENGINES:
        return in_process_executor
    from dagster_k8s import k8s_job_executor

    size = _job_size(spec.job_name)
    # Dagster gives step pods the run launcher's config but not the job's tags, so the job's own is repeated.
    config = json.loads(_run_sized(_bronze_source_binding_tags(inputs), size).get(K8S_CONFIG_TAG, "{}"))
    executor: dict[str, Any] = {
        "max_concurrent": 1,
        # A lost run pod takes its step with it, instead of leaving a build no run tracks.
        "enable_owner_references": True,
        # The NetworkPolicies select run pods by this label, and a step does a run pod's work.
        "step_k8s_config": {
            **config,
            "pod_template_spec_metadata": {
                "labels": {"app.kubernetes.io/component": "run_worker", **_product_labels(spec)}
            },
        },
    }
    if size is not None:
        # Merged over step_k8s_config by op name, so the dbt step keeps the label and the bindings.
        executor["per_step_k8s_config"] = {
            _dbt_op_name(spec.product): {"container_config": {"resources": size.dbt.kubernetes()}}
        }
    return with_oom_hint(k8s_job_executor.configured(executor), stage=_stage(), dbt_op_name=_dbt_op_name(spec.product))


@cache
def _floe_profile() -> str:
    # A Floe Job is sized by the job that launches it (dagster-floe's `job_resources`), not by its domain: the
    # domain's Silver assets are shared by every job that selects them.
    sized = {job: asdict(size.floe) for job, size in _job_sizes().items() if job != ICEBERG_MAINTENANCE_JOB}
    return str(write_profile(job_resources=sized))


def _bronze_resource(entity: ManifestEntity) -> AssetKey | None:
    # The per-resource asset Bronze lands, not dagster-floe's shared
    # `sources/<project>/<source>` key, so Silver waits for exactly its input.
    if entity.source_ref and entity.source_resource:
        return AssetKey([entity.source_ref, entity.source_resource])
    return None


def build_silver_definitions() -> Definitions:
    """Every Floe entity of the project, one subsettable asset per domain.

    Each domain's asset runs as one Kubernetes Job; a run that selects only
    some of a domain's tables passes just those entities to it. Each Silver
    table depends on the Bronze resource its entity reads (`source.ref`,
    `source.resource`).
    """
    return load_floe_assets(
        config_path=str(FLOE_PROJECT),
        profile_path=_floe_profile(),
        manifest_name=_FLOE_MANIFEST_NAME,
        runner=OomHintRunner(build_runner_from_env(), _stage()),
        register_source_assets=False,
        source_key_fn=_bronze_resource,
    )


# A setting left out here comes from the layer's entry in `maintenance.yml`, then from the default.
# The orphan delay must outlast the longest Floe Job and dbt run, since a younger unreferenced file may be an in-flight
# write's.
_MAINTENANCE_CONFIG = {
    "dry_run": Field(bool, default_value=False),
    "layers": Field([str], default_value=list(MAINTENANCE_LAYERS)),
    "compact": Field(bool, is_required=False),
    "older_than_days": Field(int, is_required=False),
    "retain_last": Field(int, is_required=False),
    "orphan_delay_days": Field(int, is_required=False),
}


def _silver_schemas() -> list[str]:
    """Each domain's Silver schema, with the prefix `gold_schemas` gives Gold's."""
    prefix = os.environ.get("OPENLAKEFORGE_CATALOG_SCHEMA_PREFIX", "")
    return [f"{prefix}{domain.silver_namespace}" for domain in inventory_for(_LAKEHOUSE_CODE_ROOT).domains]


@op(config_schema=_MAINTENANCE_CONFIG)
def maintain_iceberg(context) -> None:
    config = context.op_config
    layers = [layer for layer in MAINTENANCE_LAYERS if layer in config["layers"]]
    if not layers or set(config["layers"]) - set(MAINTENANCE_LAYERS):
        raise Failure(f"layers must name silver, gold or both, not {config['layers']}")
    # Ignoring what an older olf still sends would expire snapshots its profile promises to keep.
    sent = json.loads(os.environ.get(MAINTENANCE_SETTINGS_ENV) or "{}")
    project = load_maintenance_policy(_LAKEHOUSE_CODE_ROOT).layers
    by_hand = {key: value for key, value in config.items() if key != "layers"}
    settings = {
        layer: {**MAINTENANCE_DEFAULTS, **sent.get(layer, {}), **project.get(layer, {}), **by_hand} for layer in layers
    }
    for layer in layers:
        gold_maintenance.check_retention(settings[layer])
    engine = gold_maintenance.maintenance_engine()

    def log(message: str, fields: dict) -> None:
        log_event(context.log, message=message, service="dagster", **fields)

    def maintain(layer: str) -> list[dict]:
        schemas = _silver_schemas() if layer == "silver" else gold_maintenance.gold_schemas(_GOLD_ROOT)
        if engine == "bergman":
            return iceberg_maintenance.maintain_tables(
                gold_maintenance.open_catalog(), schemas, log=log, **settings[layer]
            )
        return gold_maintenance.maintain_tables(gold_maintenance.connect(), schemas, log=log, **settings[layer])

    results: list[dict] = []
    for layer in layers:
        try:
            results += [{"layer": layer, **result} for result in maintain(layer)]
        except Exception as error:  # the other layer is still maintained, then the run fails
            log("Iceberg maintenance failed", {"layer": layer, "error": str(error)})
            results.append({"layer": layer, "error": str(error)})
    failed = [result for result in results if "error" in result]
    summary = {
        "engine": engine,
        "dry_run": config["dry_run"],
        "tables": len([result for result in results if "table" in result]),
        "failed_tables": len(failed),
        # Left out when the engine did not count it, as Trino in a real run.
        **{
            key: sum(result.get(key, 0) for result in results)
            for key in ("expired_snapshots", "orphan_files", "orphan_bytes")
            if any(key in result for result in results)
        },
    }
    log("Maintained Iceberg tables", summary)
    metadata = {**summary, "settings": MetadataValue.json(settings), "results": MetadataValue.json(results)}
    if failed:
        # A failed step has no output to carry the metadata.
        raise Failure(f"Iceberg maintenance failed for {len(failed)} of {len(results)} tables; rerun is safe", metadata)
    context.add_output_metadata(metadata)


def _iceberg_maintenance_job() -> JobDefinition:
    @job(name=ICEBERG_MAINTENANCE_JOB, tags=_run_sized({}, _job_size(ICEBERG_MAINTENANCE_JOB)))
    def iceberg_maintenance():
        """Expire old snapshots and remove orphan files of the Silver and Gold tables; `compact` rewrites small files.

        With Bergman in this pod, or with the stack's Trino: `spec.maintenance.engine` of the Deployment Profile.
        """
        maintain_iceberg()

    return iceberg_maintenance


def build_maintenance_definitions(*, stage: str | None = None) -> Definitions:
    """The maintenance job on every stage, so a dry run can be launched anywhere; its schedule where `stage` allows.

    The schedule follows the daily scaffold's rule (`build_stage_schedules`):
    prod only, and `STOPPED` so deploying a revision never starts deletion.
    """
    maintenance_job = _iceberg_maintenance_job()
    resolved = (os.environ.get(_STAGE_ENV, "") if stage is None else stage).strip().lower()
    schedules = (
        [
            ScheduleDefinition(
                # Dagster keeps the on/off state under this name: renaming it would turn off a schedule someone enabled.
                name=f"{maintenance_job.name}_weekly",
                job=maintenance_job,
                cron_schedule=load_maintenance_policy(_LAKEHOUSE_CODE_ROOT).schedule,
                execution_timezone="UTC",
                default_status=DefaultScheduleStatus.STOPPED,
            )
        ]
        if resolved in _SCHEDULED_STAGES
        else []
    )
    return Definitions(jobs=[maintenance_job], schedules=schedules)


def build_gold_maintenance_definitions(*, stage: str | None = None) -> Definitions:
    """Deprecated and empty: `build_maintenance_definitions` covers Gold. Kept for projects that still merge it."""
    return Definitions()


def build_product_definitions(spec: ProductDefinitionSpec) -> Definitions:
    class ProductDbtTranslator(DagsterDbtTranslator):
        def get_asset_key(self, dbt_resource_props) -> AssetKey:
            if dbt_resource_props["resource_type"] == "source":
                # A Gold source is named after its domain (ADR 0004), as is the Silver asset.
                return AssetKey([dbt_resource_props["source_name"], dbt_resource_props["name"]])
            # A model of the project is keyed by the product folder it sits in, so another
            # product's public mart this product refs keeps its owner's key.
            owner = dbt_resource_props["fqn"][1] if len(dbt_resource_props.get("fqn", ())) > 2 else spec.product
            return AssetKey([owner, dbt_resource_props["name"]])

        def get_group_name(self, dbt_resource_props) -> str:
            return spec.product

        def get_metadata(self, dbt_resource_props) -> dict:
            # The manifest is parsed once for every stage, with placeholder
            # catalog and schema names; the relation it names is no stage's.
            metadata = dict(super().get_metadata(dbt_resource_props))
            metadata.pop("dagster/table_name", None)
            return metadata

    def _dbt_gold_assets(context):
        dbt = DbtCliResource(
            project_dir=str(spec.dbt_project_dir),
            profiles_dir=str(resolve_profiles_dir()),
            dbt_executable=dbt_executable(),
        )
        # Both scopes rebuild Gold: after a Bronze reload, an incremental model
        # would otherwise keep rows its rebuilt inputs no longer hold.
        full_refresh = full_refresh_scope(context.run.tags) is not None
        target_paths: list[Path] = []
        selected = {key.path[-1] for key in context.selected_asset_keys}
        manifest = json.loads(manifest_path.read_text())
        dependencies = model_dependencies(manifest, selected)
        all_tests = without_deselected_checks(
            dbt_tests(manifest, selected),
            known={key.name for key in context.assets_def.check_keys},
            selected={key.name for key in context.selected_asset_check_keys},
        )
        explicit_tests = sorted(test.unique_id for test in all_tests.values() if test.explicit)
        previous_job_name = os.environ.get("OPENLINEAGE_DBT_JOB_NAME")
        os.environ["OPENLINEAGE_DBT_JOB_NAME"] = spec.job_name
        # Before the build, so a run that dies early still says which tests it meant to run (dbt_quality).
        _upload_selected_tests(context, spec, explicit_tests)

        def build_generation(models: list[str], tests: list[DbtTest]):
            args = [
                "build",
                *(["--full-refresh"] if full_refresh else []),
                *generation_args(models, tests, dependencies, all_tests.values()),
            ]
            invocation = dbt.cli(args, context=context)
            target_paths.append(invocation.target_path)
            yield from invocation.stream()

        @contextmanager
        def generation_token():
            with polaris_token_env():
                # The e2e reads these events' times: a token's life starts here.
                context.log.info(TOKEN_MINTED_MESSAGE)
                yield

        pause = context.run.tags.get(GENERATION_PAUSE_TAG)

        def between_generations() -> None:
            context.log.info(f"Pausing {pause}s before the next generation (e2e, #1061).")
            time.sleep(float(pause or 0))

        def guarded_build():
            # Inside the retention scope: a refused run still leaves the incomplete-artifacts marker and the manifest.
            _require_upstream_products_ready(
                context.instance, spec.product, upstream_models(manifest, selected, spec.product, explicit_tests)
            )
            yield from build_by_generation(
                dependencies,
                all_tests,
                build_generation,
                generation_token,
                lambda models, tests: failed_nodes_in(target_paths[-1], models, tests),
                sources=model_sources(manifest, selected),
                between=None if pause is None else between_generations,
            )

        try:
            # A dbt process holds its token for good and Polaris lets it expire, so each generation gets its own.
            yield from _retaining_artifacts_on_failure(
                context,
                spec,
                target_paths,
                guarded_build(),
                baked_manifest=manifest_path,
            )
        finally:
            if previous_job_name is None:
                os.environ.pop("OPENLINEAGE_DBT_JOB_NAME", None)
            else:
                os.environ["OPENLINEAGE_DBT_JOB_NAME"] = previous_job_name
        if target_paths:
            _upload_dbt_artifacts(context, spec, merge_run_results(target_paths))

    _dbt_gold_assets.__name__ = _dbt_op_name(spec.product)
    manifest_path = ensure_baked_manifest(spec.dbt_project_dir)
    inputs = spec.resolve(manifest_path)
    dbt_gold_assets = dbt_assets(
        manifest=manifest_path,
        select=spec.dbt_select,
        dagster_dbt_translator=ProductDbtTranslator(),
    )(_dbt_gold_assets)

    product_pipeline = define_asset_job(
        name=spec.job_name,
        selection=(
            AssetSelection.assets(
                *[AssetKey([source, resource]) for source, resource in inputs.bronze_inputs],
                *[AssetKey([spec.domain, entity]) for entity in inputs.silver_inputs],
                *[AssetKey([spec.product, asset_name]) for asset_name in inputs.gold_assets],
            ).required_multi_asset_neighbors()
        ),
        executor_def=_executor(spec, inputs),
        tags={
            **_product_labelled(_run_sized(_bronze_source_binding_tags(inputs), _job_size(spec.job_name)), spec),
            SILVER_DOMAIN_TAG: spec.domain,
            PRODUCT_TAG: spec.product,
        },
        hooks=_quality_manifest_hooks(spec, inputs.silver_inputs),
    )

    return Definitions(
        assets=[dbt_gold_assets],
        jobs=[product_pipeline],
        schedules=build_stage_schedules(spec),
    )


# A run of the producing product in any of these states may be replacing the tables this run would read.
_IN_FLIGHT = [
    DagsterRunStatus.QUEUED,
    DagsterRunStatus.NOT_STARTED,
    DagsterRunStatus.MANAGED,
    DagsterRunStatus.STARTING,
    DagsterRunStatus.STARTED,
    DagsterRunStatus.CANCELING,
]


class UpstreamProductNotReady(Failure):
    """A product's run was refused because a product it reads from has not built, or is building."""


def _require_upstream_products_ready(instance, product: str, upstream: dict[str, tuple[str, ...]]) -> None:
    """Fail before dbt starts when a product this one reads from has not built, or is building now.

    A producing product replaces its tables one dbt generation at a time (`create or replace`, so no single table
    is ever half-written), but a consumer started in the middle would read a fact from the new run beside a
    dimension from the last one. The Dagster dependency alone orders nothing across separate jobs, so the
    consumer checks the instance it runs on (each stage has its own) and fails with the cause instead of waiting:
    a run that holds a slot for another job's hour is worse than a red one the next schedule tick repairs.

    It checks that each model was materialised at some point, not that it is fresh.
    """
    stage = os.environ.get(_STAGE_ENV, "unknown")
    problems: list[str] = []
    for producer, models in upstream.items():
        never_built = [
            name for name in models if instance.get_latest_materialization_event(AssetKey([producer, name])) is None
        ]
        if never_built:
            problems.append(
                f"{producer} has never materialised {', '.join(never_built)} on stage {stage}; "
                f"run {producer}_pipeline first"
            )
        building = instance.get_runs(filters=RunsFilter(tags={PRODUCT_TAG: producer}, statuses=_IN_FLIGHT), limit=1)
        if building:
            problems.append(
                f"{producer}_pipeline run {building[0].run_id} is queued or in progress on stage {stage} and would "
                f"replace {', '.join(models)} while this run reads them; retry {product}_pipeline after it ends"
            )
    if problems:
        raise UpstreamProductNotReady(f"{product}_pipeline cannot start: " + "; ".join(problems))


def _bronze_source_binding_tags(inputs: ResolvedProductInputs) -> dict[str, str]:
    """The stage bindings of the sources this job loads, for its run pod (openlakeforge_runtime/source_bindings.py)."""
    loaded = {source for source, _ in inputs.bronze_inputs}
    sources = [source for source in inventory_for(_LAKEHOUSE_CODE_ROOT).sources if source.name in loaded]
    return source_binding_tags(sources)


def build_stage_schedules(spec: ProductDefinitionSpec, *, stage: str | None = None) -> list[ScheduleDefinition]:
    """Build the schedule a stage is entitled to: the product's cadence, or daily at 03:00 UTC without one.

    `stage` defaults to the deployed stage the activation release puts on the
    pod. Anything else -- an unset variable, a workstation run, a stage this
    scaffold does not cover -- gets no schedule at all, which is the safe
    direction: a stage cannot acquire recurring runs by being unrecognised.

    The schedule is `STOPPED` unless the cadence sets `enabled_in_prod`, so deploying a revision starts nothing
    the product's code has not declared. Without the flag, enabling it is a deliberate act in the Dagster UI.
    """
    resolved = (os.environ.get(_STAGE_ENV, "") if stage is None else stage).strip().lower()
    if resolved not in _SCHEDULED_STAGES:
        return []
    cadence = spec.cadence
    if cadence is None:
        # The default keeps its original name: Dagster keys a schedule's on/off state by name.
        return [_product_schedule(f"{spec.product}_daily", spec, ProductCadence())]
    if cadence.cron is None:
        return []
    return [_product_schedule(f"{spec.product}_schedule", spec, cadence)]


def _product_schedule(name: str, spec: ProductDefinitionSpec, cadence: ProductCadence) -> ScheduleDefinition:
    return ScheduleDefinition(
        name=name,
        job_name=spec.job_name,
        cron_schedule=cadence.cron,
        execution_timezone=cadence.timezone,
        default_status=DefaultScheduleStatus.RUNNING if cadence.enabled_in_prod else DefaultScheduleStatus.STOPPED,
    )
