"""Maintenance of the Iceberg tables Polaris catalogs, with the Bergman command line in the run pod."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

_CATALOG = "openlakeforge"
_TOKEN_ENV = "BERGMAN_CATALOG_TOKEN"
# One table at a time, two threads and a 512 MiB pool keep Bergman inside the `small` run pod's 2 GiB beside
# Dagster; its defaults are four tables, 1 GiB each and every core of the node.
_LIMITS = "[limits]\nmax_parallel_tables = 1\ncompaction_parallelism = 2\n"
# dbt-polars leaves one manifest of deleted entries per build (apache/iceberg-python#4165), and only a merge drops them.
# Bergman merges from this many small ones; its default, 100, is 14 weeks of daily builds.
_MIN_MANIFESTS = 10
# A dry-run scan reports its count only in this sentence (Bergman 0.8.0).
_DRY_RUN_ORPHANS = re.compile(r"(\d+) orphans totalling ")


def _toml(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


def _policy(*, compact: bool, older_than_days: int, retain_last: int, orphan_delay_days: int, dry_run: bool) -> str:
    # Every setting is explicit: a policy stored in Polaris, or a table's own properties, fill what is left unset.
    # `min_file_age`: Bergman's default, an hour, never compacts an unpartitioned table loaded more often than that. It
    # only saves Bergman a lost commit: whichever of it and a concurrent load commits second sees the other's commit.
    return f"""[defaults.compaction]
enabled = {str(compact).lower()}
max_sort_memory = 536870912
[defaults.compaction.trigger]
min_file_age = "0s"
[defaults.manifests]
rewrite = true
min_count_to_merge = {_MIN_MANIFESTS}
[defaults.snapshots]
enabled = true
max_age = "{older_than_days}d"
min_to_keep = {retain_last}
delete_files = true
[defaults.orphans]
enabled = true
mode = "{"dry-run" if dry_run else "delete"}"
older_than = "{orphan_delay_days}d"
"""


def _config(properties: Mapping[str, Any], tables: Iterable[tuple[str, str]], policy: str) -> str:
    lines = [_LIMITS, "[[catalogs]]", f"name = {_toml(_CATALOG)}"]
    lines += [f"{key} = {_toml(properties[key])}" for key in ("uri", "warehouse")]
    lines += [f"token_env = {_toml(_TOKEN_ENV)}", "[catalogs.properties]"]
    lines += [
        f"{_toml(key)} = {_toml(properties[key])}"
        for key in ("s3.endpoint", "s3.region", "s3.path-style-access")
        if properties.get(key)
    ]
    lines.append(policy)
    lines += [f"[[rules]]\nmatch = {_toml(f'{_CATALOG}.{schema}.{table}')}" for schema, table in tables]
    return "\n".join(lines) + "\n"


def _bergman(command: str, operation: str, config: Path, env: Mapping[str, str]) -> dict[str, Any]:
    argv = ["bergman", command, "--only", operation, "--format", "json", "--config", str(config)]
    done = subprocess.run(argv, env=dict(env), capture_output=True, text=True, check=False)
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"bergman {command} exited {done.returncode}: {done.stderr.strip()[-500:]}") from None


def _entry(report: Mapping[str, Any], table: tuple[str, str]) -> dict[str, Any] | None:
    for entry in report["tables"]:
        if (".".join(entry["table"]["namespace"]), entry["table"]["name"]) == table:
            return entry
    return None


def _unexamined(report: Mapping[str, Any], table: tuple[str, str]) -> str | None:
    schema, name = table
    for entry in report.get("unexamined", []):
        # Without a table it is a whole namespace that could not be listed; without a namespace, the catalog.
        if ".".join(entry["namespace"]) in ("", schema) and entry.get("table") in (None, name):
            return entry["error"]
    return None


def _record(result: dict[str, Any], operation: Mapping[str, Any]) -> None:
    """Add one operation of a plan or a run to the table's result."""
    kind, outcome = operation["kind"], operation.get("result")
    if outcome is None:  # a plan
        if kind == "compact":
            result |= {"compaction": "due", "detail": operation["reason"]}
        elif kind == "rewrite-manifests":
            result["manifests_before"] = operation["estimate"]["input_files"]
            result["expired_snapshots"] += 1  # the merge's own snapshot can push one out of the `retain_last` newest
        else:
            result["expired_snapshots"] += operation["estimate"]["snapshots_removed"]
        return
    text = outcome.get("detail") or outcome.get("reason") or outcome.get("error") or ""
    rewrite = kind in ("compact", "rewrite-manifests")
    # A refused rewrite left the table as it was. A refused deletion means the table's files are not where its
    # metadata says, which someone has to look at.
    if outcome["result"] == "failed" or (outcome["result"] == "refused" and not rewrite):
        result.setdefault("error", f"{kind}: {text}")
        return
    changes = outcome.get("changes", {})
    if kind == "compact":
        result |= {"compaction": outcome["result"], "detail": text}
        result |= {key: changes[key] for key in ("data_files_read", "data_files_written") if key in changes}
        return
    result |= {key: changes[key] for key in ("manifests_before", "manifests_after") if key in changes}
    result["expired_snapshots"] += changes.get("snapshots_expired", 0)
    result["orphan_files"] += changes.get("files_deleted", 0)
    if "orphan_bytes" in result:
        result["orphan_bytes"] += changes.get("bytes_deleted", 0)
    if outcome["result"] in ("conflicted", "refused"):
        result.setdefault("notes", []).append(f"{kind}: {text}")
    if counted := _DRY_RUN_ORPHANS.match(text):
        result["orphan_files"] = int(counted[1])


