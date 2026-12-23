"""Trino/Polaris catalog, namespace, and table-count assertions.

A stage deployed without Trino answers the same assertions from the Polaris catalog, read in its user-code pod.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openlakeforge_core import Domain, Product

from olf.common import log
from olf.infra import trino
from olf.infra.e2e._dagster import expected_repository_location_names, expected_user_code_pods
from olf.infra.e2e._shell import E2EConfig, E2EError, kubectl, load_provider_contracts_or_raise

POLARIS_POD_SELECTOR = "app.kubernetes.io/name=polaris,app.kubernetes.io/instance=polaris"
POLARIS_RESTART_TIMEOUT_SECONDS = 300
# kindnet programs a new pod's policy asynchronously (ADR 0017, Consequences), so a
# restarted Polaris is briefly unreachable after it reports Ready.
POLARIS_QUERY_RETRY_SECONDS = 60
PROBE_SCHEMA = "zz_olf_e2e_probe"
POLARIS_QUERY_RETRY_INTERVAL_SECONDS = 5
_TABLE_STATES = (
    "import json, sys; from openlakeforge_runtime import gold_maintenance; "
    "print(json.dumps(gold_maintenance.table_states(sys.argv[1:])))"
)
_PROBE_WRITE = (
    "import sys; from openlakeforge_runtime import gold_maintenance; gold_maintenance.probe_write(sys.argv[1])"
)
_DATA_FILES = (
    "import json, sys; from openlakeforge_runtime import gold_maintenance; "
    "print(json.dumps(gold_maintenance.data_files(sys.argv[1:])))"
)
_ISOLATION = (
    "import json, sys; from openlakeforge_runtime import gold_maintenance; "
    "print(json.dumps(gold_maintenance.probe_isolation(*sys.argv[1:])))"
)
# Smoke and the durability commands carry no contracts, and reading them runs Terraform: once per contract root.
_CONTRACTS: dict[Path, Mapping[str, Any]] = {}


def stage_catalog_name(cfg: E2EConfig) -> str:
    """The Iceberg catalog this run's stage is served under (see `olf.infra.trino.stage_catalog_name`)."""
    return trino.stage_catalog_name(cfg.environ)


def _glue_namespace_prefix(cfg: E2EConfig) -> str:
    return trino.glue_namespace_prefix(cfg.env, stage_catalog_name(cfg))


def has_trino(cfg: E2EConfig) -> bool:
    """Whether this run's stage has a Trino: its provider contract says `query.coordinator: none` when not."""
    contracts = cfg.provider_contracts
    if contracts is None:
        if cfg.contract_terraform_dir not in _CONTRACTS:
            _CONTRACTS[cfg.contract_terraform_dir] = load_provider_contracts_or_raise(cfg)
        contracts = _CONTRACTS[cfg.contract_terraform_dir]
    stage = (contracts.get("stages") or {}).get(trino.stage_from_catalog(stage_catalog_name(cfg))) or {}
    return (stage.get("query") or {}).get("coordinator") != "none"


def _table_source(cfg: E2EConfig) -> str:
    return "Trino" if has_trino(cfg) else "Polaris"


@dataclass(frozen=True)
class CatalogTable:
    """One table as `gold_maintenance.table_states` describes it."""

    snapshots: int
    rows: int
    snapshot_id: str
    committed_at: float | None
    comment: str
    columns: int
    undocumented: list[str]


def _in_user_code_pod(cfg: E2EConfig, script: str, *args: str) -> tuple[str, str]:
    """(pod, stdout) of `script` run by the stage's own Dagster code server, which holds the catalog credentials."""
    pods = expected_user_code_pods(cfg, expected_repository_location_names(cfg))
    if not pods:
        raise E2EError("no Dagster user-code pod to reach the catalog from.")
    command = ["exec", "-n", cfg.namespace, pods[0], "--", "python", "-c", script, *args]
    return pods[0], kubectl(cfg, command, capture=True)


