"""The Trino profiler, run as a Kubernetes Job and a daily CronJob OLF owns (ADR 0007 D15).

It is the crawl's sibling: the same pinned `ingestion-base` image, pod spec, resources, bot identity and in-pod
Polaris token minting, running `metadata profile -c` instead of `metadata ingest -c`. The workflow is built from
`resolve_profiling`, so it lists exactly the Fact and Dimension tables of products that opted in, with the metrics
their classification allows, and nothing else is read. No OpenMetadata ingestion pipeline is created.

The profiler is optional: a failure is reported and the deploy goes on, because the profile only decorates the catalog.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from openlakeforge_core import (
    PROFILING_CRON,
    LakehouseDescriptorError,
    ProfilingTarget,
    load_lakehouse_inventory,
    resolve_profiling,
    scan_gold_roles,
)
from openlakeforge_services.openmetadata import OpenMetadataClient, OpenMetadataError

from olf.common import config, log
from olf.infra import k8s, trino
from olf.infra.openmetadata._config import resolve_metadata_descriptor_paths
from olf.infra.openmetadata._ingestion import (
    copy_polaris_secret,
    ingestion_cronjob,
    ingestion_image,
    om_api_url,
    server_config,
    trino_connection,
    workflow_job,
)
from olf.infra.openmetadata._quality_sync import QualitySyncError, schema_map

PROFILER_JOB_NAME = "openmetadata-trino-profiler"
# One thread and a per-workflow timeout keep a profile from loading the coordinator; the Job's own deadline is the
# hard stop and fits inside the one-hour Polaris token the pod minted.
_THREADS = 1
_WORKFLOW_TIMEOUT_SECONDS = 600
_DEADLINE_SECONDS = 1800
_WAIT_SECONDS = 900


def _exact(names: Sequence[str]) -> list[str]:
    return [f"^{re.escape(name)}$" for name in names]


def physical_schema(environ: Mapping[str, str], target: ProfilingTarget) -> str:
    """The schema Trino lists the product's Gold tables under: the deployed mapping's, else the logical name.

    On AWS Glue the physical schema carries the catalog name as a prefix, which the contract's
    `OPENLAKEFORGE_CATALOG_GOLD_SCHEMA_FQNS_JSON` records as `<service>.<database>.<schema>` per product.
    """
    fqn = (schema_map("OPENLAKEFORGE_CATALOG_GOLD_SCHEMA_FQNS_JSON", environ) or {}).get(target.product)
    return fqn.rsplit(".", 1)[-1].strip('"') if fqn else target.schema


def profiler_config(
    environ: Mapping[str, str], *, service: str, om_api: str, target: ProfilingTarget
) -> dict[str, Any]:
    """The workflow `metadata profile -c` runs for one product: its schema, its tables, its metrics.

    Every key is one of `DatabaseServiceProfilerPipeline` in 1.13.6. There is no sample-data option in that model and
    no row sampling is configured: a sample would make min, max and mean describe the sample, not the table.
    """
    return {
        "source": {
            "type": "trino",
            "serviceName": service,
            "serviceConnection": {"config": trino_connection(environ)},
            "sourceConfig": {
                "config": {
                    "type": "Profiler",
                    "computeTableMetrics": True,
                    "computeColumnMetrics": True,
                    "metrics": list(target.metrics),
                    "threadCount": _THREADS,
                    "timeoutSeconds": _WORKFLOW_TIMEOUT_SECONDS,
                    "includeViews": False,
                    "databaseFilterPattern": {"includes": _exact([environ["OPENLAKEFORGE_CATALOG_NAME"]])},
                    "schemaFilterPattern": {"includes": _exact([physical_schema(environ, target)])},
                    "tableFilterPattern": {"includes": _exact(target.tables)},
                }
            },
        },
        "processor": {"type": "orm-profiler", "config": {}},
        "sink": {"type": "metadata-rest", "config": {}},
        # `successThreshold` is not set: 1.13.6's ProfilerWorkflow forces it to 80, so a run where most tables
        # profile exits 0 and the reader's per-table staleness is what reveals one that did not.
        "workflowConfig": {**server_config(om_api), "raiseOnError": True},
    }


def profiler_job(
    environ: Mapping[str, str],
    *,
    image: str,
    namespace: str,
    service: str,
    om_api: str,
    targets: Sequence[ProfilingTarget],
) -> dict[str, Any]:
    """One workflow per product, so a table name two products share is never matched across them."""
    return workflow_job(
        environ,
        name=PROFILER_JOB_NAME,
        container="profile",
        image=image,
        namespace=namespace,
        workflows={
            f"OM_WORKFLOW_{index}": profiler_config(environ, service=service, om_api=om_api, target=target)
            for index, target in enumerate(targets)
        },
        verb="profile",
        backoff_limit=0,
        deadline_seconds=_DEADLINE_SECONDS,
    )


def profiler_cronjob(job: dict[str, Any], *, catalog: str) -> dict[str, Any]:
    return ingestion_cronjob(job, catalog=catalog, schedule=PROFILING_CRON)


def profiling_targets(metadata_root: Path, metadata_source_dir: str = "") -> tuple[ProfilingTarget, ...]:
    """What the descriptors the deploy reads allow to be profiled; none when they cannot be read.

    The root and source directory are the deployer's own inputs, resolved the way it resolves them, so a policy
    changed in an overriding source governs the profiler as it governs the seeding.
    """
    try:
        code_root = resolve_metadata_descriptor_paths(metadata_root, metadata_source_dir)[0][0].parent
        inventory = load_lakehouse_inventory(code_root)
    except (OpenMetadataError, LakehouseDescriptorError) as exc:
        log.warn(f"Profiling skipped: the lakehouse descriptors could not be read ({exc}).")
        return ()
    roles, _ = scan_gold_roles(code_root / "gold", [product.id for product in inventory.products])
    return resolve_profiling(inventory.products, roles)


def deployed_profiling_targets(environ: Mapping[str, str], default_root: Path) -> tuple[ProfilingTarget, ...]:
    """`profiling_targets` for the descriptors `deploy-metadata` reads in this environment."""
    root = Path(config.env("OPENMETADATA_METADATA_ROOT", str(default_root), environ=environ))
    return profiling_targets(root, environ.get("OPENMETADATA_METADATA_SOURCE_DIR", ""))


def _has_columns(client: OpenMetadataClient, fqn: str) -> bool:
    try:
        entity = client.request(
            "GET",
            f"/api/v1/tables/name/{urllib.parse.quote(fqn, safe='')}",
            params={"fields": "columns"},
            ok_statuses=(200, 404),
        )
    except OpenMetadataError:
        return False
    return bool(entity.get("columns"))


def built_targets(
    client: OpenMetadataClient, environ: Mapping[str, str], targets: Sequence[ProfilingTarget]
) -> tuple[ProfilingTarget, ...]:
    """`targets` narrowed to the tables the crawl has seen with columns, so a first deploy does not profile tables
    OpenMetadata registered but Trino has not built yet. A product with none left is dropped."""
    gold = schema_map("OPENLAKEFORGE_CATALOG_GOLD_SCHEMA_FQNS_JSON", environ) or {}
    database = config.env("OPENLAKEFORGE_CATALOG_DATABASE_FQN", "", environ=environ)
    built = []
    for target in targets:
        schema_fqn = gold.get(target.product) or f"{database}.{target.schema}"
        tables = tuple(name for name in target.tables if _has_columns(client, f"{schema_fqn}.{name}"))
        if tables:
            built.append(replace(target, tables=tables))
    return tuple(built)


def run_trino_profiling(
    environ: Mapping[str, str],
    *,
    namespace: str,
    service: str,
    targets: Sequence[ProfilingTarget],
    run: Sequence[ProfilingTarget] | None = None,
) -> bool:
    """Profile this stage once and keep its daily CronJob; never raises for a profiler problem.

    A stage with nothing to profile gets no Job, and a CronJob left by an earlier policy is removed, so turning
    profiling off stops the reads. The CronJob always covers every eligible table; `run` narrows what the immediate
    Job reads (default: all), and with none of it built yet no Job runs. Returns whether the profile ran to completion
    (True when there was nothing to run).
    """
    job_namespace = trino.service_namespace(environ, namespace)
    catalog = environ["OPENLAKEFORGE_CATALOG_NAME"]
    cron_name = f"{PROFILER_JOB_NAME}-{catalog.replace('_', '-')}"
    try:
        if not targets:
            k8s.delete_cronjob(cron_name, job_namespace, environ=environ)
            # A Job a timed-out deploy left running is not owned by the CronJob and keeps reading until its deadline.
            k8s.delete_job(PROFILER_JOB_NAME, job_namespace, environ=environ)
            return True
        if environ.get("OPENLAKEFORGE_CATALOG_TOKEN_URI"):
            copy_polaris_secret(namespace, job_namespace, environ=environ)
        job = profiler_job(
            environ,
            image=ingestion_image(environ),
            namespace=job_namespace,
            service=service,
            om_api=om_api_url(environ, namespace),
            targets=targets,
        )
        k8s.apply_manifest(profiler_cronjob(job, catalog=catalog), environ=environ)
        now = targets if run is None else run
        if not now:
            log.info("No built eligible tables yet; the daily CronJob will profile them.")
            return True
        if now is not targets:
            job = profiler_job(
                environ,
                image=ingestion_image(environ),
                namespace=job_namespace,
                service=service,
                om_api=om_api_url(environ, namespace),
                targets=now,
            )
        k8s.run_job(job, timeout_seconds=_WAIT_SECONDS, environ=environ)
    except (k8s.KubectlError, QualitySyncError) as exc:
        log.warn(
            f"The OpenMetadata profile of {catalog} did not complete; statistics stay as they were and will show "
            f"as stale. The deploy continues. {exc}"
        )
        return False
    return True
