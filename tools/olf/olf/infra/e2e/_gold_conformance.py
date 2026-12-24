"""Gold engine conformance (#891): what the stage's compute engine writes, and what a killed build leaves behind.

The engine builds a one-model dbt project from a source table PyIceberg wrote, in a pod shaped like the dbt step.
One check reads types, nested columns and schema evolution back through PyIceberg, Trino and the DuckDB query
engine; the other kills a first build and a rebuild while they write and reads what was left.
"""

from __future__ import annotations

import contextlib
import copy
import json
import secrets
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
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
from olf.infra.e2e._trino import _in_user_code_pod, _trino_service, has_trino, trino_query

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
# fmt: off
_VALUES: tuple[tuple[Any, ...], ...] = (
    (1, 42, 9_000_000_000, "12345678901234.5678", 3.5, True, "2026-02-28", "2026-03-29T02:30:00.123456",
     "2026-03-29T00:30:00.123456+00:00", "héllo wörld, 数据", [1, 2, 3], {"a": 1, "b": "é"}, {"k1": 1, "k2": 2},
     5_000_000_000, "added"),
    (2, -42, -9_000_000_000, "-12345678901234.5678", -0.25, False, "1969-07-20", "1969-07-20T20:17:40.000001",
     "1969-12-31T23:59:59.999999+00:00", "Ünïcode \"quoted\" O'Brien", [], {"a": -1, "b": None},
     {"ключ": -1, "none": None}, -5_000_000_000, "ü"),
    (3, *([None] * 14)),
)
# fmt: on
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
def dbt_step_pod(cfg: E2EConfig, deployment: Mapping[str, Any]) -> Iterator[tuple[str, Callable[[str, str], None]]]:
    """A short-lived pod shaped like a dbt step: its name, and `run(action, argument)` of `_gold_conformance_pod`."""
    name = f"olf-e2e-conformance-{secrets.token_hex(3)}"
    script = Path(pod_script.__file__).read_text(encoding="utf-8")
    manifest = json.dumps(pod_manifest(deployment, name=name))
    try:
        kubectl(cfg, ["create", "-n", cfg.namespace, "-f", "-"], input_text=manifest)
        kubectl(cfg, ["wait", "-n", cfg.namespace, "--for=condition=Ready", f"pod/{name}", "--timeout=300s"])

        def run(action: str, argument: str) -> None:
            command = ["exec", "-i", "-n", cfg.namespace, name, "--", "python", "-", action, argument]
            kubectl(cfg, command, capture=True, input_text=script)

        yield name, run
    finally:
        kubectl(cfg, ["delete", "pod", name, "-n", cfg.namespace, "--ignore-not-found", "--wait=false"])


def _in_stage(cfg: E2EConfig, action: str, argument: str = "") -> dict[str, Any]:
    """`_gold_conformance_pod` in the code server pod, which is enough for everything but the build."""
    script = Path(pod_script.__file__).read_text(encoding="utf-8")
    _, output = _in_user_code_pod(cfg, script, action, argument)
    return json.loads(output.strip().splitlines()[-1])


@contextlib.contextmanager
def _scratch(cfg: E2EConfig, files: str = "") -> Iterator[str]:
    """The scratch namespace, empty: a run that was killed may have left it. Dropped after, and a cleanup that fails
    never hides why the check did."""
    namespace = _in_stage(cfg, "cleanup", files)["namespace"]
    try:
        yield namespace
    except BaseException:
        try:
            _in_stage(cfg, "cleanup", files)
        except E2EError as error:
            log.info(f"Could not remove the scratch tables of {namespace}: {error}")
        raise
    log.info(f"Removed the scratch tables: {_in_stage(cfg, 'cleanup', files)}")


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


def _stage_engine(cfg: E2EConfig) -> tuple[dict[str, Any], str] | None:
    """The code server Deployment and the stage's compute engine, None where this module cannot judge it."""
    deployment = _code_deployment(cfg)
    env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    if env.get("OPENLAKEFORGE_CATALOG_IMPLEMENTATION") != "catalog.iceberg_rest.polaris":
        log.info("Skipping Gold engine conformance: it writes and reads through a Polaris catalog only.")
        return None
    return deployment, env.get("OPENLAKEFORGE_COMPUTE_ENGINE") or "trino"