def _pod_json(cfg: E2EConfig, script: str, *args: str, what: str) -> tuple[str, Any]:
    """(pod, the JSON `script` printed last) from the stage's user-code pod."""
    pod, output = _in_user_code_pod(cfg, script, *args)
    lines = [line for line in output.splitlines() if line.strip()]
    try:
        return pod, json.loads(lines[-1])
    except (IndexError, ValueError) as error:
        raise E2EError(f"the catalog read in {pod} printed no {what}: {lines[-3:]}") from error


def catalog_states(cfg: E2EConfig, schemas: list[str]) -> dict[str, dict[str, CatalogTable] | None]:
    """Each schema's tables as Polaris describes them, None for a schema that does not exist."""
    pod, states = _pod_json(cfg, _TABLE_STATES, *schemas, what="table state")
    try:
        return {
            schema: None if tables is None else {name: CatalogTable(**state) for name, state in tables.items()}
            for schema, tables in states.items()
        }
    except (AttributeError, TypeError) as error:
        raise E2EError(f"the catalog read in {pod} printed no table state: {states}") from error


def catalog_data_files(cfg: E2EConfig, schemas: list[str]) -> dict[str, dict[str, list[str]]]:
    """Schema -> table -> the files Polaris's current snapshot of it reads."""
    return _pod_json(cfg, _DATA_FILES, *schemas, what="data files")[1]


def catalog_isolation_answers(cfg: E2EConfig, sibling_warehouse: str, elsewhere: str) -> dict[str, Any]:
    """`gold_maintenance.probe_isolation` as the run's stage."""
    namespace = f"{_glue_namespace_prefix(cfg)}{PROBE_SCHEMA}"
    return _pod_json(cfg, _ISOLATION, sibling_warehouse, namespace, elsewhere, what="isolation answers")[1]


def catalog_tables(cfg: E2EConfig, schemas: list[str]) -> dict[str, dict[str, CatalogTable]]:
    """`catalog_states` of schemas that must all exist, as Trino's `SHOW TABLES` requires."""
    states = catalog_states(cfg, schemas)
    found = {schema: tables for schema, tables in states.items() if tables is not None}
    missing = sorted(set(schemas) - set(found))
    if missing:
        raise E2EError(f"Polaris has no namespace {', '.join(missing)} in {stage_catalog_name(cfg)}")
    return found


def check_trino_catalog(cfg: E2EConfig) -> None:
    if not has_trino(cfg):
        log.info("Skipping the Trino catalog listing: the stage has no Trino; the namespace check reads Polaris.")
        return
    log.step("Checking Trino catalogs...")
    catalog = stage_catalog_name(cfg)
    catalogs = trino_query(cfg, "SHOW CATALOGS")
    if catalog not in set(catalogs.splitlines()):
        raise E2EError(f"Trino did not expose the {catalog} catalog.")


def check_catalog_namespaces(cfg: E2EConfig) -> None:
    """Verify Polaris exposes every descriptor-derived namespace, through Trino where the stage has one."""
    log.step(f"Checking Polaris namespaces through {_table_source(cfg)}...")
    catalog = stage_catalog_name(cfg)
    prefix = _glue_namespace_prefix(cfg)
    expected = {
        f"{prefix}{name}" for name in (cfg.inventory.silver_namespace_names | cfg.inventory.gold_namespace_names)
    }
    if has_trino(cfg):
        namespaces = set(trino_query(cfg, f"SHOW SCHEMAS FROM {catalog}").splitlines())
    else:
        states = catalog_states(cfg, sorted(expected))
        namespaces = {name for name, tables in states.items() if tables is not None}
    missing = sorted(expected - namespaces)
    if missing:
        raise E2EError("Polaris is missing descriptor-derived namespaces: " + ", ".join(missing))


