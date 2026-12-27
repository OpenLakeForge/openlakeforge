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
# PyIceberg's `add_files` sets it. Bergman 0.6.0 can swap two columns of an imported file whose column order
# differs from the table's (hupe1980/bergman#9), so a table that carries it is left alone.
_IMPORTED_FILES_PROPERTY = "schema.name-mapping.default"
# One table at a time, two threads and a 512 MiB pool keep Bergman inside the `small` run pod's 2 GiB beside
# Dagster; its defaults are four tables, 1 GiB each and every core of the node.
_LIMITS = "[limits]\nmax_parallel_tables = 1\ncompaction_parallelism = 2\n"
_POLICY = "[defaults.compaction]\nenabled = true\nmax_sort_memory = 536870912\n"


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
    # `--only compact` also drops what a policy stored in Polaris would enable, such as orphan removal.
    argv = ["bergman", command, "--only", "compact", "--format", "json", "--config", str(config)]
    done = subprocess.run(argv, env=dict(env), capture_output=True, text=True, check=False)
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"bergman {command} exited {done.returncode}: {done.stderr.strip()[-500:]}") from None


def _key(entry: Mapping[str, Any]) -> tuple[str, str]:
    return ".".join(entry["table"]["namespace"]), entry["table"]["name"]


def _planned(plan: Mapping[str, Any], table: tuple[str, str]) -> dict[str, str]:
    for entry in plan["tables"]:
        if _key(entry) == table and entry["operations"]:
            return {"compaction": "due", "detail": entry["operations"][0]["reason"]}
    for entry in plan["uneventful"]:
        if _key(entry) == table and entry["reason"]["reason"] not in ("failed", "unmatched"):
            return {"compaction": entry["reason"]["reason"]}
        if _key(entry) == table:
            # Bergman exits 0 when it cannot read a table; only the plan says so.
            return {"error": entry["reason"].get("error", "Bergman matched no rule to this table")}
    return {"error": "Bergman's plan does not mention this table"}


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
    return {"error": "Bergman planned this table but reported no result for it"}


def compact_gold(
    catalog: Any, schemas: Iterable[str], *, dry_run: bool, log: Callable[[str, dict], None]
) -> list[dict[str, Any]]:
    """Rewrite the small files of every Gold table that needs it, one result per table.

    Bergman decides which tables are due and leaves one alone until its newest file is an hour old. The dry run
    reports that decision. A commit that lost to another writer is `conflicted`, not an error: the next run retries.
    """
    from pyiceberg.exceptions import NoSuchNamespaceError

    found: dict[tuple[str, str], dict[str, Any]] = {}
    for schema in schemas:
        try:
            identifiers = sorted(catalog.list_tables(schema))
        except NoSuchNamespaceError:
            continue
        for identifier in identifiers:
            result: dict[str, Any] = {}
            try:
                if _IMPORTED_FILES_PROPERTY in catalog.load_table(identifier).properties:
                    result = {"compaction": "skipped", "detail": f"{_IMPORTED_FILES_PROPERTY} is set"}
            except Exception as error:  # recorded per table, then the caller fails the run
                result = {"error": str(error)}
            found[schema, identifier[-1]] = result

    tables = [table for table, result in found.items() if not result]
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
            found.update({table: _planned(plan, table) for table in tables})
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
