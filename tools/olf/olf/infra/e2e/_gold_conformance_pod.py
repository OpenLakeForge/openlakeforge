"""Run inside the stage's pods by `_gold_conformance`: `python - <action> <argument>`, its result as the last line.

The e2e sends this file's text to the pod, so no customer image carries it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

FOLDER = "zz_olf_e2e_conformance"
SOURCE, BUILT = "source_rows", "built"

# The rules of lakehouse_code/gold: its dbt_project.yml (a test compares them), sources and root macros.
_DATABASE = "{{ env_var('OPENLAKEFORGE_CATALOG_NAME') if target.type != 'spark' else '' }}"
DBT_PROJECT = f"""
name: gold
version: "1.0.0"
config-version: 2
profile: gold
models:
  gold:
    +database: "{_DATABASE}"
    +file_format: "{{{{ none if target.type == 'polars' else 'iceberg' if target.type == 'spark' else 'parquet' }}}}"
    +materialized: table
    +on_table_exists: replace
"""
PROJECT_FILES = {
    "dbt_project.yml": DBT_PROJECT,
    "packages.yml": "packages:\n  - local: \"{{ env_var('OPENLAKEFORGE_DBT_PACKAGES_DIR') }}/openlakeforge_dbt\"\n",
    "macros/generate_schema_name.sql": """
{% macro generate_schema_name(custom_schema_name, node) -%}
  {{ openlakeforge_dbt.generate_schema_name(custom_schema_name, node) }}
{%- endmacro %}
""",
    "macros/materialization_table_duckdb.sql": """
{% materialization table, adapter='duckdb' %}
  {{ return(openlakeforge_dbt.materialization_table_duckdb()) }}
{% endmaterialization %}
""",
    "models/sources.yml": f"""
version: 2
sources:
  - name: conformance
    database: "{_DATABASE}"
    schema: "{{{{ env_var('OPENLAKEFORGE_CATALOG_SCHEMA_PREFIX', '') }}}}{FOLDER}_gold"
    tables:
      - name: {SOURCE}
""",
}


def namespace() -> str:
    """The scratch namespace: the one openlakeforge_dbt gives the model's product folder."""
    return f"{os.environ.get('OPENLAKEFORGE_CATALOG_SCHEMA_PREFIX', '')}{FOLDER}_gold"


def _catalog() -> Any:
    from openlakeforge_runtime import gold_maintenance

    return gold_maintenance.open_catalog()


def _folder(catalog: Any) -> tuple[str, str]:
    """(bucket, key prefix) of the namespace, which every one of its tables' files is under."""
    from openlakeforge_runtime.s3_artifacts import split_s3_uri

    bucket, key = split_s3_uri(catalog.load_table(catalog.list_tables(namespace())[0]).location())
    prefix = key.rsplit("/", 1)[0] + "/"
    if not prefix.endswith(f"{namespace()}/"):  # `cleanup` deletes what is under it
        raise ValueError(f"{prefix} in {bucket} is not the folder of {namespace()}")
    return bucket, prefix


def _data_files(bucket: str, prefix: str) -> dict[str, str | None]:
    """Data files in storage, and uploads still unfinished with their upload id."""
    from openlakeforge_runtime.s3_artifacts import s3_client

    client = s3_client()
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
    files: dict[str, str | None] = {item["Key"]: None for page in pages for item in page.get("Contents", [])}
    for upload in client.list_multipart_uploads(Bucket=bucket).get("Uploads", []):
        if upload["Key"].lstrip("/").startswith(prefix):
            files[upload["Key"]] = upload["UploadId"]
    return {key: upload for key, upload in files.items() if "/data/" in key}


