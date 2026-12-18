"""The dbt-duckdb plugin that commits each Gold table to Polaris with PyIceberg (`spec.compute.engine: duckdb`).

DuckDB runs the model, reading Silver through its attached Iceberg catalog, but does not write the
table: its Iceberg writer has no `CREATE OR REPLACE` and cannot rename or drop inside a transaction,
so a rebuild could not be one atomic commit. openlakeforge_dbt's `table` materialization hands the
model's SQL to `store` instead, which streams the result as Arrow batches and writes it in chunks
of about `chunk_bytes`. The schema change, the column docs, the table comment and every chunk go
into one Iceberg transaction, so a failed build leaves the previous snapshot in place.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pyarrow as pa
from dbt.adapters.duckdb.plugins import BasePlugin
from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import NoSuchTableError

DEFAULT_CHUNK_BYTES = 128 * 1024 * 1024
# DuckDB's row-group size: smaller batches only add Python overhead.
READ_BATCH_ROWS = 122_880
# What the process needs beside DuckDB's own memory: the chunk being written, PyIceberg and dbt.
# Measured at under 1 GiB with 128 MiB chunks on a 20-million-row model.
HEADROOM_BYTES = 1024**3
_CGROUP_LIMITS = (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"))


def container_memory_limit(paths: tuple[Path, ...] = _CGROUP_LIMITS) -> int | None:
    """The pod's memory limit in bytes, or None where none is set."""
    for path in paths:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        # cgroup v1 reports "no limit" as a number near 2**63.
        if value.isdigit() and int(value) < 2**60:
            return int(value)
        return None
    return None


def duckdb_memory_limit(container_limit: int) -> int:
    """DuckDB's share of the pod: the limit less the headroom, and never under half of it."""
    return max(container_limit - HEADROOM_BYTES, container_limit // 2)


class Plugin(BasePlugin):
    def initialize(self, plugin_config: dict[str, Any]) -> None:
        config = dict(plugin_config)
        self._chunk_bytes = int(config.pop("chunk_bytes", DEFAULT_CHUNK_BYTES))
        self._catalog_config = config
        self._conn: Any = None

    def configure_connection(self, conn: Any) -> None:
        self._conn = conn
        # DuckDB's default, 80% of the pod's limit, leaves too little for the rest of the process on a small pod.
        limit = container_memory_limit()
        if limit is not None:
            conn.execute(f"SET memory_limit = '{duckdb_memory_limit(limit) // 2**20}MiB'")

    def _catalog(self) -> Any:
        # Loaded per model, so each one gets storage credentials Polaris has just vended.
        return load_catalog("openlakeforge", **self._catalog_config)

    def _chunks(self, reader: pa.RecordBatchReader) -> Iterator[pa.Table]:
        pending: list[pa.RecordBatch] = []
        size = 0
        for batch in reader:
            pending.append(batch)
            size += batch.nbytes
            if size >= self._chunk_bytes:
                yield pa.Table.from_batches(pending, schema=reader.schema)
                pending, size = [], 0
        if pending:
            yield pa.Table.from_batches(pending, schema=reader.schema)

    def store(self, target_config: Any) -> None:
        config = target_config.config
        relation = target_config.relation
        identifier = (relation.schema, relation.identifier)
        # None when the model does not persist column docs: then the columns' docs are left alone.
        column_docs = config.get("column_docs")
        docs = None if column_docs is None else {name.lower(): doc for name, doc in column_docs.items() if doc}
        # None when the model does not persist relation docs: then the table's comment is left alone.
        comment = config.get("description")

        # A relation streams its result; cursor.execute() would build all of it first, past memory_limit.
        reader = self._conn.cursor().sql(config["sql"]).to_arrow_reader(READ_BATCH_ROWS)
        schema = reader.schema

        catalog = self._catalog()
        catalog.create_namespace_if_not_exists(relation.schema)
        try:
            table = catalog.load_table(identifier)
        except NoSuchTableError:
            table = None

        if table is None:
            # Staged: a first build that fails leaves no empty table behind.
            transaction = catalog.create_table_transaction(identifier, schema=schema)
        else:
            transaction = table.transaction()
            # The table takes the model's columns: those it no longer returns go, new and widened ones come in.
            names = {field.name.lower() for field in schema}
            with transaction.update_schema() as update:
                for field in table.schema().fields:
                    if field.name.lower() not in names:
                        update.delete_column(field.name)
                update.union_by_name(schema)

        if docs is not None:
            # A column the model no longer describes loses its doc, as a Trino rebuild would drop it.
            with transaction.update_schema() as update:
                for field in transaction.table_metadata.schema().fields:
                    doc = docs.get(field.name.lower(), "")
                    if doc != (field.doc or ""):
                        update.update_column(field.name, doc=doc)
        if comment:
            transaction.set_properties(comment=comment)
        elif comment is not None and table is not None and "comment" in table.properties:
            # The model lost its description, so the table loses the comment it had.
            transaction.remove_properties("comment")

        first = True
        for chunk in self._chunks(reader):
            if first and table is not None:
                transaction.overwrite(chunk)
            else:
                transaction.append(chunk)
            first = False
        if first and table is not None:
            # The model returned no rows: the rebuild still empties the table.
            transaction.overwrite(pa.Table.from_batches([], schema=schema))
        transaction.commit_transaction()
