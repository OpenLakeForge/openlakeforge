"""Run the Iceberg maintenance job through Dagster and normalise its per-table results."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from openlakeforge_services.dagster import DagsterClient

from olf.infra.dagster_jobs import dagster_client, launch_and_poll
from olf.infra.stage_run import StageConfig, StageError

# The runtime's own job and op names (openlakeforge_runtime/product_dagster.py).
JOB, OP = "iceberg_maintenance", "maintain_iceberg"

LAYERS = ("silver", "gold")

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

    On a dry run `snapshots_expired` counts the candidates, an upper bound.
    Trino counts nothing else, and nothing at all on a real run. `orphan_files` is every file deleted, those the
    expiry freed included.
    """

    layer: str
    table: str
    snapshots_expired: int | None
    orphan_files: int | None
    orphan_bytes: int | None
    error: str | None


@dataclass(frozen=True)
class MaintenanceReport:
    stage: str
    job: str
    run_id: str
    dry_run: bool
    tables: list[TableResult]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_maintenance(cfg: StageConfig, *, layer: str | None, stage: str, dry_run: bool) -> MaintenanceReport:
    """Launch the job for `layer`, or for both, wait for it, and report. A failed run raises `StageError`."""
    with dagster_client(cfg) as client:
        run_id, metadata = run_job(cfg, client, {"dry_run": dry_run, "layers": [layer] if layer else list(LAYERS)})
    return MaintenanceReport(stage, JOB, run_id, dry_run, table_results(metadata))


def run_job(cfg: StageConfig, client: DagsterClient, config: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Launch the maintenance job with `config`, wait, and return its run id and output metadata."""
    run_id = launch_and_poll(cfg, client, JOB, run_config={"ops": {OP: {"config": dict(config)}}})
    metadata = run_output_metadata(client, run_id)
    if metadata.get("dry_run") is not config["dry_run"]:
        raise StageError(
            f"{JOB} run {run_id} reported dry_run={metadata.get('dry_run')!r}, launched with {config['dry_run']}."
        )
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


def table_results(metadata: dict[str, Any]) -> list[TableResult]:
    return [
        TableResult(
            layer=result["layer"],
            table=f"{result['schema']}.{result['table']}",
            snapshots_expired=result.get("expired_snapshots"),
            orphan_files=result.get("orphan_files"),
            orphan_bytes=result.get("orphan_bytes"),
            error=result.get("error"),
        )
        for result in metadata.get("results") or []
    ]


def render(report: MaintenanceReport) -> str:
    mode = "dry run, nothing deleted" if report.dry_run else "applied"
    header = ("TABLE", "EXPIRED", "ORPHANS", "ERROR")
    rows = [(t.table, _cell(t.snapshots_expired), _cell(t.orphan_files), t.error or "") for t in report.tables]
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    lines = [f"{report.job} on {report.stage} ({mode}), Dagster run {report.run_id}"]
    for row in [header, *rows]:
        lines.append("  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip())
    return "\n".join(lines)


def _cell(value: int | None) -> str:
    return "-" if value is None else str(value)