def cleanup(files: str) -> dict[str, int]:
    """Drop the namespace and its tables. With `files`, also report what the purge left in storage and remove it."""
    from pyiceberg.exceptions import ForbiddenError, NoSuchNamespaceError

    catalog = _catalog()
    try:
        tables = catalog.list_tables(namespace())
    except NoSuchNamespaceError:
        return {}
    folder = None
    referenced: set[str] = set()
    if files and tables:
        try:
            folder = _folder(catalog)
            for name in tables:
                table = catalog.load_table(name)
                for snapshot in table.metadata.snapshots:
                    for task in table.scan(snapshot_id=snapshot.snapshot_id).plan_files():
                        referenced.add(task.file.file_path.split("/", 3)[3])
        except Exception as error:  # a table left unreadable must still be dropped, or it blocks every later run
            print(f"could not list the files of {namespace()}: {error}", file=sys.stderr)
    for view in catalog.list_views(namespace()):
        catalog.drop_view(view)
    for table in tables:
        try:
            catalog.purge_table(table)
        except ForbiddenError:  # a catalog that does not allow purging keeps the files
            catalog.drop_table(table)
    catalog.drop_namespace(namespace())
    if folder is None:
        return {}
    from openlakeforge_runtime.s3_artifacts import s3_client

    deadline = time.monotonic() + 60  # the catalog purges in the background
    while referenced & _data_files(*folder).keys() and time.monotonic() < deadline:
        time.sleep(2)
    left = _data_files(*folder)
    client, bucket = s3_client(), folder[0]
    for key, upload in left.items():
        if upload:
            client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload)
        else:
            client.delete_object(Bucket=bucket, Key=key)
    unpurged = len(referenced & left.keys())
    return {"referenced": len(referenced), "unpurged": unpurged, "unreferenced": len(left) - unpurged}


def setup(document: str) -> None:
    """Create the source table from `{"columns": [[name, type], ...], "rows": [{...}, ...]}`."""
    import pyarrow as pa
    from pyiceberg import types as t
    from pyiceberg.schema import Schema

    kinds: dict[str, Any] = {
        "int": t.IntegerType(),
        "long": t.LongType(),
        "decimal(18,4)": t.DecimalType(18, 4),
        "double": t.DoubleType(),
        "boolean": t.BooleanType(),
        "date": t.DateType(),
        "timestamp": t.TimestampType(),
        "timestamptz": t.TimestamptzType(),
        "string": t.StringType(),
        "list<int>": t.ListType(101, t.IntegerType(), element_required=False),
        "struct<a:int,b:string>": t.StructType(
            t.NestedField(102, "a", t.IntegerType()), t.NestedField(103, "b", t.StringType())
        ),
        "map<string,int>": t.MapType(104, t.StringType(), 105, t.IntegerType(), value_required=False),
    }
    parse: dict[str, Callable[[Any], Any]] = {
        "decimal(18,4)": Decimal,
        "date": date.fromisoformat,
        "timestamp": datetime.fromisoformat,
        "timestamptz": datetime.fromisoformat,
        "map<string,int>": lambda value: list(value.items()),
    }
    spec = json.loads(document)
    schema = Schema(*[t.NestedField(i, name, kinds[kind]) for i, (name, kind) in enumerate(spec["columns"], 1)])
    catalog = _catalog()
    catalog.create_namespace_if_not_exists(namespace())
    table = catalog.create_table(f"{namespace()}.{SOURCE}", schema=schema)
    rows = [
        {
            name: None if row[name] is None else parse.get(kind, lambda value: value)(row[name])
            for name, kind in spec["columns"]
        }
        for row in spec["rows"]
    ]
    table.append(pa.Table.from_pylist(rows, schema=table.schema().as_arrow()))


