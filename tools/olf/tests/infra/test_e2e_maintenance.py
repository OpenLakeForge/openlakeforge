import contextlib
import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import E2E_INVENTORY, e2e_cfg
from openlakeforge_services.dagster import DagsterClient

from olf.common.profile import MaintenanceEngine
from olf.infra import maintenance
from olf.infra.e2e import _maintenance, _trino
from olf.infra.e2e._shell import E2EError

_TABLE = re.compile(r'"([^"]+)"\."([^"$]+)\$snapshots"')


def _metadata_response(entries: list[dict[str, Any]]) -> dict[str, Any]:
    events = [{"__typename": "RunStartEvent"}, {"__typename": "ExecutionStepOutputEvent", "metadataEntries": entries}]
    return {"data": {"logsForRun": {"__typename": "EventConnection", "events": events}}}


def _entries(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Dagster's typed GraphQL entries for `metadata`, as the op's `add_output_metadata` records them."""
    entries = []
    for label, value in metadata.items():
        if isinstance(value, bool):
            entries.append({"__typename": "BoolMetadataEntry", "label": label, "boolValue": value})
        elif isinstance(value, int):
            entries.append({"__typename": "IntMetadataEntry", "label": label, "intRepr": str(value)})
        else:
            entries.append({"__typename": "JsonMetadataEntry", "label": label, "jsonString": json.dumps(value)})
    return entries


def test_run_output_metadata_decodes_the_typed_entries() -> None:
    tables = [{"entity": "orders", "expired_snapshots": 0, "kept_snapshots": 2}]
    response = _metadata_response(
        [
            *_entries({"dry_run": True, "orphan_bytes": 2**40, "tables": tables}),
            {"__typename": "TextMetadataEntry", "label": "note", "text": "hi"},
        ]
    )
    client = DagsterClient("http://dagster/graphql", request_json=lambda _query, _variables=None: response)

    assert maintenance.run_output_metadata(client, "run-1") == {
        "dry_run": True,
        "orphan_bytes": 2**40,
        "tables": tables,
        "note": "hi",
    }


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({"data": {"logsForRun": {"__typename": "PythonError", "message": "boom"}}}, "boom"),
        (_metadata_response([]), "no output metadata"),
    ],
)
def test_run_output_metadata_fails_without_metadata(response: dict[str, Any], message: str) -> None:
    client = DagsterClient("http://dagster/graphql", request_json=lambda _query, _variables=None: response)

    with pytest.raises(E2EError, match=message):
        maintenance.run_output_metadata(client, "run-1")


def test_table_state_counts_snapshots_and_rows_in_one_query(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    queries: list[str] = []

    def trino_query(_cfg: object, sql: str) -> str:
        queries.append(sql)
        return "sales_silver,orders,3,120\nsales_gold,daily,1,7\n"

    monkeypatch.setattr(_maintenance, "trino_query", trino_query)
    tables = [("sales_silver", "orders"), ("sales_gold", "daily")]

    assert _maintenance.table_state(e2e_cfg(tmp_path), tables) == {
        ("sales_silver", "orders"): (3, 120),
        ("sales_gold", "daily"): (1, 7),
    }
    (sql,) = queries
    assert _TABLE.findall(sql) == tables


def test_base_tables_lists_only_iceberg_tables(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    queries: list[str] = []

    def trino_query(_cfg: object, sql: str) -> str:
        queries.append(sql)
        return "daily\nweekly\n"

    monkeypatch.setattr(_maintenance, "trino_query", trino_query)

    assert _maintenance.base_tables(e2e_cfg(tmp_path), "sales_gold") == ["daily", "weekly"]
    (sql,) = queries
    assert "information_schema.tables" in sql
    assert "table_schema = 'sales_gold'" in sql
    assert "table_type = 'BASE TABLE'" in sql


def test_table_state_fails_when_a_table_is_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_maintenance, "trino_query", lambda _cfg, _sql: "sales_silver,orders,3,120\n")

    with pytest.raises(E2EError, match="expected"):
        _maintenance.table_state(e2e_cfg(tmp_path), [("sales_silver", "orders"), ("sales_gold", "daily")])


_GOLD = ("sales_gold", "daily")


def _result(**result: Any) -> dict[str, Any]:
    return {"results": [{"schema": _GOLD[0], "table": _GOLD[1], **result}]}


def _check(metadata: dict[str, Any], before: Any, after: Any, *, dry_run: bool, past: int = 0) -> Any:
    return _maintenance.check_result(metadata, before, after, dry_run=dry_run, past_window={_GOLD: past})


def test_a_dry_run_returns_its_candidates_and_must_remove_nothing() -> None:
    before = {_GOLD: (12, 5)}
    metadata = _result(expired_snapshots=3)

    assert _check(metadata, before, before, dry_run=True) == {_GOLD: 3}
    with pytest.raises(E2EError, match="went from 12 to 11 snapshots"):
        _check(metadata, before, {_GOLD: (11, 5)}, dry_run=True)


@pytest.mark.parametrize(("remaining", "ok"), [(12, True), (9, True), (8, False), (13, False)])
def test_a_real_run_removes_at_most_the_dry_run_candidates(remaining: int, ok: bool) -> None:
    with contextlib.nullcontext() if ok else pytest.raises(E2EError, match=f"went from 12 to {remaining}"):
        _check(_result(), {_GOLD: (12, 5)}, {_GOLD: (remaining, 5)}, dry_run=False, past=3)


def test_merging_manifests_adds_one_snapshot() -> None:
    merged = _result(expired_snapshots=2, manifests_before=12, manifests_after=1)

    _check(merged, {_GOLD: (12, 5)}, {_GOLD: (11, 5)}, dry_run=False, past=3)
    with pytest.raises(E2EError, match="went from 13 to 10 snapshots, 2 reported expired"):
        _check(merged, {_GOLD: (12, 5)}, {_GOLD: (10, 5)}, dry_run=False, past=3)


def test_the_expiry_a_merge_causes_must_have_been_counted_by_the_dry_run() -> None:
    merged = _result(expired_snapshots=1, manifests_before=12, manifests_after=1)

    _check(merged, {_GOLD: (10, 5)}, {_GOLD: (10, 5)}, dry_run=False, past=1)
    with pytest.raises(E2EError, match="went from 11 to 10 snapshots, 1 reported expired"):
        _check(merged, {_GOLD: (10, 5)}, {_GOLD: (10, 5)}, dry_run=False, past=0)


def test_a_real_run_removes_exactly_the_snapshots_it_reports() -> None:
    before, after = {_GOLD: (12, 5)}, {_GOLD: (10, 5)}
    _check(_result(expired_snapshots=2), before, after, dry_run=False, past=3)

    with pytest.raises(E2EError, match="went from 12 to 10 snapshots, 3 reported expired"):
        _check(_result(expired_snapshots=3), before, after, dry_run=False, past=3)


@pytest.mark.parametrize(
    ("metadata", "rows", "message"),
    [
        (_result(error="Access Denied"), 5, "sales_gold.daily failed: Access Denied"),
        ({"results": []}, 5, "no result for sales_gold.daily"),
        (_result(), 4, "changed row counts"),
    ],
)
def test_a_real_run_fails_on_an_error_a_missing_table_or_lost_rows(
    metadata: dict[str, Any], rows: int, message: str
) -> None:
    with pytest.raises(E2EError, match=message):
        _check(metadata, {_GOLD: (12, 5)}, {_GOLD: (12, rows)}, dry_run=False)


class _FakeStack:
    """Dagster and Trino for the full proof: each table holds 2 snapshots, none past the window."""

    def __init__(self, *, report_dry_run: bool | None = None, engine: str = "trino") -> None:
        self.engine = engine
        self.launches: list[tuple[str, Any]] = []
        self.report_dry_run = report_dry_run
        self.silver = {
            (domain.silver_namespace, entity.name): (2, 5)
            for domain in E2E_INVENTORY.domains
            for entity in E2E_INVENTORY.floe_entities(domain)
        }
        self.gold = {(product.gold_namespace, "mart"): (2, 5) for product in E2E_INVENTORY.products}

    def base_tables(self, _cfg: object, schema: str) -> list[str]:
        return [table for (namespace, table) in [*self.silver, *self.gold] if namespace == schema]

    def trino_query(self, _cfg: object, sql: str) -> str:
        state = {**self.silver, **self.gold}
        return "\n".join(f"{s},{t},{state[s, t][0]},{state[s, t][1]}" for s, t in _TABLE.findall(sql))

    def launch_and_poll(self, _cfg: object, _client: object, job: str, *, run_config: Any) -> str:
        self.launches.append((job, run_config))
        return f"run-{len(self.launches)}"

    def run_output_metadata(self, _client: object, run_id: str) -> dict[str, Any]:
        _job, run_config = self.launches[int(run_id.removeprefix("run-")) - 1]
        dry_run = run_config["ops"][maintenance.OP]["config"]["dry_run"]
        return {
            "dry_run": dry_run if self.report_dry_run is None else self.report_dry_run,
            "engine": self.engine,
            "results": [{"schema": s, "table": t, "expired_snapshots": 0} for s, t in [*self.silver, *self.gold]],
        }


def _cfg(tmp_path: Path, engine: str = "trino") -> Any:
    topology = SimpleNamespace(maintenance_engine=MaintenanceEngine(engine))
    return replace(e2e_cfg(tmp_path), deployment=SimpleNamespace(topology=topology))


def _install(monkeypatch: pytest.MonkeyPatch, stack: _FakeStack) -> None:
    monkeypatch.setattr(_maintenance, "dagster_client", lambda _cfg: contextlib.nullcontext(object()))
    for name in ("base_tables", "trino_query"):
        monkeypatch.setattr(_maintenance, name, getattr(stack, name))
    for name in ("launch_and_poll", "run_output_metadata"):
        monkeypatch.setattr(maintenance, name, getattr(stack, name))


def test_maintenance_runs_dry_then_for_real_then_again(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stack = _FakeStack()
    _install(monkeypatch, stack)

    _maintenance.check_iceberg_maintenance(_cfg(tmp_path))

    assert stack.launches == [
        ("iceberg_maintenance", {"ops": {"maintain_iceberg": {"config": {"dry_run": dry_run, "compact": False}}}})
        for dry_run in (True, False, False)
    ]


def test_the_rerun_also_compacts_with_bergman(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stack = _FakeStack(engine="bergman")
    _install(monkeypatch, stack)

    _maintenance.check_iceberg_maintenance(_cfg(tmp_path, "bergman"))

    configs = [config["ops"]["maintain_iceberg"]["config"] for _job, config in stack.launches]
    assert [(config["dry_run"], config["compact"]) for config in configs] == [
        (True, False),
        (False, False),
        (False, True),
    ]


@pytest.mark.parametrize(("rows", "ok"), [(5, True), (4, False)])
def test_the_rerun_may_compact_a_table_but_not_change_its_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: int, ok: bool
) -> None:
    stack = _FakeStack(engine="bergman")
    _install(monkeypatch, stack)

    def run_output_metadata(client: object, run_id: str) -> dict[str, Any]:
        metadata = stack.run_output_metadata(client, run_id)
        if run_id == "run-3":
            stack.silver[next(iter(stack.silver))] = (3, rows)
            metadata["results"][0]["compaction"] = "succeeded"
        return metadata

    monkeypatch.setattr(maintenance, "run_output_metadata", run_output_metadata)

    with contextlib.nullcontext() if ok else pytest.raises(E2EError, match="changed row counts"):
        _maintenance.check_iceberg_maintenance(_cfg(tmp_path, "bergman"))


def test_maintenance_fails_when_the_job_uses_another_engine_than_the_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, _FakeStack(engine="trino"))

    with pytest.raises(E2EError, match="used 'trino', the profile's maintenance engine is 'bergman'"):
        _maintenance.check_iceberg_maintenance(_cfg(tmp_path, "bergman"))


def test_maintenance_fails_when_a_rerun_changes_a_table(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stack = _FakeStack()
    _install(monkeypatch, stack)

    def run_output_metadata(client: object, run_id: str) -> dict[str, Any]:
        metadata = stack.run_output_metadata(client, run_id)
        if run_id == "run-1":  # the dry run counts a snapshot that only the rerun removes
            metadata["results"][0]["expired_snapshots"] = 1
        if run_id == "run-3":
            key = next(iter(stack.silver))
            stack.silver[key] = (1, stack.silver[key][1])
            metadata["results"][0]["expired_snapshots"] = 1
        return metadata

    monkeypatch.setattr(maintenance, "run_output_metadata", run_output_metadata)

    with pytest.raises(E2EError, match="iceberg_maintenance .*went from 2 to 1 snapshots|rerun changed tables"):
        _maintenance.check_iceberg_maintenance(_cfg(tmp_path))


def test_maintenance_fails_when_a_run_ignores_its_dry_run_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stack = _FakeStack(report_dry_run=False)
    _install(monkeypatch, stack)

    with pytest.raises(E2EError, match="iceberg_maintenance run run-1 reported dry_run=False, launched with True"):
        _maintenance.check_iceberg_maintenance(_cfg(tmp_path))
    assert len(stack.launches) == 1


def test_maintenance_needs_materialised_tables(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stack = _FakeStack()
    stack.gold = {}
    _install(monkeypatch, stack)

    with pytest.raises(E2EError, match="Trino lists none"):
        _maintenance.check_iceberg_maintenance(_cfg(tmp_path))
    assert stack.launches == []


@pytest.mark.parametrize(
    ("implementation", "catalog"),
    [
        ("catalog.iceberg_rest.polaris", True),
        ("catalog.iceberg_rest.polaris_on_aks", False),
        ("catalog.aws_glue", False),
    ],
)
def test_the_catalog_is_read_only_on_polaris(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, implementation: str, catalog: bool
) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_CATALOG_IMPLEMENTATION", implementation)
    daily = _trino.CatalogTable(2, 7, "1", None, "", 0, [])
    monkeypatch.setattr(_maintenance, "catalog_states", lambda _cfg, _schemas: {"sales_gold": {"daily": daily}})
    monkeypatch.setattr(_maintenance, "trino_query", lambda _cfg, _sql: "sales_gold,daily,1,5\n")
    monkeypatch.setattr(_maintenance, "stage_catalog_name", lambda _cfg: "olf")

    assert _maintenance.table_state(e2e_cfg(tmp_path), [_GOLD]) == {_GOLD: (2, 7) if catalog else (1, 5)}
