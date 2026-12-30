"""Iceberg maintenance proof: a dry run, then a real run, of the job that maintains Silver and Gold.

The job refuses to keep less than 7 days or 10 snapshots, so a freshly deployed stack has
nothing old enough to expire: on kind the real run proves the job works with the stage's credentials and changes
nothing it must not, not that deletion happens.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from olf.common import log
from olf.infra import trino
from olf.infra.dagster_jobs import dagster_client
from olf.infra.e2e._shell import E2EConfig, E2EError, cfg_environ
from olf.infra.e2e._trino import catalog_states, stage_catalog_name, trino_query
from olf.infra.maintenance import JOB, run_job

# (dry_run, is_rerun): a dry run, the real run, then the same run again.
_RUNS = ((True, False), (False, False), (False, True))

# (schema, table) -> (snapshots, rows)
TableState = dict[tuple[str, str], tuple[int, int]]


def check_iceberg_maintenance(cfg: E2EConfig) -> None:
    log.step("Running Iceberg maintenance of Silver and Gold, dry run then for real...")
    silver, gold = _silver_tables(cfg), _gold_tables(cfg)
    if not silver or not gold:
        source = "the catalog" if uses_catalog(cfg) else "Trino"
        raise E2EError(f"maintenance needs materialised Silver and Gold tables; {source} lists none.")
    tables = silver + gold
    engine = _engine(cfg)
    with dagster_client(cfg) as client:
        state = table_state(cfg, tables)
        past_window: dict[tuple[str, str], int] = {}
        # The last real run is the rerun an interrupted job relies on: only compaction may be left to do.
        for dry_run, rerun in _RUNS:
            # Only Bergman reports which tables it compacted, so only there can the rerun compact and still prove that
            # it left the others alone. The profile's own `compact` is overridden for the same reason.
            compact = rerun and engine == "bergman"
            run_id, metadata = run_job(cfg, client, {"dry_run": dry_run, "compact": compact})
            if metadata.get("engine") != engine:
                raise E2EError(
                    f"{JOB} run {run_id} used {metadata.get('engine')!r}, "
                    f"the profile's maintenance engine is {engine!r}."
                )
            after = table_state(cfg, tables)
            past_window = check_result(metadata, state, after, dry_run=dry_run, past_window=past_window)
            compacted = _compacted(metadata)
            changed = {key for key in state if after[key] != state[key]} - compacted
            if rerun and changed:
                raise E2EError(f"{JOB} rerun changed tables {sorted(changed)}: {state} -> {after}")
            state = after


def _compacted(metadata: Mapping[str, Any]) -> set[tuple[str, str]]:
    results = metadata.get("results") or []
    return {(result["schema"], result["table"]) for result in results if result.get("compaction") == "succeeded"}


def _engine(cfg: E2EConfig) -> str:
    """`spec.maintenance.engine` of the profile this run validates."""
    return cfg.deployment.topology.maintenance_engine.value


def _prefix(cfg: E2EConfig) -> str:
    return trino.glue_namespace_prefix(cfg.env, stage_catalog_name(cfg))


def uses_catalog(cfg: E2EConfig) -> bool:
    """Whether the stage's tables are read from the Iceberg catalog (Polaris) and not through Trino."""
    return cfg_environ(cfg).get("OPENLAKEFORGE_CATALOG_IMPLEMENTATION") == "catalog.iceberg_rest.polaris"


def base_tables(cfg: E2EConfig, schema: str) -> list[str]:
    """The Iceberg tables in `schema`; views have no snapshots, and the job skips them too."""
    if uses_catalog(cfg):
        return sorted(catalog_states(cfg, [schema]).get(schema) or {})
    sql = (
        f"SELECT table_name FROM {stage_catalog_name(cfg)}.information_schema.tables "
        f"WHERE table_schema = '{schema}' AND table_type = 'BASE TABLE' ORDER BY table_name"
    )
    return [line.strip() for line in trino_query(cfg, sql).splitlines() if line.strip()]