def build(document: str) -> None:
    """`dbt build` of the one-model project `{"model": <sql>, "vars": {...}}`, as a Gold step runs it."""
    from openlakeforge_runtime.dbt.render_profiles import dbt_environment, dbt_executable, resolve_profiles_dir
    from openlakeforge_runtime.polaris_token import polaris_token_env

    spec = json.loads(document)
    with tempfile.TemporaryDirectory() as project:
        for name, text in {**PROJECT_FILES, f"models/{FOLDER}/{BUILT}.sql": spec["model"]}.items():
            path = Path(project, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        with polaris_token_env() as token:
            env = {**os.environ, **dbt_environment()}
            for command in (
                ["dbt", "deps"],
                [
                    dbt_executable(),
                    "build",
                    "--profiles-dir",
                    str(resolve_profiles_dir()),
                    "--vars",
                    json.dumps(spec["vars"]),
                ],
            ):
                done = subprocess.run(command, cwd=project, env=env, capture_output=True, text=True)
                output = done.stdout + done.stderr
                if token:
                    output = output.replace(token, "***")
                if done.returncode:
                    raise SystemExit(f"{' '.join(command[:2])} exited {done.returncode}:\n{output[-6000:]}")


def _kind(kind: Any) -> str:
    from pyiceberg.types import ListType, MapType, StructType

    if isinstance(kind, ListType):
        return f"list<{_kind(kind.element_type)}>"
    if isinstance(kind, MapType):
        return f"map<{_kind(kind.key_type)},{_kind(kind.value_type)}>"
    if isinstance(kind, StructType):
        return "struct<" + ",".join(f"{field.name}:{_kind(field.field_type)}" for field in kind.fields) + ">"
    return str(kind).replace(" ", "")


def read_iceberg(snapshot: str) -> dict[str, Any]:
    """The built table's schema and rows, now or at `snapshot`, as PyIceberg reads them."""
    table = _catalog().load_table(f"{namespace()}.{BUILT}")
    snapshot_id = int(snapshot) if snapshot else table.metadata.current_snapshot_id
    if table.metadata.snapshot_by_id(snapshot_id) is None:
        raise SystemExit(f"snapshot {snapshot_id} of {namespace()}.{BUILT} is gone")
    scan = table.scan(snapshot_id=snapshot_id)
    return {
        "columns": [[field.name, _kind(field.field_type)] for field in scan.projection().fields],
        "rows": scan.to_arrow().to_pylist(),
        "snapshot_id": str(snapshot_id),
    }


def read_trino(_: str) -> dict[str, Any]:
    from openlakeforge_runtime import gold_maintenance

    cursor = gold_maintenance.connect().cursor()
    cursor.execute(f'SELECT * FROM "{namespace()}"."{BUILT}"')
    rows = cursor.fetchall()
    columns = [[column[0], column[1]] for column in cursor.description]
    return {"columns": columns, "rows": [dict(zip([name for name, _ in columns], row, strict=True)) for row in rows]}


ROWS_PER_CHUNK = 500_000


def fill(argument: str) -> None:
    """Append `{"start": n, "rows": n}` rows of incompressible text to the source table, in chunks."""
    import pyarrow as pa

    spec = json.loads(argument)
    schema = pa.schema([("id", pa.int64()), ("payload", pa.string())])
    catalog = _catalog()
    catalog.create_namespace_if_not_exists(namespace())
    table = catalog.create_table_if_not_exists(f"{namespace()}.{SOURCE}", schema=schema)
    end = spec["start"] + spec["rows"]
    for start in range(spec["start"], end, ROWS_PER_CHUNK):
        ids = range(start, min(start + ROWS_PER_CHUNK, end))
        payload = [os.urandom(48).hex() for _ in ids]
        table.append(pa.table({"id": ids, "payload": payload}, schema=schema))


def _built_snapshot(catalog: Any) -> int | None:
    from pyiceberg.exceptions import NoSuchTableError

    try:
        return catalog.load_table(f"{namespace()}.{BUILT}").metadata.current_snapshot_id
    except NoSuchTableError:
        return None


def _iceberg_state(catalog: Any, seen: dict[int, list[Any]], snapshot: int | None = None) -> dict[str, Any]:
    """`state` is None without a table, else [rows, lowest version, highest version] of its snapshot."""
    import pyarrow.compute as pc
    from pyiceberg.exceptions import NoSuchTableError

    try:
        table = catalog.load_table(f"{namespace()}.{BUILT}")
    except NoSuchTableError:
        return {"state": None, "snapshot": None}
    snapshot = snapshot or table.metadata.current_snapshot_id
    if snapshot is None:
        return {"state": [0, None, None], "snapshot": None}
    if snapshot not in seen:  # a snapshot never changes, so it is read once
        versions = table.scan(snapshot_id=snapshot, selected_fields=("version",)).to_arrow()["version"]
        seen[snapshot] = [len(versions), pc.min(versions).as_py(), pc.max(versions).as_py()]
    return {"state": seen[snapshot], "snapshot": snapshot}


def _trino_state(cursor: Any) -> dict[str, Any]:
    from trino.exceptions import TrinoUserError

    try:
        cursor.execute(f'SELECT count(*), min(version), max(version) FROM "{namespace()}"."{BUILT}"')
        return {"state": list(cursor.fetchall()[0])}
    except TrinoUserError as error:
        if error.error_name != "TABLE_NOT_FOUND":
            raise
        return {"state": None}


def watch(argument: str) -> dict[str, Any]:
    """Read the built table over and over until the file `{"stop": <path>}` exists; `trino` reads through it too."""
    spec = json.loads(argument)
    catalog = _catalog()
    seen: dict[int, list[Any]] = {}
    readers = {"iceberg": lambda: _iceberg_state(catalog, seen)}
    if spec["trino"]:
        from openlakeforge_runtime import gold_maintenance

        cursor = gold_maintenance.connect().cursor()
        readers["trino"] = lambda: _trino_state(cursor)
    observations = []
    deadline = time.monotonic() + 900
    while not Path(spec["stop"]).exists() and time.monotonic() < deadline:
        for reader, read in readers.items():
            try:
                found = read()
            except Exception as error:  # a read that fails shows nothing, so it is only counted
                found = {"error": f"{type(error).__name__}: {error}"[:300]}
            observations.append({"reader": reader, "at": time.time(), **found})
        time.sleep(0.3)
    return {"observations": observations}


def state(argument: str) -> dict[str, Any]:
    """The built table now, or at the snapshot named, and the data files in storage."""
    catalog = _catalog()
    found = _iceberg_state(catalog, {}, int(argument) if argument else None)
    return {**found, "files": sorted(_data_files(*_folder(catalog)))}


def await_write(argument: str) -> dict[str, Any]:
    """Return once storage holds a data file, finished or being uploaded, that is not in `{"known": [...]}` while
    the table is still on `snapshot`: the running build is writing and has not committed."""
    spec = json.loads(argument)
    catalog = _catalog()
    folder = _folder(catalog)
    began = time.time()
    while not Path(spec["stop"]).exists() and time.time() - began < 600:
        new = _data_files(*folder).keys() - set(spec["known"])
        # Read after the listing: still the old snapshot means nothing listed was committed.
        if _built_snapshot(catalog) != spec["snapshot"]:
            break
        if new:
            return {"began": began, "seen": time.time()}
        time.sleep(0.1)
    return {"began": began, "seen": None}


def settle(_: str) -> dict[str, Any]:
    """`state` once the snapshot and the files have not changed for 10 s, and when the wait `began`."""
    began = time.time()
    found, since = state(""), time.monotonic()
    deadline = since + 120
    while time.monotonic() - since < 10:
        if time.monotonic() > deadline:
            raise SystemExit("something still writes to the table 120 s after the kill")
        time.sleep(1)
        if (now := state("")) != found:
            found, since = now, time.monotonic()
    return {**found, "began": began}


def drop_built(_: str) -> None:
    _catalog().purge_table(f"{namespace()}.{BUILT}")


def stop(path: str) -> None:
    Path(path).touch()


def _json(value: Any) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


if __name__ == "__main__":
    action, argument = sys.argv[1], sys.argv[2]
    actions = {
        "cleanup": cleanup,
        "setup": setup,
        "build": build,
        "iceberg": read_iceberg,
        "trino": read_trino,
        "fill": fill,
        "watch": watch,
        "state": state,
        "await_write": await_write,
        "settle": settle,
        "drop_built": drop_built,
        "stop": stop,
    }
    result = actions[action](argument)
    print(json.dumps({"namespace": namespace(), **(result or {})}, default=_json))
