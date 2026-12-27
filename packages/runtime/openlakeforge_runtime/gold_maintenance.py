from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from typing import Any

from openlakeforge_runtime.dbt.render_profiles import product_names
from openlakeforge_runtime.polaris_token import mint_token

MAINTENANCE_ENGINE_ENV = "OPENLAKEFORGE_MAINTENANCE_ENGINE"
# Sent by the e2e's isolation probe: a bearer token Polaris never issued.
INVALID_TOKEN = "zz-olf-e2e-invalid-token"

# Trino refuses `expire_snapshots` / `remove_orphan_files` below
# `iceberg.expire-snapshots.min-retention` / `iceberg.remove-orphan-files.min-retention`,
# both 7d by default. infra/terraform/modules/query/trino sets neither, so 7d is what a
# stage enforces; checking it here fails the run before any table is touched, with the
# reason, instead of once per table from the server.
MIN_RETENTION_DAYS = 7
# Floe's own floor. Its retry guard reads the snapshots this recent to tell whether a dead run committed its inputs.
MIN_RETAINED_SNAPSHOTS = 10


class RetentionBelowMinimum(ValueError):
    pass


def check_retention(older_than_days: int, retain_last: int, orphan_delay_days: int) -> None:
    if retain_last < MIN_RETAINED_SNAPSHOTS:
        raise RetentionBelowMinimum(f"retain_last={retain_last} is below the minimum of {MIN_RETAINED_SNAPSHOTS}")
    for name, days in (("older_than_days", older_than_days), ("orphan_delay_days", orphan_delay_days)):
        if days < MIN_RETENTION_DAYS:
            raise RetentionBelowMinimum(f"{name}={days} is below the minimum retention of {MIN_RETENTION_DAYS} days")


def connect() -> Any:
    """A Trino connection as the stage's dbt identity: the same variables the dbt profile reads."""
    import trino  # deferred: the module loads (and is tested) without a Trino client

    env = os.environ
    user = env["OPENLAKEFORGE_DBT_TRINO_USER"]
    return trino.dbapi.connect(
        host=env["OPENLAKEFORGE_QUERY_TRINO_HOST"],
        port=int(env["OPENLAKEFORGE_QUERY_TRINO_PORT"]),
        user=user,
        catalog=env["OPENLAKEFORGE_CATALOG_NAME"],
        http_scheme="http",
        extra_credential=[("token", mint_token())],
    )


def gold_schemas(gold_root: Any) -> list[str]:
    """Each product's Gold schema, named as openlakeforge_dbt's generate_schema_name names it."""
    prefix = os.environ.get("OPENLAKEFORGE_CATALOG_SCHEMA_PREFIX", "")
    return [f"{prefix}{product}_gold" for product in product_names(gold_root)]


def _rows(connection: Any, sql: str) -> list[tuple]:
    cursor = connection.cursor()
    cursor.execute(sql)
    return list(cursor.fetchall())


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def maintain_tables(
    connection: Any,
    schemas: Iterable[str],
    *,
    compact: bool,
    older_than_days: int,
    retain_last: int,
    orphan_delay_days: int,
    dry_run: bool,
    log: Callable[[str, dict], None],
) -> list[dict]:
    """Rewrite small files (`compact`), expire snapshots and remove orphan files with Trino; one result per table.

    A failing table does not stop the others; the caller fails the run on any `error`. The
    procedures are idempotent, so rerunning after an interruption only repeats the remaining work.
    The dry run counts the candidates `expire_snapshots` considers: snapshots past the window that
    no branch or tag head holds. It is an upper bound, not a forecast: `retain_last`, a table's
    `history.expire.min-snapshots-to-keep` and branch retention can keep some of them. Trino can
    list no orphan files and plan no compaction, so those are not reported.
    """
    check_retention(older_than_days, retain_last, orphan_delay_days)
    results: list[dict] = []
    for schema in schemas:
        tables = _rows(
            connection,
            "SELECT table_name FROM information_schema.tables "
            f"WHERE table_schema = {_literal(schema)} AND table_type = 'BASE TABLE' ORDER BY table_name",
        )
        for (table,) in tables:
            relation = f"{_quote(schema)}.{_quote(table)}"
            result: dict = {"schema": schema, "table": table, "dry_run": dry_run}
            try:
                if dry_run:
                    metadata = f"{_quote(schema)}.{_quote(table + '$snapshots')}"
                    refs = f"{_quote(schema)}.{_quote(table + '$refs')}"
                    ((count,),) = _rows(
                        connection,
                        f"SELECT count(*) FROM {metadata} WHERE committed_at < current_timestamp - "
                        f"INTERVAL '{older_than_days}' DAY AND snapshot_id NOT IN (SELECT snapshot_id FROM {refs})",
                    )
                    result["expired_snapshots"] = count
                else:
                    if compact:
                        _rows(connection, f"ALTER TABLE {relation} EXECUTE optimize")
                    _rows(
                        connection,
                        f"ALTER TABLE {relation} EXECUTE expire_snapshots("
                        f"retention_threshold => '{older_than_days}d', retain_last => {int(retain_last)})",
                    )
                    _rows(
                        connection,
                        f"ALTER TABLE {relation} EXECUTE "
                        f"remove_orphan_files(retention_threshold => '{orphan_delay_days}d')",
                    )
            except Exception as error:  # recorded per table, then the caller fails the run
                result["error"] = str(error)
            log("Maintained Iceberg table", result)
            results.append(result)
    return results


