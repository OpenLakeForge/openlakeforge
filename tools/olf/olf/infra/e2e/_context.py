"""Live check of the governed-context reads (#922): the platform API pod is Ready and `published` is read.

The reads take the stage's OpenMetadata database from the `openmetadata_databases` setting and write their declared
project to a `/tmp` volume; a wrong value or a missing volume stops the pod or empties the sections, so this reads
them as a person does: through the ingress, with a real signed-in token.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Mapping, Sequence
from typing import Any

from openlakeforge_core import profiling_metrics

from olf.common import log
from olf.infra.e2e._metrics import ApiSession, api_session
from olf.infra.e2e._shell import E2EConfig, E2EError, kubectl

PRODUCT = "sales_core"
METRIC = "net_revenue"
TERM = "sales.NetRevenue"
# The lowest role of the context rows' floor; a viewer reads DEV only, which is the stage this runs against.
CONTEXT_FLOOR = "viewer"


def _undeclared(cfg: E2EConfig) -> str | None:
    """What this check reads that the selected project does not declare, or None when it declares all of it.

    The product, metric and term are the demo project's: another project skips the check, as the other
    governance checks skip what a project does not declare.
    """
    inventory = cfg.inventory
    if PRODUCT not in {product.id for product in inventory.products}:
        return f"product {PRODUCT}"
    metrics = {m.name for model in inventory.semantic_inventory.models for m in model.metrics}
    if METRIC not in metrics:
        return f"metric {METRIC}"
    if TERM not in {term.fqn for glossary in inventory.glossaries for term in glossary.terms}:
        return f"glossary term {TERM}"
    return None


def _expected(cfg: E2EConfig) -> tuple[str, str]:
    """The declared metric's SQL and a Gold table of the product it reads (empty when it reads none of the product's).

    A model may read a public table of a product it depends on; that table is not in this product's Gold schema, so
    the product context does not list it and the check does not demand it.
    """
    namespace = next((p.gold_namespace for p in cfg.inventory.products if p.id == PRODUCT), "")
    for model in cfg.inventory.semantic_inventory.models:
        for metric in model.metrics:
            if metric.name != METRIC:
                continue
            own = {d.name: d.table for d in model.datasets if d.schema == namespace}
            read = next((own[name] for name, _field in metric.references if name in own), "")
            return metric.expression.strip(), read
    raise E2EError(f"metric {METRIC} is not declared")


def _pod_ready(cfg: E2EConfig) -> None:
    out = kubectl(
        cfg,
        ["get", "pods", "-n", cfg.platform_namespace, "-l", "app.kubernetes.io/name=platform-api", "-o", "json"],
        capture=True,
    )
    # The label also names the API's Job pods (the Superset user sync), which end Completed, not Ready.
    pods = [
        pod
        for pod in json.loads(out).get("items") or []
        if not any(owner.get("kind") == "Job" for owner in pod["metadata"].get("ownerReferences") or [])
    ]
    if not pods:
        raise E2EError("no platform API pod in the cluster")
    for pod in pods:
        ready = next(
            (c["status"] for c in pod["status"].get("conditions") or [] if c["type"] == "Ready"),
            "Unknown",
        )
        restarts = sum(s.get("restartCount", 0) for s in pod["status"].get("containerStatuses") or [])
        log.info(f"  platform API pod {pod['metadata']['name']}: Ready={ready}, restarts={restarts}")
        if ready != "True":
            raise E2EError(f"platform API pod {pod['metadata']['name']} is not Ready")


def _published_ok(path: str, body: dict[str, Any]) -> dict[str, Any]:
    published = dict(body["published"])
    log.info(
        f"  {path}: declared={body['declared']['state']}, published={published['state']} "
        f"({published.get('reason') or 'no reason'}), as of {published.get('as_of')}"
    )
    if body["declared"]["state"] != "ok":
        raise E2EError(f"{path}: the declared section is {body['declared']['state']}: {body['declared']['reason']}")
    if published["state"] != "ok":
        raise E2EError(f"{path}: published is {published['state']}: {published['reason']}")
    return published


def check_context_reads(cfg: E2EConfig) -> None:
    """The pod is Ready, and a metric, a term and a product answer `published.state=ok` on this stage."""
    log.step("Checking the platform API pod and its governed-context reads...")
    if (absent := _undeclared(cfg)) is not None:
        log.info(f"Skipping the governed-context reads: the project declares no {absent}.")
        return
    stage = "dev"
    with api_session(cfg, floor=CONTEXT_FLOOR, what="the governed-context reads") as api:
        if api is None:
            return
        # After the guard: a deployment without a platform API has no pod to read (the guard says why).
        _pod_ready(cfg)
        sla_products = [product.id for product in cfg.inventory.products if product.sla]
        product = next(p for p in cfg.inventory.products if p.id == PRODUCT)
        # Min and max are stored only where the product's classification allows values (Confidential keeps counts).
        values = "min" in (profiling_metrics(product.classification) or ())
        _read_context(api, stage, *_expected(cfg), sla_products=sla_products, values=values)


def _read_context(
    api: ApiSession,
    stage: str,
    declared_sql: str,
    table_name: str,
    *,
    sla_products: Sequence[str] = (),
    values: bool = True,
) -> None:
    base = f"/api/v1/stages/{stage}"
    path = f"{base}/semantic/metrics/{METRIC}"
    published = _published_ok(path, api.read(path))
    expression = published.get("expression") or ""
    if expression.strip() != declared_sql:
        raise E2EError(f"{path}: the published expression is not the declared SQL: {expression!r} != {declared_sql!r}")
    log.info(f"  metric {METRIC}: type={published.get('metric_type')} in_sync={published.get('in_sync')}")
    log.info(f"  metric {METRIC}: expression={expression}")

    path = f"{base}/glossary/terms/{urllib.parse.quote(TERM, safe='')}"
    term = _published_ok(path, api.read(path))
    log.info(f"  term {TERM}: status={term.get('status')} related={term.get('related_terms')}")

    path = f"{base}/products/{PRODUCT}/context"
    body = api.read(path)
    product = _published_ok(path, body)
    tables = {t["name"]: t for t in product.get("tables") or []}
    log.info(f"  product {PRODUCT}: tables={sorted(tables)} ({product.get('tables_reason') or 'all listed'})")
    _check_published_table(path, tables, table_name)
    _check_profiles(path, body["observed"]["profiles"], table_name, values=values)
    for name in sla_products:
        _check_observed_sla(api, base, name)


def _check_published_table(path: str, tables: Mapping[str, Any], table_name: str) -> None:
    if not table_name:
        log.info(f"  the metric reads no table of {PRODUCT}'s Gold schema; no published table is demanded.")
        return
    table = tables.get(table_name)
    if table is None:
        raise E2EError(f"{path}: published.tables has no {table_name}: {sorted(tables)}")
    for constraint in table["constraints"]:
        log.info(
            f"  {table_name} constraint {constraint['type']} {constraint['columns']}"
            f" -> {constraint['referred_columns']}"
        )
    described = [c for c in table["columns"] if c["description"]]
    for column in described:
        log.info(f"  {table_name}.{column['name']}: {column['description']}")
    if not described:
        raise E2EError(f"{path}: {table_name} has no published column description")


def _check_profiles(path: str, profiles: Mapping[str, Any], table_name: str, *, values: bool) -> None:
    """The profiler's statistics of the product's fact table: current, printed, with when they were taken."""
    log.info(f"  observed.profiles: {profiles['state']} ({profiles['reason'] or 'no reason'})")
    if profiles["state"] == "capability_unavailable":
        log.info("  the product does not enable profiling here; no statistics are demanded.")
        return
    if profiles["state"] != "ok":
        raise E2EError(f"{path}: observed.profiles is {profiles['state']}: {profiles['reason']}")
    if not table_name:
        log.info("  the metric reads no table of the product's Gold schema; no profile is demanded.")
        return
    tables = {t["name"]: t for t in profiles["tables"]}
    if table_name not in tables:
        raise E2EError(f"{path}: observed.profiles has no {table_name}: {sorted(tables)}")
    table = tables[table_name]
    log.info(
        f"  profile of {table_name}: row_count={table['row_count']} profiled_at={table['profiled_at']} "
        f"stale={table['stale']} (reason: {profiles['tables_reason'] or 'none'})"
    )
    # Zero is a real row count; only a missing measurement or an old profile is "not current".
    if table["stale"] or table["row_count"] is None or not table["profiled_at"]:
        raise E2EError(f"{path}: the profile of {table_name} is not current: {table['row_count']}, {table['stale']}")
    stats = [c for c in table["columns"] if c["profiled_at"] is not None]
    for column in stats:
        log.info(
            f"  {table_name}.{column['name']}: null_rate={column['null_proportion']} "
            f"distinct={column['distinct_count']} min={column['minimum']} max={column['maximum']} "
            f"(profiled {column['profiled_at']})"
        )
    if not any(c["null_proportion"] is not None and c["distinct_count"] is not None for c in stats):
        raise E2EError(f"{path}: {table_name} has no column with a null rate and a distinct count")
    # A column with no non-null value (`values_count` 0, as in an empty table) has no extremum to store.
    with_values = [c for c in stats if c["values_count"] != 0]
    if values and with_values and not any(c["minimum"] is not None and c["maximum"] is not None for c in with_values):
        raise E2EError(f"{path}: {table_name} has no column with a min and a max")
    if not values and any(c["minimum"] is not None or c["maximum"] is not None or c["mean"] is not None for c in stats):
        raise E2EError(f"{path}: {table_name} shows a min, max or mean its classification does not allow")


def _check_observed_sla(api: ApiSession, base: str, name: str) -> None:
    """A product that declares an SLA answers its observed SLA through its context, in a readable state."""
    path = f"{base}/products/{name}/context"
    observed = api.read(path)["observed"]
    sla = observed["sla"]
    status = sla["sla"]
    log.info(f"  observed SLA of {name}: {sla['state']} ({sla['reason'] or 'no reason'}) {status}")
    if sla["state"] != "ok" or status is None:
        raise E2EError(f"{path}: the observed SLA of {name} is {sla['state']}: {sla['reason']}")