def check_gold_conformance(cfg: E2EConfig) -> None:
    if (stage_engine := _stage_engine(cfg)) is None:
        return
    deployment, engine = stage_engine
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
    with _scratch(cfg) as namespace:
        _in_stage(cfg, "setup", json.dumps(source))
        with dbt_step_pod(cfg, deployment) as (_, run):
            run("build", json.dumps({"model": model_sql(), "vars": {"evolved": False}}))
            for reader in readers:
                judge("first build", reader, False, reading(reader))
            first = _in_stage(cfg, "iceberg")["snapshot_id"]
            run("build", json.dumps({"model": model_sql(), "vars": {"evolved": True}}))
            for reader in readers:
                judge("rebuild", reader, True, reading(reader))
            judge("earlier snapshot", "iceberg", False, reading("iceberg", first))
        if failures:
            raise E2EError(f"{engine} Gold tables differ from what was written:\n" + "\n".join(failures))
    log.info(f"{engine}: types, nested columns and schema evolution read the same through {', '.join(readers)}.")


# Enough incompressible text that each engine writes for several seconds, within a default dbt step's memory.
SOURCE_STEP_ROWS = 3_000_000
KILL_ATTEMPTS = 3
VERSIONED_MODEL = (
    "select id, payload, {{ var('version') }} as version\n"
    f"from {{{{ source('conformance', '{pod_script.SOURCE}') }}}}\n"
)


def _seen(observations: Sequence[Mapping[str, Any]], reader: str) -> list[Any]:
    """The states `reader` saw, in order, repeats folded."""
    states = [o["state"] for o in observations if o["reader"] == reader and "state" in o]
    return [state for i, state in enumerate(states) if i == 0 or state != states[i - 1]]


def _failed_reads(observations: Sequence[Mapping[str, Any]], reader: str) -> list[str]:
    return [o["error"] for o in observations if o["reader"] == reader and "error" in o]


def reader_problems(
    observations: Sequence[Mapping[str, Any]],
    readers: Sequence[str],
    allowed: Sequence[Any],
    began: float,
    seen: float | None,
    settled: float,
) -> list[str]:
    """A state other than `allowed`, or `allowed` out of order, or a reader that read nothing between `began` and the
    write `seen`, or nothing from `settled` on, once the build was over."""
    found = []
    for reader in readers:
        times = [o["at"] for o in observations if o["reader"] == reader and "state" in o]
        before = any(began <= at <= (seen or settled) for at in times)
        if not (before and any(at > settled for at in times)):
            errors = sorted(set(_failed_reads(observations, reader)))
            found.append(f"{reader} read nothing before the build wrote, or nothing after it was killed: {errors}")
        states = _seen(observations, reader)
        if any(state not in allowed for state in states) or sorted(states, key=allowed.index) != states:
            found.append(f"{reader} saw [rows, min version, max version] {states}, expected {allowed} in that order")
    return found


def _kill_coordinator(cfg: E2EConfig) -> None:
    service, namespace = _trino_service(cfg)
    get = ["get", "deployment", f"{service}-coordinator", "-n", namespace, "-o", "json"]
    labels = json.loads(kubectl(cfg, get, capture=True))["spec"]["selector"]["matchLabels"]
    selector = ",".join(f"{key}={value}" for key, value in labels.items())
    pods = ["get", "pods", "-n", namespace, "-l", selector, "-o", "json"]
    old = {pod["metadata"]["name"] for pod in json.loads(kubectl(cfg, pods, capture=True))["items"]}
    kubectl(cfg, ["delete", "pod", *old, "-n", namespace, "--grace-period=0", "--force"])
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        ready = [
            pod["metadata"]["name"]
            for pod in json.loads(kubectl(cfg, pods, capture=True, retry_transient=True))["items"]
            if any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", []))
        ]
        if set(ready) - old:
            # Ready comes before the coordinator answers, and before the CNI admits it everywhere.
            with contextlib.suppress(E2EError):
                trino_query(cfg, "SELECT 1")
                return
        time.sleep(3)
    raise E2EError(f"the Trino coordinator {service} did not come back after it was killed")