def maintain_tables(
    catalog: Any,
    schemas: Iterable[str],
    *,
    compact: bool,
    older_than_days: int,
    retain_last: int,
    orphan_delay_days: int,
    dry_run: bool,
    log: Callable[[str, dict], None],
) -> list[dict[str, Any]]:
    """Rewrite small files (`compact`), merge manifests, expire snapshots, then remove orphan files.

    One result per table. A namespace that does not exist yet has no tables. A failing table does not stop the others;
    the caller fails the run on any `error`. A commit that lost to another writer is not one: the next run retries.
    `orphan_files` counts every file deleted, those the expiry freed included. The dry run changes nothing, and its
    `expired_snapshots` is an upper bound, except for what the snapshots of a compaction push out.
    """
    from pyiceberg.exceptions import NoSuchNamespaceError

    tables: list[tuple[str, str]] = []
    for schema in schemas:
        try:
            tables += [(schema, identifier[-1]) for identifier in sorted(catalog.list_tables(schema))]
        except NoSuchNamespaceError:
            continue
    if not tables:
        return []

    counts = {"expired_snapshots": 0, "orphan_files": 0}
    if not dry_run:  # a dry run prints the size only rounded, as "1.2 MiB"
        counts["orphan_bytes"] = 0
    found: dict[tuple[str, str], dict[str, Any]] = {table: dict(counts) for table in tables}
    properties = catalog.properties
    env = {
        **os.environ,
        _TOKEN_ENV: properties["token"],
        "AWS_ACCESS_KEY_ID": properties["s3.access-key-id"],
        "AWS_SECRET_ACCESS_KEY": properties["s3.secret-access-key"],
    }
    policy = _policy(
        compact=compact,
        older_than_days=older_than_days,
        retain_last=retain_last,
        orphan_delay_days=orphan_delay_days,
        dry_run=dry_run,
    )
    # One command per operation: if one exits without a report, the others still run.
    planning = "plan" if dry_run else "run"
    steps = [(planning, "compact")] if compact else []
    steps += [(planning, "rewrite-manifests"), (planning, "expire-snapshots"), ("run", "remove-orphans")]
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "bergman.toml"
        config.write_text(_config(properties, tables, policy))
        for command, operation in steps:
            try:
                report = _bergman(command, operation, config, env)
            except RuntimeError as error:  # the other steps still run
                for result in found.values():
                    result.setdefault("error", str(error))
                continue
            for table, result in found.items():
                entry = _entry(report, table)
                if entry is None:
                    reason = _unexamined(report, table)
                    # Orphans are looked for in every table, so that report also proves each was examined.
                    if reason or operation == "remove-orphans":
                        result.setdefault("error", reason or "Bergman's report does not mention this table")
                    continue
                for done in entry["operations"]:
                    _record(result, done)
                notes = result.get("notes", [])
                if new := [note for note in entry.get("notes", []) if note not in notes]:
                    result["notes"] = notes + new

    results = [
        {"schema": schema, "table": table, "dry_run": dry_run, **result} for (schema, table), result in found.items()
    ]
    for result in results:
        log("Maintained Iceberg table", result)
    return results
