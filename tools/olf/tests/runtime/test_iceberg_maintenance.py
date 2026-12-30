"""`maintain_tables` against real Iceberg tables on local disk, with a stand-in for the Bergman binary.

The stand-in answers with the JSON Bergman 0.8.0 prints and records how it was called; the real binary is only in the
project-code image.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")  # PyIceberg's SQL catalog stands in for Polaris
pa = pytest.importorskip("pyarrow")
from openlakeforge_runtime.iceberg_maintenance import maintain_tables  # noqa: E402
from pyiceberg.catalog import Catalog, load_catalog  # noqa: E402

TOKEN, SECRET = "polaris-token", "storage-secret"
_BERGMAN = """#!{python}
import json, os, pathlib, sys
here = pathlib.Path(__file__).parent
operation = sys.argv[sys.argv.index("--only") + 1]
config = pathlib.Path(sys.argv[sys.argv.index("--config") + 1]).read_text()
with open(here / "calls.jsonl", "a") as calls:
    calls.write(json.dumps({{"argv": sys.argv[1:], "config": config, "env": dict(os.environ)}}) + "\\n")
answer = json.loads((here / f"{{operation}}.json").read_text())
print(answer["stdout"])
print(answer["stderr"], file=sys.stderr)
sys.exit(answer["exit"])
"""


class _Bergman:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        binary = directory / "bergman"
        binary.write_text(_BERGMAN.format(python=sys.executable))
        binary.chmod(0o755)

    def answers(self, operation: str, report: object, *, exit_code: int = 0, stderr: str = "") -> None:
        """What the command answers whose first `--only` is `operation`."""
        stdout = report if isinstance(report, str) else json.dumps(report)
        answer = {"stdout": stdout, "stderr": stderr, "exit": exit_code}
        (self.directory / f"{operation}.json").write_text(json.dumps(answer))

    @property
    def calls(self) -> list[dict[str, Any]]:
        path = self.directory / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def bergman(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Bergman:
    directory = tmp_path / "bin"
    directory.mkdir()
    monkeypatch.setenv("PATH", str(directory), prepend=":")
    fake = _Bergman(directory)
    fake.answers("rewrite-manifests", _report())  # too few manifests to merge
    return fake


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    catalog = load_catalog(
        "test",
        **{
            "type": "sql",
            "uri": f"sqlite:///{tmp_path}/catalog.db",
            "warehouse": f"file://{tmp_path}",
            "token": TOKEN,
            "s3.endpoint": "http://store:8333",
            "s3.region": "",
            "s3.path-style-access": "true",
            "s3.access-key-id": "stage-key",
            "s3.secret-access-key": SECRET,
        },
    )
    for name in ("sales_gold.orders", "sales_gold.customers", "sales_silver.orders"):
        catalog.create_namespace_if_not_exists(name.split(".")[0])
        catalog.create_table(name, pa.schema([("id", pa.int64())]))
    return catalog


def _entry(table: str, **fields: Any) -> dict[str, Any]:
    return {"table": {"catalog": "openlakeforge", "namespace": ["sales_gold"], "name": table}, **fields}


def _operation(kind: str, **result: Any) -> dict[str, Any]:
    return {"kind": kind, "reason": "due", "result": result}


def _report(**operations: list[dict[str, Any]]) -> dict[str, Any]:
    tables = [_entry(table, operations=done) for table, done in operations.items()]
    return {"tables": tables, "deferred": [], "unexamined": []}


_REWRITTEN = {"data_files_read": 9, "data_files_written": 1}
_MERGED = {"manifests_before": 12, "manifests_after": 1}
_NO_ORPHANS = _operation("remove-orphans", result="no-op", detail="no orphans among 12 objects")
_SCANNED = _report(orders=[_NO_ORPHANS], customers=[_NO_ORPHANS])


def _maintain(catalog: Catalog, *, dry_run: bool = False, compact: bool = False) -> dict[str, dict]:
    results = maintain_tables(
        catalog,
        ["sales_gold", "not_built_gold"],
        compact=compact,
        older_than_days=7,
        retain_last=10,
        orphan_delay_days=7,
        dry_run=dry_run,
        log=lambda message, fields: None,
    )
    return {result["table"]: result for result in results}


def test_each_operation_is_its_own_command_and_no_secret_is_written(catalog: Catalog, bergman: _Bergman) -> None:
    freed = {"snapshots_expired": 4, "files_deleted": 9, "bytes_deleted": 900}
    expiry = _operation("expire-snapshots", result="succeeded", changes=freed)
    bergman.answers("expire-snapshots", _report(orders=[expiry]))
    strays = _operation("remove-orphans", result="succeeded", changes={"files_deleted": 2, "bytes_deleted": 50})
    bergman.answers("remove-orphans", _report(orders=[strays], customers=[_NO_ORPHANS]))

    bergman.answers("compact", _report())

    results = _maintain(catalog, compact=True)

    assert results["orders"] == {
        "schema": "sales_gold",
        "table": "orders",
        "dry_run": False,
        "expired_snapshots": 4,
        "orphan_files": 11,
        "orphan_bytes": 950,
    }
    assert results["customers"]["expired_snapshots"] == results["customers"]["orphan_files"] == 0
    assert [call["argv"][:3] for call in bergman.calls] == [
        ["run", "--only", "compact"],
        ["run", "--only", "rewrite-manifests"],
        ["run", "--only", "expire-snapshots"],
        ["run", "--only", "remove-orphans"],
    ]
    for call in bergman.calls:
        config = tomllib.loads(call["config"])
        assert {rule["match"] for rule in config["rules"]} == {
            "openlakeforge.sales_gold.orders",
            "openlakeforge.sales_gold.customers",
        }
        # Nothing is left for a policy stored in the catalog or a table's properties to decide.
        assert config["defaults"] == {
            "compaction": {"enabled": True, "max_sort_memory": 512 * 1024**2, "trigger": {"min_file_age": "0s"}},
            "manifests": {"rewrite": True, "min_count_to_merge": 10},
            "snapshots": {"enabled": True, "max_age": "7d", "min_to_keep": 10, "delete_files": True},
            "orphans": {"enabled": True, "mode": "delete", "older_than": "7d"},
        }
        assert call["env"][config["catalogs"][0]["token_env"]] == TOKEN
        assert call["env"]["AWS_SECRET_ACCESS_KEY"] == SECRET
        assert TOKEN not in call["config"] and SECRET not in call["config"]


def test_the_dry_run_plans_the_rewrites_and_the_expiry_and_only_counts_orphans(
    catalog: Catalog, bergman: _Bergman
) -> None:
    due = {"kind": "compact", "reason": "9 small files", "estimate": {"snapshots_removed": 0}}
    bergman.answers("compact", _report(orders=[due]))
    due = {"kind": "rewrite-manifests", "reason": "12 small", "estimate": {"input_files": 12, "snapshots_removed": 0}}
    bergman.answers("rewrite-manifests", _report(orders=[due]))
    due = {"kind": "expire-snapshots", "reason": "oldest is 9d old", "estimate": {"snapshots_removed": 3}}
    bergman.answers("expire-snapshots", _report(orders=[due]))
    found = '7 orphans totalling 1.2 MiB found in 90 objects (dry run; set mode = "delete" to remove them)'
    scan = _operation("remove-orphans", result="no-op", detail=found)
    bergman.answers("remove-orphans", _report(orders=[scan], customers=[scan]))

    orders = _maintain(catalog, dry_run=True, compact=True)["orders"]

    assert (orders["compaction"], orders["detail"], orders["expired_snapshots"]) == ("due", "9 small files", 4)
    assert orders["manifests_before"] == 12 and "manifests_after" not in orders
    assert orders["orphan_files"] == 7
    assert "orphan_bytes" not in orders
    assert [call["argv"][0] for call in bergman.calls] == ["plan", "plan", "plan", "run"]
    assert all(tomllib.loads(call["config"])["defaults"]["orphans"]["mode"] == "dry-run" for call in bergman.calls)


def test_a_table_bergman_cannot_read_is_an_error_with_its_reason(catalog: Catalog, bergman: _Bergman) -> None:
    unread = {"catalog": "openlakeforge", "namespace": ["sales_gold"], "table": "orders", "error": "PermissionDenied"}
    bergman.answers("expire-snapshots", _report() | {"unexamined": [unread]}, exit_code=2)
    bergman.answers("remove-orphans", _report() | {"unexamined": [unread]}, exit_code=2)

    results = _maintain(catalog)

    assert results["orders"]["error"] == "PermissionDenied"
    assert "does not mention" in results["customers"]["error"]


@pytest.mark.parametrize("namespace", [["sales_gold"], []])
def test_a_namespace_or_catalog_that_cannot_be_listed_fails_each_of_its_tables(
    catalog: Catalog, bergman: _Bergman, namespace: list[str]
) -> None:
    unlisted = {"catalog": "openlakeforge", "namespace": namespace, "error": "403 Forbidden"}
    bergman.answers("expire-snapshots", _report() | {"unexamined": [unlisted]})
    bergman.answers("remove-orphans", _report() | {"unexamined": [unlisted]})

    assert {result["error"] for result in _maintain(catalog).values()} == {"403 Forbidden"}


def test_a_table_the_policy_keeps_bergman_from_is_explained_and_not_an_error(
    catalog: Catalog, bergman: _Bergman
) -> None:
    note = "gc.enabled is false. Snapshot expiration and orphan removal are refused"
    explained = {"tables": [_entry("orders", operations=[], notes=[note]), _entry("customers", operations=[])]}
    bergman.answers("expire-snapshots", explained)
    bergman.answers("remove-orphans", explained)

    orders = _maintain(catalog)["orders"]

    assert "error" not in orders
    assert orders["notes"] == [note]


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        (
            _operation("compact", result="succeeded", detail="9 into 1", changes=_REWRITTEN),
            {"compaction": "succeeded", "detail": "9 into 1", **_REWRITTEN},
        ),
        (
            _operation("compact", result="conflicted", detail="main moved"),
            {"compaction": "conflicted", "detail": "main moved"},
        ),
        (
            _operation("compact", result="refused", reason="no field ids"),
            {"compaction": "refused", "detail": "no field ids"},
        ),
        (_operation("compact", result="failed", error="out of disk"), {"error": "compact: out of disk"}),
        (
            _operation("rewrite-manifests", result="succeeded", detail="12 into 1", changes=_MERGED),
            _MERGED,
        ),
        (
            _operation("rewrite-manifests", result="refused", reason="unreadable partitions"),
            {"notes": ["rewrite-manifests: unreadable partitions"]},
        ),
        (
            _operation("rewrite-manifests", result="failed", error="out of disk"),
            {"error": "rewrite-manifests: out of disk"},
        ),
        (
            _operation("expire-snapshots", result="conflicted", detail="main moved"),
            {"notes": ["expire-snapshots: main moved"]},
        ),
        (
            _operation("expire-snapshots", result="refused", reason="gc is off"),
            {"error": "expire-snapshots: gc is off"},
        ),
    ],
)
def test_each_outcome_of_an_operation(
    catalog: Catalog, bergman: _Bergman, operation: dict[str, Any], expected: dict[str, Any]
) -> None:
    for kind in ("compact", "rewrite-manifests", "expire-snapshots"):
        bergman.answers(kind, _report(orders=[operation]) if operation["kind"] == kind else _report())
    bergman.answers("remove-orphans", _SCANNED)

    orders = _maintain(catalog, compact=True)["orders"]

    counts = {"schema", "table", "dry_run", "expired_snapshots", "orphan_files", "orphan_bytes"}
    assert {key: value for key, value in orders.items() if key not in counts} == expected


def test_a_crash_of_one_command_still_removes_orphans_and_fails_the_tables(catalog: Catalog, bergman: _Bergman) -> None:
    bergman.answers("expire-snapshots", "", exit_code=1, stderr="error: catalog unreachable")
    bergman.answers("remove-orphans", _SCANNED)

    results = _maintain(catalog)

    assert all("bergman run exited 1: error: catalog unreachable" in result["error"] for result in results.values())
    assert bergman.calls[-1]["argv"][:3] == ["run", "--only", "remove-orphans"]


def test_no_table_means_no_call(catalog: Catalog, bergman: _Bergman) -> None:
    results = maintain_tables(
        catalog,
        ["not_built_gold"],
        compact=True,
        older_than_days=7,
        retain_last=10,
        orphan_delay_days=7,
        dry_run=False,
        log=lambda message, fields: None,
    )

    assert results == bergman.calls == []
