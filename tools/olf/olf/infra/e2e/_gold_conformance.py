"""Gold engine conformance (#891): types, nested columns and schema evolution read the same everywhere.

The stage's compute engine builds a one-model dbt project from a source table PyIceberg wrote, in a pod shaped like
the dbt step, and PyIceberg, Trino and the DuckDB query engine each read the result back.
"""

from __future__ import annotations

import contextlib
import copy
import json
import secrets
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openlakeforge_core.job_profiles import JOB_SIZES_ENV, SizeCatalog

from olf.common import log
from olf.infra.e2e import _gold_conformance_pod as pod_script
from olf.infra.e2e._dagster import expected_repository_location_names
from olf.infra.e2e._duckdb import ENGINEER, _people, duckdb_selected
from olf.infra.e2e._identity_github import dex_points_at_stub
from olf.infra.e2e._shell import E2EConfig, E2EError, kubectl
from olf.infra.e2e._trino import _in_user_code_pod, has_trino

# name -> (Iceberg type, Trino's name for it, DuckDB's)
COLUMNS: dict[str, tuple[str, str, str]] = {
    "id": ("int", "integer", "INTEGER"),
    "c_int": ("int", "integer", "INTEGER"),
    "c_bigint": ("long", "bigint", "BIGINT"),
    "c_decimal": ("decimal(18,4)", "decimal(18,4)", "DECIMAL(18,4)"),
    "c_double": ("double", "double", "DOUBLE"),
    "c_boolean": ("boolean", "boolean", "BOOLEAN"),
    "c_date": ("date", "date", "DATE"),
    "c_timestamp": ("timestamp", "timestamp(6)", "TIMESTAMP"),
    "c_timestamptz": ("timestamptz", "timestamp(6) with time zone", "TIMESTAMP WITH TIME ZONE"),
    "c_string": ("string", "varchar", "VARCHAR"),
    "c_list": ("list<int>", "array(integer)", "INTEGER[]"),
    "c_struct": ("struct<a:int,b:string>", "row(a integer, b varchar)", "STRUCT(a INTEGER, b VARCHAR)"),
    "c_map": ("map<string,int>", "map(varchar, integer)", "MAP(VARCHAR, INTEGER)"),
    # Source only until the model changes: `c_int_wide` then replaces `c_int`, widening it, and `c_added` is new.
    "c_int_wide": ("long", "bigint", "BIGINT"),
    "c_added": ("string", "varchar", "VARCHAR"),
}
_VALUES: tuple[tuple[Any, ...], ...] = (
    (
        1,
        42,
        9_000_000_000,
        "12345678901234.5678",
        3.5,
        True,
        "2026-02-28",
        "2026-03-29T02:30:00.123456",
        "2026-03-29T00:30:00.123456+00:00",
        "héllo wörld, 数据",
        [1, 2, 3],
        {"a": 1, "b": "é"},
        {"k1": 1, "k2": 2},
        5_000_000_000,
        "added",
    ),
    (
        2,
        -42,
        -9_000_000_000,
        "-12345678901234.5678",
        -0.25,
        False,
        "1969-07-20",
        "1969-07-20T20:17:40.000001",
        "1969-12-31T23:59:59.999999+00:00",
        'Ünïcode "quoted" O\'Brien',
        [],
        {"a": -1, "b": None},
        {"ключ": -1, "none": None},
        -5_000_000_000,
        "ü",
    ),
    (3, *([None] * 14)),
)
SOURCE_ROWS = [dict(zip(COLUMNS, row, strict=True)) for row in _VALUES]

_FIRST = [name for name in COLUMNS if name not in ("c_int_wide", "c_added")]
# (output column, the source column it selects), before and after the model changes.
SHAPES: dict[bool, list[tuple[str, str]]] = {
    False: [(name, name) for name in _FIRST],
    True: [(name, "c_int_wide" if name == "c_int" else name) for name in _FIRST if name != "c_boolean"]
    + [("c_added", "c_added")],
}


def model_sql() -> str:
    select = {
        evolved: ", ".join(source if source == name else f"{source} as {name}" for name, source in shape)
        for evolved, shape in SHAPES.items()
    }
    return (
        f"select {{% if var('evolved') %}}{select[True]}{{% else %}}{select[False]}{{% endif %}}\n"
        f"from {{{{ source('conformance', '{pod_script.SOURCE}') }}}}\n"
    )