def list_tables(cfg: E2EConfig, schema: str, *, catalog: str | None = None) -> list[str]:
    """The tables listed in `schema`. Table names are not tracked anywhere; the catalog is the source."""
    # Another stage's `catalog` is its own Trino's to answer: the user-code pod reads this run's stage only.
    if catalog in (None, stage_catalog_name(cfg)) and not has_trino(cfg):
        return sorted(catalog_tables(cfg, [schema])[schema])
    out = trino_query(cfg, f"SHOW TABLES IN {catalog or stage_catalog_name(cfg)}.{schema}")
    return [line.strip() for line in out.splitlines() if line.strip()]


def product_gold_tables(cfg: E2EConfig, product: Product) -> list[str]:
    """`<product>_gold.<table>` for each Gold table the product has, requiring at least one."""
    schema = f"{_glue_namespace_prefix(cfg)}{product.gold_namespace}"
    tables = list_tables(cfg, schema)
    if not tables:
        raise E2EError(f"{product.id}: {_table_source(cfg)} lists no tables in {stage_catalog_name(cfg)}.{schema}")
    return [f"{product.gold_namespace}.{table}" for table in tables]


def _check_silver_tables(cfg: E2EConfig, domain: Domain) -> None:
    """A domain with products has Silver tables, and each one is a Floe entity."""
    schema = f"{_glue_namespace_prefix(cfg)}{domain.silver_namespace}"
    tables = set(list_tables(cfg, schema))
    if domain.products and not tables:
        raise E2EError(f"{domain.name}: {_table_source(cfg)} lists no tables in {stage_catalog_name(cfg)}.{schema}")
    unknown = sorted(tables - {entity.name for entity in cfg.inventory.floe_entities(domain)})
    if unknown:
        raise E2EError(f"{schema} holds table(s) no Floe entity declares: {', '.join(unknown)}")


def _check_gold_rows(cfg: E2EConfig, product: Product) -> None:
    catalog = stage_catalog_name(cfg)
    prefix = _glue_namespace_prefix(cfg)
    marts = product_gold_tables(cfg, product)
    schema = f"{prefix}{product.gold_namespace}"
    states = None if has_trino(cfg) else catalog_tables(cfg, [schema])[schema]
    for mart in marts:
        if states is None:
            count = int(trino_scalar(cfg, f"SELECT count(*) FROM {catalog}.{prefix}{mart}"))
        else:
            count = states[mart.split(".", 1)[1]].rows
        if count <= 0:
            raise E2EError(f"expected {catalog}.{prefix}{mart} to contain rows, got {count}")


# Gold facts and dimensions are the documented interface, so they must reach Trino with their dbt descriptions
# (`+persist_docs`). Marts are not held to this by name.
DOCUMENTED_GOLD_PREFIXES = ("fct_", "dim_")


def _check_gold_comments(cfg: E2EConfig, product: Product) -> None:
    catalog = stage_catalog_name(cfg)
    schema = f"{_glue_namespace_prefix(cfg)}{product.gold_namespace}"
    checked: list[str] = []
    # Every Gold engine persists dbt docs where Trino reads them: the table's `comment` property and each field's doc.
    states = None if has_trino(cfg) else catalog_tables(cfg, [schema])[schema]
    for table in list_tables(cfg, schema) if states is None else sorted(states):
        if not table.startswith(DOCUMENTED_GOLD_PREFIXES):
            continue
        state = None if states is None else states[table]
        if state is None:
            commented = int(
                trino_scalar(
                    cfg,
                    "SELECT count(*) FROM system.metadata.table_comments "
                    f"WHERE catalog_name = '{catalog}' AND schema_name = '{schema}' AND table_name = '{table}' "
                    "AND comment IS NOT NULL AND comment <> ''",
                )
            )
        else:
            commented = int(bool(state.comment))
        if commented != 1:
            raise E2EError(f"expected {catalog}.{schema}.{table} to carry a table comment from its dbt description")
        columns = (
            f"FROM {catalog}.information_schema.columns WHERE table_schema = '{schema}' AND table_name = '{table}'"
        )
        count = int(trino_scalar(cfg, f"SELECT count(*) {columns}")) if state is None else state.columns
        if count <= 0:
            raise E2EError(f"{_table_source(cfg)} lists no columns for {catalog}.{schema}.{table}")
        if state is None:
            bare = int(trino_scalar(cfg, f"SELECT count(*) {columns} AND (comment IS NULL OR comment = '')"))
        else:
            bare = len(state.undocumented)
        if bare:
            raise E2EError(f"{bare} column(s) of {catalog}.{schema}.{table} have no comment from their dbt description")
        checked.append(f"{schema}.{table}")
    if checked:
        log.info("Gold comments present: " + ", ".join(checked))


