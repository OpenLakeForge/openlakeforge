from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("dbt.adapters.duckdb")
pytest.importorskip("sqlalchemy")  # PyIceberg's SQL catalog stands in for Polaris
from dbt.adapters.duckdb import environments  # noqa: E402
from dbt.adapters.duckdb.credentials import DuckDBCredentials  # noqa: E402
from openlakeforge_runtime.dbt import duckdb_iceberg, render_profiles  # noqa: E402


def _plugin(tmp_path: Path, **config: object) -> duckdb_iceberg.Plugin:
    plugin = duckdb_iceberg.Plugin.__new__(duckdb_iceberg.Plugin)
    plugin.initialize(
        {"type": "sql", "uri": f"sqlite:///{tmp_path}/catalog.db", "warehouse": f"file://{tmp_path}", **config}
    )
    plugin._conn = duckdb.connect()
    return plugin


def _store(plugin: duckdb_iceberg.Plugin, sql: str, **config: object) -> None:
    relation = SimpleNamespace(schema="sales_gold", identifier="orders")
    plugin.store(SimpleNamespace(relation=relation, config={"sql": sql, **config}))


def _table(plugin: duckdb_iceberg.Plugin):
    return plugin._catalog().load_table(("sales_gold", "orders"))


def test_a_build_creates_the_table_with_its_docs(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)

    docs = {"ORDER_ID": "The order.", "status": ""}
    _store(plugin, "select 1 as order_id, 'open' as status", description="One row per order.", column_docs=docs)

    table = _table(plugin)
    assert table.scan().to_arrow().to_pylist() == [{"order_id": 1, "status": "open"}]
    assert table.properties["comment"] == "One row per order."
    assert table.schema().find_field("order_id").doc == "The order."
    assert table.schema().find_field("status").doc is None


def test_a_rebuild_without_a_description_clears_the_comment(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    _store(plugin, "select 1 as order_id", description="One row per order.")

    _store(plugin, "select 1 as order_id", description="")
    assert "comment" not in _table(plugin).properties

    _store(plugin, "select 1 as order_id", description="Back again.")
    _store(plugin, "select 1 as order_id")  # relation docs not persisted: the comment stays
    assert _table(plugin).properties["comment"] == "Back again."


def test_a_rebuild_without_a_column_doc_clears_it(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    sql = "select 1 as order_id, 'open' as status"
    _store(plugin, sql, column_docs={"order_id": "The order.", "status": "Its state."})

    _store(plugin, sql, column_docs={"order_id": "The order.", "status": ""})
    schema = _table(plugin).schema()
    assert schema.find_field("order_id").doc == "The order."
    assert not schema.find_field("status").doc

    _store(plugin, sql)  # column docs not persisted: they stay
    assert _table(plugin).schema().find_field("order_id").doc == "The order."


def test_a_rebuild_replaces_rows_and_columns_in_one_snapshot(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path, chunk_bytes=1)  # one chunk per batch: the rebuild appends after its overwrite
    _store(plugin, "select 1 as order_id, 'open' as status")
    snapshots = len(_table(plugin).snapshots())

    _store(plugin, "select range::bigint as order_id, 9.5 as amount from range(300000)")

    table = _table(plugin)
    assert [field.name for field in table.schema().fields] == ["order_id", "amount"]
    assert table.scan().to_arrow().num_rows == 300_000
    assert len(table.snapshots()) > snapshots
    # The log lists the metadata files before the current one: the create's, so the rebuild was one commit.
    assert len(table.metadata.metadata_log) == 1


def test_a_failed_rebuild_keeps_the_previous_rows(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    _store(plugin, "select 1 as order_id")

    with pytest.raises(duckdb.Error):
        _store(plugin, "select error('model failed') as order_id")

    assert _table(plugin).scan().to_arrow().to_pylist() == [{"order_id": 1}]


def test_an_empty_result_empties_the_table(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    _store(plugin, "select 1 as order_id")

    _store(plugin, "select 1 as order_id where false")

    assert _table(plugin).scan().to_arrow().num_rows == 0


@pytest.mark.parametrize(
    ("content", "expected"),
    [("4294967296\n", 4294967296), ("max\n", None), (f"{2**63 - 4096}\n", None)],
)
def test_the_pod_limit_is_read_from_its_cgroup(tmp_path: Path, content: str, expected: int | None) -> None:
    limit = tmp_path / "memory.max"
    limit.write_text(content, encoding="utf-8")

    assert duckdb_iceberg.container_memory_limit((tmp_path / "absent", limit)) == expected


def test_duckdb_does_not_cache_the_remote_files_it_reads(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    conn = duckdb.connect()

    plugin.configure_connection(conn)

    # dbt opens a cursor for each model.
    assert conn.cursor().execute("select current_setting('enable_external_file_cache')").fetchone() == (False,)


def test_duckdb_leaves_headroom_for_the_rest_of_the_process() -> None:
    gib = 1024**3
    assert duckdb_iceberg.duckdb_memory_limit(4 * gib) == 3 * gib
    assert duckdb_iceberg.duckdb_memory_limit(gib) == gib // 2


@pytest.mark.parametrize("output_name", ["runtime", "runtime_keyed"])
def test_a_build_goes_on_after_a_model_spills_to_disk(tmp_path: Path, output_name: str) -> None:
    template = (render_profiles.PROFILE_TEMPLATE_DIR / "duckdb.yml").read_text(encoding="utf-8")
    spill = tmp_path / "spill"
    output = yaml.safe_load(template.replace("{{PROFILE_NAME}}", "gold").replace("/tmp/duckdb", str(spill)))["gold"][
        "outputs"
    ][output_name]
    # The profile's own connection options; its catalog and storage need a deployed stage.
    options = {key: output[key] for key in ("path", "config_options", "settings") if key in output}
    environment = environments.create(DuckDBCredentials.from_dict({**options, "database": "memory", "schema": "gold"}))

    model = environment.handle().cursor()
    model.execute("SET memory_limit = '64MB'")
    model.execute("create temp table big as select i, hash(i)::varchar as payload from range(5000000) t(i)")
    assert list(spill.iterdir())

    # dbt opens a cursor for each model.
    assert environment.handle().cursor().execute("select 1").fetchall() == [(1,)]