def _canonical(kind: str, value: Any) -> Any:
    """A value as the source declares it, from whichever way a reader's client renders that Iceberg type."""
    if value is None:
        return None
    if kind.startswith("struct<"):
        return value if isinstance(value, dict) else dict(zip(("a", "b"), value, strict=True))
    if kind.startswith("map<"):
        return dict(value)
    if kind == "timestamp":
        return datetime.fromisoformat(value).isoformat()
    if kind == "timestamptz":
        return datetime.fromisoformat(value).astimezone(UTC).isoformat()
    return value


def _type(name: str) -> str:
    return name.replace(" ", "").replace('"', "").lower()


def differences(
    reader: str, evolved: bool, columns: Sequence[Sequence[str]], rows: Sequence[Mapping[str, Any]]
) -> list[str]:
    """How what `reader` (iceberg, trino or duckdb) read differs from the model's expected schema and values."""
    dialect = ("iceberg", "trino", "duckdb").index(reader)
    shape = SHAPES[evolved]
    # A column takes its source's type and value: `c_int` widens by selecting the long one.
    wanted = [(name, _type(COLUMNS[source][dialect])) for name, source in shape]
    got = [(name, _type(kind)) for name, kind in columns]
    if got != wanted:
        return [f"schema: missing {sorted(set(wanted) - set(got))}, unexpected {sorted(set(got) - set(wanted))}"]
    found = []
    by_id = {row["id"]: row for row in rows}
    if sorted(by_id) != [row["id"] for row in SOURCE_ROWS] or len(rows) != len(SOURCE_ROWS):
        return [f"rows: ids {[row['id'] for row in rows]}"]
    for source_row in SOURCE_ROWS:
        for name, source in shape:
            kind = COLUMNS[source][0]
            want = _canonical(kind, source_row[source])
            value = _canonical(kind, by_id[source_row["id"]][name])
            if value != want:
                found.append(f"id {source_row['id']} {name}: {value!r}, expected {want!r}")
    return found


def pod_manifest(deployment: Mapping[str, Any], *, name: str) -> dict[str, Any]:
    """A pod shaped like a dbt step, from the code server's Deployment: its image, identity, environment and Secret
    references, the label the NetworkPolicies select run and step pods by, and a dbt step's memory."""
    template = copy.deepcopy(dict(deployment["spec"]["template"]["spec"]))
    server = template["containers"][0]
    container = {
        key: server[key]
        for key in ("image", "imagePullPolicy", "env", "envFrom", "volumeMounts", "securityContext", "resources")
        if key in server
    }
    container["name"] = "dbt"
    container["command"] = ["python", "-c", "import time; time.sleep(3600)"]
    env = {entry["name"]: entry.get("value") for entry in container.get("env", [])}
    if catalog := env.get(JOB_SIZES_ENV):
        sizes = SizeCatalog.from_json(catalog)
        container["resources"] = sizes.sizes[sizes.default].dbt.kubernetes()
    # The run launcher sets this on run and step pods, not on the code server (modules/orchestration/dagster).
    if "OPENLAKEFORGE_DBT_EXECUTABLE" not in env:
        executable = "dbt-ol" if env.get("OPENLINEAGE_URL") else "dbt"
        container.setdefault("env", []).append({"name": "OPENLAKEFORGE_DBT_EXECUTABLE", "value": executable})
    spec = {
        key: template[key]
        for key in ("serviceAccountName", "securityContext", "volumes", "imagePullSecrets", "nodeSelector")
        if key in template
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "labels": {"app.kubernetes.io/component": "run_worker"}},
        "spec": {**spec, "containers": [container], "restartPolicy": "Never", "activeDeadlineSeconds": 3600},
    }


def _code_deployment(cfg: E2EConfig) -> dict[str, Any]:
    selector = "app.kubernetes.io/name=dagster-user-deployments"
    out = kubectl(cfg, ["get", "deployments", "-n", cfg.namespace, "-l", selector, "-o", "json"], capture=True)
    names = expected_repository_location_names(cfg)
    for item in json.loads(out)["items"]:
        if item["metadata"].get("labels", {}).get("deployment") in names:
            return item
    raise E2EError(f"no code server Deployment for {names} in {cfg.namespace}")


@contextlib.contextmanager
def dbt_step_pod(cfg: E2EConfig, deployment: Mapping[str, Any]) -> Iterator[Callable[[str, str], None]]:
    """A short-lived pod shaped like a dbt step; yields `run(action, argument)` of `_gold_conformance_pod` in it."""
    name = f"olf-e2e-conformance-{secrets.token_hex(3)}"
    script = Path(pod_script.__file__).read_text(encoding="utf-8")
    manifest = json.dumps(pod_manifest(deployment, name=name))
    try:
        kubectl(cfg, ["create", "-n", cfg.namespace, "-f", "-"], input_text=manifest)
        kubectl(cfg, ["wait", "-n", cfg.namespace, "--for=condition=Ready", f"pod/{name}", "--timeout=300s"])

        def run(action: str, argument: str) -> None:
            command = ["exec", "-i", "-n", cfg.namespace, name, "--", "python", "-", action, argument]
            kubectl(cfg, command, capture=True, input_text=script)

        yield run
    finally:
        kubectl(cfg, ["delete", "pod", name, "-n", cfg.namespace, "--ignore-not-found", "--wait=false"])