def maintenance_engine() -> str:
    """`spec.maintenance.engine`, set by activation. An olf from before the setting sends none: then its default."""
    on_polaris = os.environ.get("OPENLAKEFORGE_CATALOG_IMPLEMENTATION") == "catalog.iceberg_rest.polaris"
    engine = os.environ.get(MAINTENANCE_ENGINE_ENV) or ("bergman" if on_polaris else "trino")
    if engine not in ("trino", "bergman"):
        raise ValueError(f"Unsupported {MAINTENANCE_ENGINE_ENV} {engine!r}. Supported: trino, bergman.")
    return engine


def open_catalog(warehouse: str = "", token: str | None = None) -> Any:
    """The Polaris REST catalog as the dbt writer, with the stage's storage key (nothing is vended to this pod).

    `warehouse` names another stage's catalog, and `token` replaces the minted one ("" sends none): only the e2e's
    isolation probes pass them.
    """
    from pyiceberg.catalog import load_catalog  # deferred like trino: the module loads without a catalog client

    env = os.environ
    # The Secret is mounted whole, so its keys arrive under the names the contract carries.
    key_id = env[env.get("OPENLAKEFORGE_STORAGE_ACCESS_KEY_ID_KEY") or "AWS_ACCESS_KEY_ID"]
    secret = env[env.get("OPENLAKEFORGE_STORAGE_SECRET_ACCESS_KEY_KEY") or "AWS_SECRET_ACCESS_KEY"]
    properties: dict[str, Any] = {
        "type": "rest",
        "uri": env["OPENLAKEFORGE_CATALOG_REST_URI"],
        "warehouse": warehouse or env.get("OPENLAKEFORGE_CATALOG_WAREHOUSE") or env["OPENLAKEFORGE_CATALOG_NAME"],
        "token": mint_token() if token is None else token,
        # Left out of every request: Polaris refuses delegation it cannot vend, as in the DuckDB profile.
        "header.X-Iceberg-Access-Delegation": None,
        "s3.region": env.get("OPENLAKEFORGE_STORAGE_REGION", ""),
        "s3.path-style-access": env.get("OPENLAKEFORGE_STORAGE_PATH_STYLE_ACCESS", "false"),
        "s3.access-key-id": key_id,
        "s3.secret-access-key": secret,
    }
    if env.get("OPENLAKEFORGE_STORAGE_ENDPOINT"):
        properties["s3.endpoint"] = env["OPENLAKEFORGE_STORAGE_ENDPOINT"]
    if token == "":
        del properties["token"]
    return load_catalog("openlakeforge", **properties)


def table_states(namespaces: Iterable[str]) -> dict[str, dict[str, dict[str, Any]] | None]:
    """Each namespace's tables as the catalog describes them, None for a namespace that does not exist.

    The e2e execs this in the user-code pod, so the machine running it holds no catalog or storage credential.
    """
    from pyiceberg.exceptions import NoSuchNamespaceError

    catalog = open_catalog()
    states: dict[str, dict[str, dict[str, Any]] | None] = {}
    for namespace in namespaces:
        try:
            identifiers = sorted(catalog.list_tables(namespace))
        except NoSuchNamespaceError:
            states[namespace] = None
            continue
        states[namespace] = {identifier[-1]: _table_state(catalog.load_table(identifier)) for identifier in identifiers}
    return states