def _build_and_kill(
    cfg: E2EConfig, deployment: Mapping[str, Any], engine: str, build: str, before: Mapping[str, Any], trino: bool
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], bool]:
    """Build in a step pod and kill the engine once it writes: what `await_write` saw, the settled state after, every
    read made meanwhile, and whether dbt succeeded. `seen` is None where the build ended before it could be killed."""
    stop = f"/tmp/olf-e2e-conformance-stop-{secrets.token_hex(3)}"
    watched = json.dumps({"stop": stop, "trino": trino})
    awaited = json.dumps({"stop": stop, "known": before["files"], "snapshot": before["snapshot"]})
    with dbt_step_pod(cfg, deployment) as (pod, run), ThreadPoolExecutor(3) as pool:
        try:
            reader = pool.submit(_in_stage, cfg, "watch", watched)
            writer = pool.submit(_in_stage, cfg, "await_write", awaited)
            built = pool.submit(run, "build", build)
            running: list[Future[Any]] = [built, writer]
            wait(running, return_when=FIRST_COMPLETED)
            if built.done() and not writer.done():
                _in_stage(cfg, "stop", stop)
            write = writer.result()
            if write["seen"] is None or built.done():
                built.result()  # a build that failed by itself fails the check
            elif engine == "trino":
                _kill_coordinator(cfg)
            else:
                kubectl(cfg, ["delete", "pod", pod, "-n", cfg.namespace, "--grace-period=0", "--force"])
            log.info(f"  the killed build ended with: {str(built.exception() or 'success')[-200:]}")
            after = _in_stage(cfg, "settle")
        finally:
            _in_stage(cfg, "stop", stop)
        return write, after, reader.result()["observations"], built.exception() is None


def check_gold_killed_build(cfg: E2EConfig) -> None:
    """A first build and a rebuild killed while they write: readers see the old version or the new one, whole, the
    kill changes nothing, and a plain rerun succeeds."""
    if (stage_engine := _stage_engine(cfg)) is None:
        return
    deployment, engine = stage_engine
    trino = engine != "trino" and has_trino(cfg)  # the coordinator that is killed cannot also be the observer
    readers = ["iceberg", "trino"] if trino else ["iceberg"]
    log.step(f"Killing {engine} Gold builds while they write, read by {', '.join(readers)}...")
    rows, version, old = 0, 0, None

    def grow() -> None:
        nonlocal rows
        _in_stage(cfg, "fill", json.dumps({"start": rows, "rows": SOURCE_STEP_ROWS}))
        rows += SOURCE_STEP_ROWS

    with _scratch(cfg, "files"):
        grow()
        for phase in ("first build", "rebuild"):
            for attempt in range(1, KILL_ATTEMPTS + 1):
                version += 1
                new = [rows, version, version]
                build = json.dumps({"model": VERSIONED_MODEL, "vars": {"version": version}})
                before = _in_stage(cfg, "state")
                write, after, observations, succeeded = _build_and_kill(cfg, deployment, engine, build, before, trino)
                left = len(set(after["files"]) - set(before["files"]))
                log.info(f"KILLED BUILD engine={engine} phase={phase} attempt={attempt} rows={rows}:")
                for reader in readers:
                    failed = len(_failed_reads(observations, reader))
                    log.info(f"  {reader} saw {_seen(observations, reader)}; {failed} read(s) failed")
                unchanged = (after["state"], after["snapshot"]) == (old, before["snapshot"])
                allowed: list[list[int] | None] = [old] if unchanged else [old, new]
                problems = reader_problems(
                    observations, readers, allowed, write["began"], write["seen"], after["began"]
                )
                if unchanged and succeeded:
                    problems.append("dbt succeeded and the table did not change")
                if not unchanged and after["state"] != new:
                    problems.append(f"after the kill the table is {after['state']}, expected {old}")
                if problems:
                    raise E2EError(f"{engine} {phase} killed while writing: " + "; ".join(problems))
                if unchanged:
                    seconds = write["seen"] - write["began"]
                    log.info(f"  killed {seconds:.1f}s in; table still {old}; {left} file(s) left")
                    break
                log.info(f"  committed before it could be killed; retrying with more rows than {rows}")
                if phase == "first build":
                    _in_stage(cfg, "drop_built")
                else:
                    old = new
                grow()
            else:
                raise E2EError(f"could not interrupt the {engine} {phase}: it committed {KILL_ATTEMPTS} times first")
            version += 1  # its own version, so a late write of the killed build cannot pass for it
            new = [rows, version, version]
            with dbt_step_pod(cfg, deployment) as (_, run):
                run("build", json.dumps({"model": VERSIONED_MODEL, "vars": {"version": version}}))
            rerun = _in_stage(cfg, "state")
            if rerun["state"] != new:
                raise E2EError(f"{engine} {phase}: the rerun left {rerun['state']}, expected {new}")
            if before["snapshot"] is not None:
                earlier = _in_stage(cfg, "state", str(before["snapshot"]))["state"]
                if earlier != old:
                    raise E2EError(f"{engine} {phase}: the earlier snapshot reads {earlier}, expected {old}")
            log.info(f"  rerun ok: {new}; earlier snapshot readable: {before['snapshot'] is not None}")
            old = new
