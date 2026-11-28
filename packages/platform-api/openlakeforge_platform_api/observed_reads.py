"""The `observed` section of a product's context (#922): what the runtime measured, from OpenMetadata and Dagster.

Two parts, each with its own state, so one unreadable source never hides the other:

- `profiles`: the statistics OpenMetadata's profiler stored for the product's Gold tables (#1465), read with the
  caller's own token through `published_reads._section`, so OpenMetadata decides what that person may read. Only the
  tables the product's profiling policy covers are read; the stored metric list already withheld what the product's
  classification forbids. An old profile is returned with `stale` set, never as current.
- `sla`: whether the product met the SLA it declares (#921), from the same compliance read as `GET /stages/{stage}/sla`.

Neither part fabricates a number: a section that cannot be read says why and carries none.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from openlakeforge_core import ProfilingTarget, resolve_profiling
from openlakeforge_core.inventory import Product
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.openmetadata import OpenMetadataClient
from openlakeforge_services.profile_statistics import ColumnStatistics, TableStatistics, read_table_statistics

from openlakeforge_platform_api import published_reads
from openlakeforge_platform_api.context_models import (
    ObservedColumn,
    ObservedProfiles,
    ObservedSla,
    ObservedTable,
    ProductObserved,
    Section,
)
from openlakeforge_platform_api.declared_source import DeclaredProject
from openlakeforge_platform_api.sla_routes import observed_sla, read_compliance

# One request makes one table call and one call per column, so the caps bound a request's OpenMetadata calls.
MAX_PROFILED_TABLES = 30
MAX_PROFILED_COLUMNS = 200


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def _non_finite(stats: TableStatistics, *, values: bool) -> int:
    """How many numeric measurements of a table are NaN or infinite: they are not shown, and the response says so."""
    numbers = [stats.row_count]
    for column in stats.columns:
        numbers += [
            column.values_count,
            column.null_count,
            column.null_proportion,
            column.distinct_count,
        ]
        if values:
            numbers += [column.mean, column.minimum, column.maximum]
    return sum(1 for n in numbers if isinstance(n, float) and not math.isfinite(n))


def _iso(moment: datetime | None) -> str | None:
    return moment.astimezone(UTC).isoformat(timespec="seconds") if moment else None


def _value(value: Any) -> float | str | None:
    """A stored extremum as a number or text; nothing else is passed on."""
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return value if isinstance(value, int | float | str) and not isinstance(value, bool) else str(value)


def _column(column: ColumnStatistics, *, values: bool) -> ObservedColumn:
    """`values` is whether the product's *current* classification allows min, max and mean. The profiler keeps old rows,
    so a product reclassified as Confidential can still hold extrema stored while it was Internal: they are dropped
    here, whatever is stored."""
    return ObservedColumn(
        name=column.name,
        values_count=_finite(column.values_count),
        null_count=_finite(column.null_count),
        null_proportion=_finite(column.null_proportion),
        distinct_count=_finite(column.distinct_count),
        minimum=_value(column.minimum) if values else None,
        maximum=_value(column.maximum) if values else None,
        mean=_finite(column.mean) if values else None,
        profiled_at=_iso(column.profiled_at),
    )


def _table(name: str, stats: TableStatistics, *, values: bool) -> ObservedTable:
    return ObservedTable(
        name=name,
        fqn=stats.table_fqn,
        row_count=_finite(stats.row_count),
        profiled_at=_iso(stats.profiled_at),
        stale=stats.stale,
        columns=[_column(column, values=values) for column in stats.columns],
    )


def _policy(project: DeclaredProject, product: Product) -> ProfilingTarget | None:
    """The product's profiling scope (Fact and Dimension tables, allowed metrics), or None when it covers none."""
    targets = resolve_profiling([product], project.roles)
    return targets[0] if targets else None