def _table_state(table: Any) -> dict[str, Any]:
    snapshot = table.current_snapshot()
    summary = snapshot.summary.additional_properties if snapshot and snapshot.summary else {}
    rows = int(summary.get("total-records", 0))
    # `total-records` still counts the rows that merge-on-read delete files removed; only a scan applies them.
    if int(summary.get("total-delete-files", 0)) > 0:
        rows = table.scan().count()
    fields = table.schema().fields
    return {
        "snapshots": len(table.metadata.snapshots),
        "rows": rows,
        "snapshot_id": str(snapshot.snapshot_id) if snapshot else "",
        "committed_at": snapshot.timestamp_ms / 1000 if snapshot else None,
        "comment": table.properties.get("comment", ""),
        "columns": len(fields),
        "undocumented": [field.name for field in fields if not field.doc],
    }


def probe_write(namespace: str) -> None:
    """Append one row to `<namespace>.probe`: the e2e's proof that Polaris accepts a commit, with no query engine."""
    import pyarrow as pa

    catalog = open_catalog()
    catalog.create_namespace_if_not_exists(namespace)
    table = catalog.create_table_if_not_exists(f"{namespace}.probe", schema=pa.schema([("probe", pa.int32())]))
    table.append(pa.table({"probe": pa.array([1], pa.int32())}))


def data_files(namespaces: Iterable[str]) -> dict[str, dict[str, list[str]]]:
    """The files each table of each namespace reads in its current snapshot, delete files included."""
    catalog = open_catalog()
    return {
        namespace: {
            identifier[-1]: sorted(
                {
                    file.file_path
                    for task in catalog.load_table(identifier).scan().plan_files()
                    for file in (task.file, *task.delete_files)
                }
            )
            for identifier in sorted(catalog.list_tables(namespace))
        }
        for namespace in namespaces
    }


def _answer(call: Callable[[], object]) -> dict[str, str] | None:
    """None where `call` succeeded, else the exception's type and message."""
    try:
        call()
    except Exception as error:
        return {"type": type(error).__name__, "message": str(error)[:500]}
    return None


def probe_isolation(sibling_warehouse: str, namespace: str, elsewhere: str) -> dict[str, dict[str, str] | None]:
    """What Polaris answers this stage's identity for each call it must refuse, and for the control it must not.

    `elsewhere` is a location in the sibling's storage, `namespace` this stage's scratch namespace. The e2e judges
    the answers (`_answer`); a probe table that was made after all is removed here, and a failed removal is
    answered under `<probe>_cleanup`.
    """
    import pyarrow as pa

    answers = {
        "own_catalog": _answer(lambda: open_catalog().list_namespaces()),
        "sibling_catalog": _answer(lambda: open_catalog(warehouse=sibling_warehouse).list_namespaces()),
        "no_token": _answer(lambda: open_catalog(token="").list_namespaces()),
        "invalid_token": _answer(lambda: open_catalog(token=INVALID_TOKEN).list_namespaces()),
    }
    created, registered = f"{namespace}.location_probe", f"{namespace}.register_probe"

    def create() -> None:
        catalog = open_catalog()
        catalog.create_namespace_if_not_exists(namespace)
        schema = pa.schema([("probe", pa.int32())])
        catalog.create_table(created, schema=schema, location=f"{elsewhere}/location_probe")

    def register() -> None:
        catalog = open_catalog()
        catalog.create_namespace_if_not_exists(namespace)
        catalog.register_table(registered, f"{elsewhere}/register_probe/metadata/v1.metadata.json")

    # A registered table is only dropped: purging it would delete the files it names.
    for name, call, remove in (
        ("create_table", create, lambda: open_catalog().purge_table(created)),
        ("register_table", register, lambda: open_catalog().drop_table(registered)),
    ):
        answers[name] = _answer(call)
        left = _answer(remove)
        if left and left["type"] != "NoSuchTableError":
            answers[f"{name}_cleanup"] = left
    return answers