def _silver_tables(cfg: E2EConfig) -> list[tuple[str, str]]:
    prefix = _prefix(cfg)
    return [
        (f"{prefix}{domain.silver_namespace}", table)
        for domain in cfg.inventory.domains
        for table in base_tables(cfg, f"{prefix}{domain.silver_namespace}")
    ]


def _gold_tables(cfg: E2EConfig) -> list[tuple[str, str]]:
    prefix = _prefix(cfg)
    return [
        (f"{prefix}{product.gold_namespace}", table)
        for product in cfg.inventory.products
        for table in base_tables(cfg, f"{prefix}{product.gold_namespace}")
    ]


def table_state(cfg: E2EConfig, tables: list[tuple[str, str]]) -> TableState:
    """Each table's snapshot and row counts, in one Trino query or, on Polaris, one catalog read.

    The catalog's row count is the current snapshot's `total-records`; before and after compare like with like.
    """
    if uses_catalog(cfg):
        read = catalog_states(cfg, sorted({schema for schema, _table in tables}))
        found = {
            (schema, table): (state.snapshots, state.rows)
            for schema, by_table in read.items()
            for table, state in (by_table or {}).items()
        }
        counts = {key: found[key] for key in tables if key in found}
        if set(counts) != set(tables):
            raise E2EError(f"the catalog returned counts for {sorted(found)}, expected {sorted(tables)}.")
        return counts
    catalog = stage_catalog_name(cfg)
    selects = [
        f"SELECT '{schema}', '{table}', "
        f'(SELECT count(*) FROM {catalog}."{schema}"."{table}$snapshots"), '
        f'(SELECT count(*) FROM {catalog}."{schema}"."{table}")'
        for schema, table in tables
    ]
    state: TableState = {}
    for line in trino_query(cfg, " UNION ALL ".join(selects)).splitlines():
        if line.strip():
            schema, table, snapshots, rows = line.strip().split(",")
            state[(schema, table)] = (int(snapshots), int(rows))
    if set(state) != set(tables):
        raise E2EError(f"Trino returned counts for {sorted(state)}, expected {sorted(tables)}.")
    return state


def check_result(
    metadata: Mapping[str, Any],
    before: TableState,
    after: TableState,
    *,
    dry_run: bool,
    past_window: Mapping[tuple[str, str], int],
) -> dict[tuple[str, str], int]:
    """Every table was maintained without error; return the dry run's per-table candidates.

    A dry run removes nothing. A real run removes at most the snapshots the dry run counted past the window, an upper
    bound, and exactly those it reports, where the engine counts them (Trino does not). Merging a table's manifests
    adds one. A compaction adds one per group of files and does not say how many, so there only the rows are compared.
    """
    results = {(result.get("schema"), result.get("table")): result for result in metadata.get("results") or []}
    changed = [
        f"{s}.{t}: {before[s, t][1]} -> {after[s, t][1]}" for s, t in before if before[s, t][1] != after[s, t][1]
    ]
    if changed:
        raise E2EError(f"{JOB} changed row counts: {', '.join(changed)}")
    compacted = _compacted(metadata)
    counted: dict[tuple[str, str], int] = {}
    for key, (snapshots, _rows) in before.items():
        name, result = ".".join(key), results.get(key)
        if result is None:
            raise E2EError(f"{JOB} reported no result for {name}.")
        if "error" in result:
            raise E2EError(f"{JOB}: {name} failed: {result['error']}")
        if key in compacted:
            continue
        remaining, expired = after[key][0], result.get("expired_snapshots")
        if dry_run:
            counted[key] = int(result["expired_snapshots"])
            floor = snapshots
        else:
            if "manifests_after" in result:
                snapshots += 1
            floor = max(1, snapshots - past_window.get(key, 0))
        if not floor <= remaining <= snapshots or (not dry_run and expired not in (None, snapshots - remaining)):
            raise E2EError(
                f"{JOB} (dry_run={dry_run}): {name} went from {snapshots} to {remaining} snapshots, "
                f"{expired} reported expired."
            )
    return counted