def profiles(request: Request, stage: str, project: DeclaredProject, product: Product) -> ObservedProfiles:
    settings = request.app.state.settings
    if not settings.openmetadata_url:
        return ObservedProfiles(state="capability_unavailable", reason="this deployment runs without OpenMetadata")
    target = _policy(project, product)
    if target is None:
        return ObservedProfiles(
            state="capability_unavailable",
            reason="the product does not enable profiling, or its classification forbids it",
        )
    schema_fqn = published_reads.gold_schema_fqn(request, stage, product)
    if schema_fqn is None:
        return ObservedProfiles(
            state="unknown", reason="the stage has no OpenMetadata database named, so its profiles are not looked up"
        )
    notes: list[str] = []
    wanted = list(target.tables)
    values = "min" in target.metrics
    if len(wanted) > MAX_PROFILED_TABLES:
        notes.append(f"only the first {MAX_PROFILED_TABLES} of {len(wanted)} profiled tables are read")
        wanted = wanted[:MAX_PROFILED_TABLES]

    def read(client: OpenMetadataClient) -> ObservedProfiles | None:
        shown: list[ObservedTable] = []
        missing: list[str] = []
        unreadable = 0
        budget = MAX_PROFILED_COLUMNS
        for name in wanted:
            if budget <= 0:
                notes.append(f"{name}: left out, the column budget of {MAX_PROFILED_COLUMNS} is spent")
                continue
            declared = project.dbt.get((product.id, name))
            columns = list(declared.columns) if declared else []
            if len(columns) > budget:
                notes.append(f"{name}: only {budget} of {len(columns)} columns are read")
                columns = columns[:budget]
            budget -= len(columns)
            try:
                stats = read_table_statistics(client, f"{schema_fqn}.{name}", columns)
            except ServiceClientError as exc:
                if exc.status == 404 and "user instance for" not in str(exc):
                    missing.append(name)
                    continue
                raise
            unreadable += _non_finite(stats, values=values)
            shown.append(_table(name, stats, values=values))
        if missing:
            notes.append(f"not in OpenMetadata: {', '.join(missing)}")
        if unreadable:
            notes.append(f"{unreadable} measurement(s) OpenMetadata stored as NaN or infinite are not shown")
        if not shown:
            return None
        stamps = [t.profiled_at for t in shown if t.profiled_at]
        return ObservedProfiles(
            state="ok", as_of=max(stamps) if stamps else None, tables=shown, tables_reason="; ".join(notes)
        )

    return published_reads._section(  # noqa: SLF001 - one helper, one home for the state mapping
        request, ObservedProfiles, f"profiles of product {product.id}", read
    )


def _rollup(parts: Sequence[Section]) -> Section:
    """`ok` when either part could be read; the shared state when they agree; otherwise `unknown` with both reasons."""
    ok = [p for p in parts if p.state == "ok"]
    if ok:
        stamps = [p.as_of for p in ok if p.as_of]
        return Section(state="ok", as_of=max(stamps) if stamps else None)
    states = {p.state for p in parts}
    reason = "; ".join(dict.fromkeys(p.reason for p in parts if p.reason))
    if len(states) == 1:
        return Section(state=parts[0].state, reason=reason)
    return Section(state="unknown", reason=reason)


def _assemble(profile: ObservedProfiles, sla: ObservedSla) -> ProductObserved:
    return ProductObserved(**_rollup([profile, sla]).model_dump(), profiles=profile, sla=sla)


def product(request: Request, stage: str, project: DeclaredProject, product_: Product) -> ProductObserved:
    compliance = read_compliance(request, stage, project, datetime.now(UTC))
    return _assemble(profiles(request, stage, project, product_), observed_sla(compliance, product_.id))


def undeclared(request: Request) -> ProductObserved:
    """The section when the declared project could not be read: no product is known to look up."""
    if not request.app.state.settings.openmetadata_url:
        profile = ObservedProfiles(state="capability_unavailable", reason="this deployment runs without OpenMetadata")
    else:
        profile = ObservedProfiles(
            state="unknown", reason="the declared project could not be read, so what to look up is not known"
        )
    sla = ObservedSla(state="unknown", reason="the declared project could not be read, so its SLA is not known")
    return _assemble(profile, sla)
