"""`compact_gold` against real Iceberg tables on local disk, with a stand-in for the Bergman binary.

The stand-in answers with the JSON Bergman 0.7.0 prints and records how it was called; the real binary is only in the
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
from openlakeforge_runtime.gold_compaction import compact_gold  # noqa: E402
from pyiceberg.catalog import Catalog, load_catalog  # noqa: E402

TOKEN, SECRET = "polaris-token", "storage-secret"
_BERGMAN = """#!{python}
import json, os, pathlib, sys
here = pathlib.Path(__file__).parent
command = sys.argv[1]
config = pathlib.Path(sys.argv[sys.argv.index("--config") + 1]).read_text()
with open(here / "calls.jsonl", "a") as calls:
    calls.write(json.dumps({{"argv": sys.argv[1:], "config": config, "env": dict(os.environ)}}) + "\\n")
answer = json.loads((here / f"{{command}}.json").read_text())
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

    def answers(self, command: str, report: object, *, exit_code: int = 0, stderr: str = "") -> None:
        stdout = report if isinstance(report, str) else json.dumps(report)
        answer = {"stdout": stdout, "stderr": stderr, "exit": exit_code}
        (self.directory / f"{command}.json").write_text(json.dumps(answer))

    @property
    def calls(self) -> list[dict[str, Any]]:
        path = self.directory / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def bergman(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Bergman:
    directory = tmp_path / "bin"
    directory.mkdir()
    monkeypatch.setenv("PATH", str(directory), prepend=":")
    return _Bergman(directory)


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


def _plan(*, due: tuple[str, ...] = (), **uneventful: dict[str, str]) -> dict[str, Any]:
    return {
        "tables": [_entry(table, operations=[{"kind": "compact", "reason": "9 small files"}]) for table in due],
        "uneventful": [_entry(table, reason=reason) for table, reason in uneventful.items()],
        "unexamined": [],
    }


def _report(table: str, **result: Any) -> dict[str, Any]:
    return {"tables": [_entry(table, operations=[{"kind": "compact", "result": result}])]}


def _compact(catalog: Catalog, *, dry_run: bool = False) -> dict[str, dict]:
    results = compact_gold(catalog, ["sales_gold", "not_built_gold"], dry_run=dry_run, log=lambda message, fields: None)
    return {result["table"]: result for result in results}


def test_only_due_gold_tables_are_compacted_and_no_secret_is_written(catalog: Catalog, bergman: _Bergman) -> None:
    bergman.answers("plan", _plan(due=("orders",), customers={"reason": "healthy"}))
    changes = {"data_files_read": 9, "data_files_written": 1, "data_bytes_read": 900}
    bergman.answers("run", _report("orders", result="succeeded", detail="9 files into 1", changes=changes))

    results = _compact(catalog)

    assert results["orders"] == {
        "schema": "sales_gold",
        "table": "orders",
        "dry_run": False,
        "compaction": "succeeded",
        "detail": "9 files into 1",
        "data_files_read": 9,
        "data_files_written": 1,
    }
    assert results["customers"]["compaction"] == "healthy"
    for call in bergman.calls:
        # Bergman expires snapshots by default, and a policy stored in the catalog can enable the rest.
        assert call["argv"][1:3] == ["--only", "compact"]
        config = tomllib.loads(call["config"])
        assert config["defaults"]["snapshots"] == config["defaults"]["orphans"] == {"enabled": False}
        assert config["defaults"]["manifests"] == {"rewrite": False}
        assert {rule["match"] for rule in config["rules"]} == {
            "openlakeforge.sales_gold.orders",
            "openlakeforge.sales_gold.customers",
        }
        assert call["env"][config["catalogs"][0]["token_env"]] == TOKEN
        assert call["env"]["AWS_SECRET_ACCESS_KEY"] == SECRET
        assert TOKEN not in call["config"] and SECRET not in call["config"]


def test_a_table_bergman_cannot_read_is_an_error_with_its_reason(catalog: Catalog, bergman: _Bergman) -> None:
    unread = {"catalog": "openlakeforge", "namespace": ["sales_gold"], "table": "orders", "error": "PermissionDenied"}
    bergman.answers("plan", _plan() | {"unexamined": [unread]})

    results = _compact(catalog)

    assert results["orders"]["error"] == "PermissionDenied"
    assert "does not mention" in results["customers"]["error"]
    assert [call["argv"][0] for call in bergman.calls] == ["plan"]


@pytest.mark.parametrize("namespace", [["sales_gold"], []])
def test_a_namespace_or_catalog_that_cannot_be_listed_fails_each_of_its_tables(
    catalog: Catalog, bergman: _Bergman, namespace: list[str]
) -> None:
    unlisted = {"catalog": "openlakeforge", "namespace": namespace, "error": "403 Forbidden"}
    bergman.answers("plan", _plan() | {"unexamined": [unlisted]})

    assert {result["error"] for result in _compact(catalog).values()} == {"403 Forbidden"}


def test_a_table_the_plan_only_explains_is_refused_and_not_an_error(catalog: Catalog, bergman: _Bergman) -> None:
    plan = _plan(customers={"reason": "healthy"})
    plan["tables"] = [_entry("orders", operations=[], notes=["Bergman writes only Parquet"])]
    bergman.answers("plan", plan)

    orders = _compact(catalog)["orders"]

    assert (orders["compaction"], orders["detail"]) == ("refused", "Bergman writes only Parquet")
    assert [call["argv"][0] for call in bergman.calls] == ["plan"]


def test_the_dry_run_reports_what_is_due_and_runs_nothing(catalog: Catalog, bergman: _Bergman) -> None:
    bergman.answers("plan", _plan(due=("orders",), customers={"reason": "settling"}))

    results = _compact(catalog, dry_run=True)

    assert (results["orders"]["compaction"], results["orders"]["detail"]) == ("due", "9 small files")
    assert results["customers"]["compaction"] == "settling"
    assert [call["argv"][0] for call in bergman.calls] == ["plan"]


@pytest.mark.parametrize(
    ("report", "exit_code", "expected"),
    [
        (_report("orders", result="conflicted", detail="branch main has changed"), 0, {"compaction": "conflicted"}),
        (_report("orders", result="refused", reason="column b was renamed"), 2, {"compaction": "refused"}),
        (_report("orders", result="failed", error="out of disk"), 2, {"error": "out of disk"}),
        ({"tables": []}, 0, {"error": "Bergman's report does not mention this table"}),
    ],
)
def test_each_outcome_of_a_due_table(
    catalog: Catalog, bergman: _Bergman, report: dict, exit_code: int, expected: dict
) -> None:
    bergman.answers("plan", _plan(due=("orders",), customers={"reason": "healthy"}))
    bergman.answers("run", report, exit_code=exit_code)

    result = _compact(catalog)["orders"]

    assert {key: result.get(key) for key in ("compaction", "error") if key in result} == expected


def test_a_crash_names_the_command_and_its_message(catalog: Catalog, bergman: _Bergman) -> None:
    bergman.answers("plan", "", exit_code=1, stderr="invalid config")

    with pytest.raises(RuntimeError, match="bergman plan exited 1: invalid config"):
        _compact(catalog)
