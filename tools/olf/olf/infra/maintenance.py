"""Run an Iceberg maintenance job through Dagster and normalise its per-table results."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from openlakeforge_services.dagster import DagsterClient

from olf.infra.dagster_jobs import dagster_client, launch_and_poll
from olf.infra.stage_run import StageConfig, StageError

# The runtime's own job and op names (openlakeforge_runtime/product_dagster.py).
SILVER_JOB, SILVER_OP = "silver_maintenance", "maintain_silver"
GOLD_JOB, GOLD_OP = "gold_maintenance", "maintain_gold"

LAYERS = ("silver", "gold")
_JOBS = {"silver": (SILVER_JOB, SILVER_OP), "gold": (GOLD_JOB, GOLD_OP)}

_RUN_OUTPUT_METADATA = """
query RunOutputMetadata($runId: ID!) {
  logsForRun(runId: $runId) {
    __typename
    ... on EventConnection {
      events {
        __typename
        ... on ExecutionStepOutputEvent {
          stepKey
          metadataEntries {
            __typename
            label
            ... on IntMetadataEntry { intRepr }
            ... on BoolMetadataEntry { boolValue }
            ... on JsonMetadataEntry { jsonString }
            ... on TextMetadataEntry { text }
          }
        }
      }
    }
    ... on PythonError { message }
  }
}
"""


@dataclass(frozen=True)
class TableResult:
    """One table's outcome. `None` means the job does not record that figure, never zero.

    On a dry run `snapshots_expired` counts the candidates and `snapshots_after` equals
    `snapshots_before`. Gold records no snapshot totals. Where Trino maintains it, only a dry run
    counts anything: the snapshots past the window, an upper bound (Trino cannot list orphan files).
    """

    table: str
    snapshots_before: int | None
    snapshots_after: int | None
    snapshots_expired: int | None
    orphan_files: int | None
    orphan_bytes: int | None
    error: str | None


@dataclass(frozen=True)
class MaintenanceReport:
    layer: str
    stage: str
    job: str
    run_id: str
    dry_run: bool
    tables: list[TableResult]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_maintenance(cfg: StageConfig, *, layer: str, stage: str, dry_run: bool) -> MaintenanceReport:
    """Launch the layer's job, wait for it, and report. A failed run raises `StageError`."""
    job, op = _JOBS[layer]
    with dagster_client(cfg) as client:
        run_id, metadata = run_job(cfg, client, job, op, dry_run)
    return MaintenanceReport(layer, stage, job, run_id, dry_run, table_results(layer, metadata, dry_run=dry_run))


def run_job(
    cfg: StageConfig, client: DagsterClient, job: str, op: str, dry_run: bool, *, compact: bool = False
) -> tuple[str, dict[str, Any]]:
    """Launch a maintenance job with `dry_run`, wait, and return its run id and output metadata."""
    config = {"dry_run": dry_run, **({"compact": True} if compact else {})}
    run_id = launch_and_poll(cfg, client, job, run_config={"ops": {op: {"config": config}}})
    metadata = run_output_metadata(client, run_id)
    if metadata.get("dry_run") is not dry_run:
        raise StageError(f"{job} run {run_id} reported dry_run={metadata.get('dry_run')!r}, launched with {dry_run}.")
    return run_id, metadata


def run_output_metadata(client: DagsterClient, run_id: str) -> dict[str, Any]:
    """The output metadata of the run's step, by label, decoded from Dagster's typed entries."""
    result = client.graphql(_RUN_OUTPUT_METADATA, {"runId": run_id})["logsForRun"]
    if result.get("__typename") != "EventConnection":
        raise StageError(f"Dagster could not read the events of run {run_id}: {result.get('message', result)}")
    metadata: dict[str, Any] = {}
    for event in result.get("events", []):
        for entry in event.get("metadataEntries") or []:
            metadata[entry["label"]] = _entry_value(entry)
    if not metadata:
        raise StageError(f"run {run_id} recorded no output metadata.")
    return metadata


def _entry_value(entry: Mapping[str, Any]) -> Any:
    kind = entry["__typename"]
    if kind == "IntMetadataEntry":
        return int(entry["intRepr"])
    if kind == "BoolMetadataEntry":
        return entry["boolValue"]
    if kind == "JsonMetadataEntry":
        return json.loads(entry["jsonString"])
    return entry.get("text")


def table_results(layer: str, metadata: dict[str, Any], *, dry_run: bool) -> list[TableResult]:
    if layer == "silver":
        return [_silver(result, dry_run) for result in metadata.get("tables") or []]
    return [_gold(result) for result in metadata.get("results") or []]


def _silver(result: dict[str, Any], dry_run: bool) -> TableResult:
    expired, kept = result["expired_snapshots"], result["kept_snapshots"]
    return TableResult(
        table=result["table"],
        snapshots_before=expired + kept,
        snapshots_after=expired + kept if dry_run else kept,
        snapshots_expired=expired,
        orphan_files=len(result.get("orphan_files") or []),
        orphan_bytes=result.get("orphan_bytes", 0),
        error=None,
    )


def _gold(result: dict[str, Any]) -> TableResult:
    # PyIceberg rows carry `expired_snapshots` and the orphan figures; Trino's only a dry run's `snapshots_past_window`.
    return TableResult(
        table=f"{result['schema']}.{result['table']}",
        snapshots_before=None,
        snapshots_after=None,
        snapshots_expired=result.get("expired_snapshots", result.get("snapshots_past_window")),
        orphan_files=result.get("orphan_files"),
        orphan_bytes=result.get("orphan_bytes"),
        error=result.get("error"),
    )


def render(report: MaintenanceReport) -> str:
    mode = "dry run, nothing deleted" if report.dry_run else "applied"
    header = ("TABLE", "BEFORE", "AFTER", "EXPIRED", "ORPHANS", "ERROR")
    rows = [
        (
            t.table,
            _cell(t.snapshots_before),
            _cell(t.snapshots_after),
            _cell(t.snapshots_expired),
            _cell(t.orphan_files),
            t.error or "",
        )
        for t in report.tables
    ]
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    lines = [f"{report.job} on {report.stage} ({mode}), Dagster run {report.run_id}"]
    for row in [header, *rows]:
        lines.append("  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip())
    return "\n".join(lines)


def _cell(value: int | None) -> str:
    return "-" if value is None else str(value)