def _in_stage(cfg: E2EConfig, action: str, argument: str = "") -> dict[str, Any]:
    """`_gold_conformance_pod` in the code server pod, which is enough for everything but the build."""
    script = Path(pod_script.__file__).read_text(encoding="utf-8")
    _, output = _in_user_code_pod(cfg, script, action, argument)
    return json.loads(output.strip().splitlines()[-1])


def _read_duckdb(cfg: E2EConfig, namespace: str) -> tuple[list[list[str]], list[dict[str, Any]]]:
    """As the data engineer, whose row writes every layer: a person reading Gold alone has no grant on a scratch
    namespace."""
    with _people(cfg) as client:
        page = client.submit(ENGINEER, f'SELECT * FROM lake."{namespace}"."{pod_script.BUILT}"')
        # The portal takes SELECT only, not DESCRIBE, so the types come from the first response that has them.
        deadline = time.monotonic() + 180
        while not page["columns"] and page["next_cursor"] and time.monotonic() < deadline:
            time.sleep(0.5)
            params = {"cursor": page["next_cursor"]}
            page = client.expect(ENGINEER, "GET", client.queries(f"/{page['id']}"), params=params)
        rows, _ = client.read_all(ENGINEER, page)
    columns = [[column["name"], column["type"]] for column in page["columns"]]
    return columns, [dict(zip([name for name, _ in columns], row, strict=True)) for row in rows]


def check_gold_conformance(cfg: E2EConfig) -> None:
    deployment = _code_deployment(cfg)
    env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    if env.get("OPENLAKEFORGE_CATALOG_IMPLEMENTATION") != "catalog.iceberg_rest.polaris":
        log.info("Skipping Gold engine conformance: it writes and reads through a Polaris catalog only.")
        return
    engine = env.get("OPENLAKEFORGE_COMPUTE_ENGINE") or "trino"
    readers = ["iceberg"]
    if has_trino(cfg):
        readers.append("trino")
    if duckdb_selected(cfg):
        if dex_points_at_stub(cfg):
            readers.append("duckdb")
        else:
            log.info("Gold conformance skips the DuckDB query engine: Dex signs people in through GitHub itself.")
    log.step(f"Checking the Gold tables {engine} writes, read by {', '.join(readers)}...")
    failures: list[str] = []

    def judge(stage: str, reader: str, evolved: bool, read: Callable[[], tuple[Any, Any]]) -> None:
        try:
            found = differences(reader, evolved, *read())
        except (E2EError, KeyError, ValueError, TypeError) as error:
            found = [f"could not be read: {error}"]
        log.info(f"CONFORMANCE engine={engine} reader={reader} stage={stage}: {'FAIL' if found else 'ok'}")
        failures.extend(f"{stage}, {reader}: {line}" for line in found)

    def reading(reader: str, snapshot: str = "") -> Callable[[], tuple[Any, Any]]:
        def read() -> tuple[Any, Any]:
            if reader == "duckdb":
                return _read_duckdb(cfg, namespace)
            result = _in_stage(cfg, reader, snapshot)
            return result["columns"], result["rows"]

        return read

    source = {"columns": [[name, kinds[0]] for name, kinds in COLUMNS.items()], "rows": SOURCE_ROWS}
    namespace = _in_stage(cfg, "cleanup")["namespace"]  # a run that was killed may have left it
    try:
        _in_stage(cfg, "setup", json.dumps(source))
        with dbt_step_pod(cfg, deployment) as run:
            run("build", json.dumps({"model": model_sql(), "evolved": False}))
            for reader in readers:
                judge("first build", reader, False, reading(reader))
            first = _in_stage(cfg, "iceberg")["snapshot_id"]
            run("build", json.dumps({"model": model_sql(), "evolved": True}))
            for reader in readers:
                judge("rebuild", reader, True, reading(reader))
            judge("earlier snapshot", "iceberg", False, reading("iceberg", first))
    finally:
        _in_stage(cfg, "cleanup")
    if failures:
        raise E2EError(f"{engine} Gold tables differ from what was written:\n" + "\n".join(failures))
    log.info(f"{engine}: types, nested columns and schema evolution read the same through {', '.join(readers)}.")