def check_trino_tables_and_marts(cfg: E2EConfig) -> None:
    check_trino_catalog(cfg)
    log.step("Checking Silver and Gold tables...")
    for domain in cfg.inventory.domains:
        _check_silver_tables(cfg, domain)
    for product in cfg.inventory.products:
        _check_gold_rows(cfg, product)
        _check_gold_comments(cfg, product)


def check_trino_product_tables_and_marts(cfg: E2EConfig, product: Product) -> None:
    """Verify the selected smoke product reached populated Silver and Gold tables."""
    check_trino_catalog(cfg)
    log.step(f"Checking Silver and Gold tables for {product.id}...")
    _check_silver_tables(cfg, cfg.inventory.domain_for_product(product))
    _check_gold_rows(cfg, product)


def retry_until_deadline(
    action: Callable[[], None],
    *,
    timeout: float = POLARIS_QUERY_RETRY_SECONDS,
    interval: float = POLARIS_QUERY_RETRY_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run `action` until it succeeds; re-raise its last E2EError once `timeout` has passed."""
    deadline = clock() + timeout
    while True:
        try:
            action()
            return
        except E2EError:
            if clock() >= deadline:
                raise
            sleep(interval)


def check_polaris_restart_recovery(cfg: E2EConfig) -> None:
    """Verify that Polaris keeps table identity after its pod is recreated."""
    log.step("Checking Polaris restart recovery...")
    pod_name = kubectl(
        cfg,
        [
            "get",
            "pods",
            "-n",
            cfg.platform_namespace,
            "-l",
            POLARIS_POD_SELECTOR,
            "-o",
            "jsonpath={.items[0].metadata.name}",
        ],
        capture=True,
    ).strip()
    if not pod_name:
        raise E2EError("could not find the Polaris pod to restart.")

    kubectl(cfg, ["delete", "pod", pod_name, "-n", cfg.platform_namespace])
    kubectl(
        cfg,
        [
            "wait",
            "--for=condition=Ready",
            "pod",
            "-n",
            cfg.platform_namespace,
            "-l",
            POLARIS_POD_SELECTOR,
            f"--timeout={POLARIS_RESTART_TIMEOUT_SECONDS}s",
        ],
    )
    # Write first: a read-only recheck passed while commits failed with "Not
    # authorized" because Polaris signed tokens with a per-start key.
    retry_until_deadline(lambda: check_trino_write(cfg))
    retry_until_deadline(lambda: check_trino_tables_and_marts(cfg))


def check_trino_write(cfg: E2EConfig) -> None:
    """Prove Polaris accepts a commit. With no Trino, the user-code pod appends a row through PyIceberg.

    With Trino, append a row to a scratch Iceberg table through the long-lived coordinator, then
    create and drop the temporary view a dbt incremental merge builds and drops on every run
    after its first (Polaris refuses that drop unless the stage catalog allows purge).

    The scratch schema keeps the table out of the Silver and Gold counts.
    """
    namespace = f"{_glue_namespace_prefix(cfg)}{PROBE_SCHEMA}"
    if not has_trino(cfg):
        _in_user_code_pod(cfg, _PROBE_WRITE, namespace)
        return
    schema = f"{stage_catalog_name(cfg)}.{namespace}"
    try:
        trino_query(cfg, f"CREATE SCHEMA IF NOT EXISTS {schema}")
        trino_query(cfg, f"CREATE TABLE IF NOT EXISTS {schema}.probe (probe integer)")
        trino_query(cfg, f"INSERT INTO {schema}.probe VALUES (1)")
        trino_query(cfg, f"CREATE OR REPLACE VIEW {schema}.probe__dbt_tmp AS SELECT probe FROM {schema}.probe")
        trino_query(cfg, f"DROP VIEW {schema}.probe__dbt_tmp")
    except E2EError as exc:
        # The CLI's own stderr does not survive `kubectl exec`; the coordinator log names the cause.
        service, namespace = _trino_service(cfg)
        args = ["logs", "-n", namespace, f"deploy/{service}-coordinator", "--tail=200"]
        tail = kubectl(cfg, args, capture=True)
        raise E2EError(f"{exc}\nTrino coordinator log tail:\n{tail}") from exc


def _trino_service(cfg: E2EConfig, stage: str | None = None) -> tuple[str, str]:
    """(Service, namespace) of the coordinator that serves `stage`, or the selected stage's by default.

    The environment carries only the selected stage's endpoint, so another stage's comes from the contracts.
    """
    if stage and stage != trino.stage_from_catalog(stage_catalog_name(cfg)):
        return trino.contract_service(load_provider_contracts_or_raise(cfg), stage, namespace=cfg.platform_namespace)
    return trino.service_name(cfg.environ, "trino"), trino.service_namespace(cfg.environ, cfg.platform_namespace)


def trino_scalar(cfg: E2EConfig, sql: str) -> str:
    return parse_trino_scalar(trino_query(cfg, sql))


def trino_query(
    cfg: E2EConfig,
    sql: str,
    *,
    stage: str | None = None,
    credential: str | None = None,
) -> str:
    """Run `sql` on a stage's coordinator with the stage processing principal's Polaris token.

    The overrides are for the isolation probes: another stage's coordinator, and
    the processing credential the coordinator mints its Polaris token from, as
    `cli_script` reads it (`trino.decode_credential("")` sends no token).
    """
    catalog = stage_catalog_name(cfg)
    service, namespace = _trino_service(cfg, stage)
    if stage and stage != trino.stage_from_catalog(catalog):
        catalog = f"{trino.STAGE_CATALOG_PREFIX}{stage}"  # another stage's coordinator serves only its own catalog
    target = trino.TrinoTarget(
        provider=cfg.env,
        kube_context=cfg.kube_context,
        namespace=namespace,
        catalog=catalog,
        stage=stage or trino.stage_from_catalog(catalog),
        service=service,
    )
    # The applied contract names only its own stage's processing Secret, so a query on another stage's
    # coordinator carries no token unless the caller passes one.
    stdin = credential if credential is not None else trino.decode_credential("")
    lookup = trino.processing_credential_args(cfg.environ, cfg.namespace)  # the stage's, not the coordinator's
    if credential is None and lookup is not None and target.stage == trino.stage_from_catalog(stage_catalog_name(cfg)):
        stdin = processing_credential(cfg, lookup)
    return kubectl(
        cfg,
        trino.exec_args(target, sql, output_format="CSV_UNQUOTED"),
        capture=True,
        retry_transient=True,
        input_text=stdin,
    )


def processing_credential(cfg: E2EConfig, lookup: list[str]) -> str:
    """The processing credential `lookup` (`trino.processing_credential_args`) prints, as `cli_script` reads it."""
    return trino.decode_credential(kubectl(cfg, lookup, capture=True, retry_transient=True))


def parse_trino_scalar(output: str) -> str:
    values = [line.strip().replace("\r", "") for line in output.splitlines() if line.strip()]
    if not values:
        raise E2EError("Trino query returned no scalar value.")
    return values[-1]


def assert_scalar_equals(actual: str, expected: str, label: str) -> None:
    if actual != expected:
        raise E2EError(f"expected {label} {expected}, got {actual}")
