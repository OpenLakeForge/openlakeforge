"""Run inside the stage's pods by `_gold_conformance`: `python - <action> <argument>`, its result as the last line.

The e2e sends this file's text to the pod, so no customer image carries it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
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
    "packages.yml": 'packages:\n  - local: "{{ env_var(\'OPENLAKEFORGE_DBT_PACKAGES_DIR\') }}/openlakeforge_dbt"\n',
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


def cleanup() -> None:
    from pyiceberg.exceptions import ForbiddenError, NoSuchNamespaceError

    catalog = _catalog()
    try:
        tables = catalog.list_tables(namespace())
    except NoSuchNamespaceError:
        return
    for view in catalog.list_views(namespace()):
        catalog.drop_view(view)
    for table in tables:
        try:
            catalog.purge_table(table)
        except ForbiddenError:  # a catalog that does not allow purging keeps the files
            catalog.drop_table(table)
    catalog.drop_namespace(namespace())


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
    """`dbt build` of the one-model project `{"model": <sql>, "evolved": <bool>}`, as a Gold step runs it."""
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
                    json.dumps({"evolved": spec["evolved"]}),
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


def _json(value: Any) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


if __name__ == "__main__":
    action, argument = sys.argv[1], sys.argv[2]
    actions = {
        "cleanup": lambda _: cleanup(),
        "setup": setup,
        "build": build,
        "iceberg": read_iceberg,
        "trino": read_trino,
    }
    result = actions[action](argument)
    print(json.dumps({"namespace": namespace(), **(result or {})}, default=_json))
