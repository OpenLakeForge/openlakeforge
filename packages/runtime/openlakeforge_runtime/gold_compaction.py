"""Compaction of the Gold tables Polaris catalogs, with the Bergman command line in the run pod."""

from __future__ import annotations

import json
import os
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
# The rest is off explicitly: Bergman expires snapshots by default, and a policy stored in Polaris fills what is left
# unset. `--only compact` would drop that work, and with it the table from the plan, so a healthy table would read as
# one Bergman never examined.
_POLICY = """[defaults.compaction]
enabled = true
max_sort_memory = 536870912
[defaults.snapshots]
enabled = false
[defaults.manifests]
rewrite = false
[defaults.orphans]
enabled = false
"""


def _toml(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


def _config(properties: Mapping[str, Any], tables: Iterable[tuple[str, str]]) -> str:
    lines = [_LIMITS, "[[catalogs]]", f"name = {_toml(_CATALOG)}"]
    lines += [f"{key} = {_toml(properties[key])}" for key in ("uri", "warehouse")]
    lines += [f"token_env = {_toml(_TOKEN_ENV)}", "[catalogs.properties]"]
    lines += [
        f"{_toml(key)} = {_toml(properties[key])}"
        for key in ("s3.endpoint", "s3.region", "s3.path-style-access")
        if properties.get(key)
    ]
    lines.append(_POLICY)
    lines += [f"[[rules]]\nmatch = {_toml(f'{_CATALOG}.{schema}.{table}')}" for schema, table in tables]
    return "\n".join(lines) + "\n"


def _bergman(command: str, config: Path, env: Mapping[str, str]) -> dict[str, Any]:
    # The policy turns every deletion off; `--only compact` makes that hold whatever the policy resolves to.
    argv = ["bergman", command, "--only", "compact", "--format", "json", "--config", str(config)]
    done = subprocess.run(argv, env=dict(env), capture_output=True, text=True, check=False)
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"bergman {command} exited {done.returncode}: {done.stderr.strip()[-500:]}") from None


def _key(entry: Mapping[str, Any]) -> tuple[str, str]:
    return ".".join(entry["table"]["namespace"]), entry["table"]["name"]


def _unexamined(report: Mapping[str, Any], table: tuple[str, str]) -> str:
    schema, name = table
    for entry in report.get("unexamined", []):
        # Without a table it is a whole namespace that could not be listed; without a namespace, the catalog.
        if ".".join(entry["namespace"]) in ("", schema) and entry.get("table") in (None, name):
            return entry["error"]
    return "Bergman's report does not mention this table"


def _planned(plan: Mapping[str, Any], table: tuple[str, str]) -> dict[str, str]:
    for entry in plan["tables"]:
        if _key(entry) == table and entry["operations"]:
            return {"compaction": "due", "detail": entry["operations"][0]["reason"]}
        if _key(entry) == table:
            return {"compaction": "refused", "detail": "; ".join(entry["notes"])}
    for entry in plan["uneventful"]:
        if _key(entry) == table and entry["reason"]["reason"] != "unmatched":
            return {"compaction": entry["reason"]["reason"]}
    return {"error": _unexamined(plan, table)}


def _outcome(report: Mapping[str, Any], table: tuple[str, str]) -> dict[str, Any]:
    for entry in report["tables"]:
        if _key(entry) == table and entry["operations"]:
            result = entry["operations"][0]["result"]
            text = result.get("detail") or result.get("reason") or result.get("error") or ""
            if result["result"] == "failed":
                return {"error": text}
            changes = result.get("changes", {})
            counts = {key: changes[key] for key in ("data_files_read", "data_files_written") if key in changes}
            return {"compaction": result["result"], "detail": text, **counts}
    return {"error": _unexamined(report, table)}


def compact_gold(
    catalog: Any, schemas: Iterable[str], *, dry_run: bool, log: Callable[[str, dict], None]
) -> list[dict[str, Any]]:
    """Rewrite the small files of every Gold table that needs it, one result per table.

    Bergman decides which tables are due and leaves one alone until its newest file is an hour old. The dry run
    reports that decision. A commit that lost to another writer is `conflicted`, not an error: the next run retries.
    """
    from pyiceberg.exceptions import NoSuchNamespaceError

    tables: list[tuple[str, str]] = []
    for schema in schemas:
        try:
            tables += [(schema, identifier[-1]) for identifier in sorted(catalog.list_tables(schema))]
        except NoSuchNamespaceError:
            continue

    found: dict[tuple[str, str], dict[str, Any]] = {}
    if tables:
        properties = catalog.properties
        env = {
            **os.environ,
            _TOKEN_ENV: properties["token"],
            "AWS_ACCESS_KEY_ID": properties["s3.access-key-id"],
            "AWS_SECRET_ACCESS_KEY": properties["s3.secret-access-key"],
        }
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "bergman.toml"
            config.write_text(_config(properties, tables))
            plan = _bergman("plan", config, env)
            found = {table: _planned(plan, table) for table in tables}
            due = [table for table in tables if found[table].get("compaction") == "due"]
            if due and not dry_run:
                report = _bergman("run", config, env)
                found.update({table: _outcome(report, table) for table in due})

    results = [
        {"schema": schema, "table": table, "dry_run": dry_run, **result} for (schema, table), result in found.items()
    ]
    for result in results:
        log("Compacted Gold table", result)
    return results
