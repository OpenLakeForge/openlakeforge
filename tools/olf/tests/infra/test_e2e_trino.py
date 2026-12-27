import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import E2E_INVENTORY, e2e_cfg

from olf.infra import dagster_jobs
from olf.infra.e2e import _trino
from olf.infra.e2e._shell import E2EConfig, E2EError


@pytest.fixture(autouse=True)
def _stack_with_trino(monkeypatch: pytest.MonkeyPatch) -> None:
    """A contract with no `query.coordinator`, as every stack with a Trino has; no Terraform is run."""
    monkeypatch.setattr(_trino, "load_provider_contracts_or_raise", lambda _cfg: {"stages": {"dev": {"query": {}}}})


def test_check_catalog_namespaces_reports_missing_descriptor_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    available = E2E_INVENTORY.silver_namespace_names | (E2E_INVENTORY.gold_namespace_names - {"order_revenue_gold"})
    monkeypatch.setattr(_trino, "trino_query", lambda _cfg, _sql: "\n".join(sorted(available)))

    with pytest.raises(E2EError, match="order_revenue_gold"):
        _trino.check_catalog_namespaces(e2e_cfg(tmp_path))


def _trino_listing(monkeypatch: pytest.MonkeyPatch, tables: dict[str, list[str]]) -> None:
    """Answer `SHOW TABLES IN <catalog>.<schema>` from `tables`, keyed by schema."""
    monkeypatch.setattr(_trino, "check_trino_catalog", lambda _cfg: None)
    monkeypatch.setattr(_trino, "trino_query", lambda _cfg, sql: "\n".join(tables.get(sql.rsplit(".", 1)[-1], [])))


def test_smoke_product_table_check_fails_for_an_empty_gold_mart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    product = E2E_INVENTORY.default_product
    _trino_listing(monkeypatch, {product.silver_namespace: ["orders"], product.gold_namespace: ["mart"]})
    monkeypatch.setattr(_trino, "trino_scalar", lambda _cfg, _sql: "0")

    with pytest.raises(E2EError, match="expected iceberg"):
        _trino.check_trino_product_tables_and_marts(e2e_cfg(tmp_path, suite="smoke"), product)


def test_product_table_check_requires_a_gold_table(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    product = E2E_INVENTORY.default_product
    _trino_listing(monkeypatch, {product.silver_namespace: ["orders"]})

    with pytest.raises(E2EError, match=f"{product.id}: Trino lists no tables"):
        _trino.check_trino_product_tables_and_marts(e2e_cfg(tmp_path, suite="smoke"), product)


def test_product_table_check_rejects_a_silver_table_no_floe_entity_declares(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    product = E2E_INVENTORY.default_product
    _trino_listing(monkeypatch, {product.silver_namespace: ["orders", "stray"], product.gold_namespace: ["mart"]})

    with pytest.raises(E2EError, match="no Floe entity declares: stray"):
        _trino.check_trino_product_tables_and_marts(e2e_cfg(tmp_path, suite="smoke"), product)


def test_parse_trino_scalar_returns_last_non_empty_line() -> None:
    assert _trino.parse_trino_scalar("\n15\r\n") == "15"


def test_trino_scalar_requests_transient_kubectl_retries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict] = []

    def kubectl(_cfg, args, *, capture=False, retry_transient=False, input_text=None):
        calls.append({"args": args, "capture": capture, "retry_transient": retry_transient})
        return "" if args[0] == "get" else "6\n"

    monkeypatch.setattr(_trino, "kubectl", kubectl)

    assert _trino.trino_scalar(e2e_cfg(tmp_path), "SELECT count(*) FROM iceberg.test.table") == "6"
    assert all(call["capture"] and call["retry_transient"] for call in calls)


def test_check_polaris_restart_recovery_waits_then_rechecks_trino(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands: list[list[str]] = []
    checks: list[str] = []

    def kubectl(_cfg, args, *, capture=False, retry_transient=False):
        commands.append(args)
        assert not retry_transient
        if args[0] == "get":
            assert capture
            return "polaris-6b8d7d9f5c-abcde"
        assert not capture
        return ""

    monkeypatch.setattr(_trino, "kubectl", kubectl)
    monkeypatch.setattr(_trino, "check_trino_write", lambda _cfg: checks.append("write"))
    monkeypatch.setattr(_trino, "check_trino_tables_and_marts", lambda _cfg: checks.append("trino"))

    _trino.check_polaris_restart_recovery(e2e_cfg(tmp_path))

    assert commands == [
        [
            "get",
            "pods",
            "-n",
            "lakehouse",
            "-l",
            "app.kubernetes.io/name=polaris,app.kubernetes.io/instance=polaris",
            "-o",
            "jsonpath={.items[0].metadata.name}",
        ],
        ["delete", "pod", "polaris-6b8d7d9f5c-abcde", "-n", "lakehouse"],
        [
            "wait",
            "--for=condition=Ready",
            "pod",
            "-n",
            "lakehouse",
            "-l",
            "app.kubernetes.io/name=polaris,app.kubernetes.io/instance=polaris",
            "--timeout=300s",
        ],
    ]
    assert checks == ["write", "trino"]


def test_check_polaris_restart_recovery_requires_a_pod(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_trino, "kubectl", lambda *_args, **_kwargs: "")

    with pytest.raises(E2EError, match="could not find the Polaris pod"):
        _trino.check_polaris_restart_recovery(e2e_cfg(tmp_path))


def test_assert_scalar_equals_reports_mismatch() -> None:
    with pytest.raises(E2EError, match="expected Gold mart count 9, got 8"):
        _trino.assert_scalar_equals("8", "9", "Gold mart count")


def test_shared_services_are_queried_in_the_shared_namespace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Trino and Polaris are deployed once per cluster, in a namespace of their
    own; only Dagster and Superset live in the stage namespace."""
    from dataclasses import replace

    commands: list[list[str]] = []

    def _fake_kubectl(_cfg, args, **_kwargs):
        commands.append(args)
        return "" if args[0] == "get" else "trino-coordinator-1\n"

    monkeypatch.setattr(_trino, "kubectl", _fake_kubectl)
    cfg = replace(e2e_cfg(tmp_path), namespace="olf-dev", shared_namespace="olf-system")

    _trino.trino_query(cfg, "SELECT 1")

    assert commands[-1][:4] == ["exec", "-i", "-n", "olf-system"]


def test_trino_query_runs_the_cli_on_the_plain_http_listener(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run the command the coordinator pod would run, with a stub `trino`: no HTTPS server, no password (ADR 0016)."""
    import subprocess

    stub = tmp_path / "trino"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")

    def _run_in_pod(_cfg, args, **kwargs):
        if args[0] != "exec":
            return ""
        return subprocess.run(
            args[args.index("--") + 1 :], capture_output=True, text=True, check=True, input=kwargs.get("input_text")
        ).stdout

    monkeypatch.setattr(_trino, "kubectl", _run_in_pod)

    argv = _trino.trino_query(e2e_cfg(tmp_path), "SELECT 1").splitlines()

    assert argv[-2:] == ["--execute", "SELECT 1"]
    assert "--server" not in argv
    assert "--password" not in argv


def test_check_trino_write_appends_and_drops_a_dbt_temporary_view(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An incremental model's second run drops `<model>__dbt_tmp`; the probe makes the same drop."""
    sql: list[str] = []
    monkeypatch.setattr(_trino, "trino_query", lambda _cfg, statement: sql.append(statement) or "")

    _trino.check_trino_write(e2e_cfg(tmp_path))

    assert [s.split(" ")[0] for s in sql] == ["CREATE", "CREATE", "INSERT", "CREATE", "DROP"]
    assert all("zz_olf_e2e_probe" in s for s in sql)
    assert sql[-1].startswith("DROP VIEW ") and sql[-1].endswith("__dbt_tmp")


def test_polaris_token_key_is_created_in_cluster_and_wired_by_name() -> None:
    """A per-start key voids Trino's token on restart; the key must stay out of Terraform state."""
    import hcl2

    text = (Path(__file__).parents[4] / "infra/terraform/modules/catalog/polaris/release.tf").read_text()
    assert 'random_password" "token' not in text
    assert "symmetric.key=" in text and "/dev/urandom" in text  # generated by the Job
    assert 'resource "kubernetes_secret_v1" "token_broker"' not in text
    doc = hcl2.loads(text)
    resources = {(k, n) for r in doc["resource"] for k, blocks in r.items() for n in blocks}
    assert ("kubernetes_job_v1", "token_broker_key") in resources
    helm = next(b["polaris"] for r in doc["resource"] for k, b in r.items() if k == "helm_release")
    values = str(helm["values"])
    assert "tokenBroker" in values and "symmetric-key" in values and "local.token_broker_secret" in values


def test_trino_query_reads_no_credential_unless_the_contract_names_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[list[str], dict]] = []

    def _fake_kubectl(_cfg, args, **kwargs):
        calls.append((args, kwargs))
        return "trino-coordinator-1\n"

    monkeypatch.setattr(_trino, "kubectl", _fake_kubectl)

    _trino.trino_query(e2e_cfg(tmp_path), "SELECT 1")

    assert all(args[:2] != ["get", "secret"] for args, _ in calls)
    assert calls[-1][1]["input_text"] == "\n\n"


@pytest.mark.parametrize(("stage", "namespace"), [("dev", "olf-dev"), ("prod", "olf-prod")])
def test_trino_query_execs_into_the_stage_coordinator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str, namespace: str
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(_trino, "kubectl", lambda _cfg, args, **_kw: calls.append(args) or "1")
    cfg = e2e_cfg(tmp_path)
    cfg = type(cfg)(
        **{
            **cfg.__dict__,
            "environ": {
                "OPENLAKEFORGE_QUERY_TRINO_HOST": f"trino-{stage}.{namespace}",
                "OPENLAKEFORGE_QUERY_TRINO_CATALOG": f"lakehouse_{stage}",
            },
        }
    )

    _trino.trino_query(cfg, "SELECT 1")

    exec_args = calls[-1]
    assert exec_args[exec_args.index("-n") + 1] == namespace


def test_each_stage_is_probed_against_its_own_coordinator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = e2e_cfg(tmp_path)
    cfg = type(cfg)(
        **{
            **cfg.__dict__,
            "environ": {
                "OPENLAKEFORGE_QUERY_TRINO_CATALOG": "lakehouse_dev",
                "OPENLAKEFORGE_QUERY_TRINO_HOST": "trino-dev.olf-dev",
            },
        }
    )
    contracts = {
        "stages": {
            "dev": {"query": {"endpoint": "http://trino-dev.olf-dev:8080"}},
            "prod": {"query": {"endpoint": "http://trino-prod.olf-prod:8080"}},
        }
    }
    monkeypatch.setattr(_trino, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    calls: list[list[str]] = []
    monkeypatch.setattr(_trino, "kubectl", lambda _cfg, args, **_: calls.append(args) or "")

    _trino.trino_query(cfg, "select 1")
    _trino.trino_query(cfg, "select 1", stage="prod")

    def exec_target(args: list[str]) -> tuple[str, str, str]:
        return args[args.index("-n") + 1], args[args.index("-n") + 2], args[args.index("--catalog") + 1]

    assert [exec_target(c) for c in calls] == [
        ("olf-dev", "deploy/trino-dev-coordinator", "lakehouse_dev"),
        ("olf-prod", "deploy/trino-prod-coordinator", "lakehouse_prod"),
    ]


def _comment_probe(monkeypatch: pytest.MonkeyPatch, *, table_comments: str, bare_columns: str) -> list[str]:
    queries: list[str] = []

    def scalar(_cfg, sql):
        queries.append(sql)
        if "table_comments" in sql:
            return table_comments
        return bare_columns if "comment IS NULL" in sql else "7"

    monkeypatch.setattr(_trino, "list_tables", lambda _cfg, _schema, catalog=None: ["fct_lines", "mart_totals"])
    monkeypatch.setattr(_trino, "trino_scalar", scalar)
    return queries


def test_gold_comments_are_required_on_facts_and_dimensions_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    queries = _comment_probe(monkeypatch, table_comments="1", bare_columns="0")

    _trino._check_gold_comments(e2e_cfg(tmp_path), E2E_INVENTORY.products[0])

    assert queries and all("fct_lines" in sql for sql in queries)


def test_the_checked_tables_are_logged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _comment_probe(monkeypatch, table_comments="1", bare_columns="0")

    _trino._check_gold_comments(e2e_cfg(tmp_path), E2E_INVENTORY.products[0])

    output = capsys.readouterr()
    assert "Gold comments present:" in output.out + output.err
    assert "fct_lines" in output.out + output.err
    assert "mart_totals" not in output.out + output.err


def test_a_fact_without_a_table_comment_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _comment_probe(monkeypatch, table_comments="0", bare_columns="0")

    with pytest.raises(E2EError, match="fct_lines to carry a table comment"):
        _trino._check_gold_comments(e2e_cfg(tmp_path), E2E_INVENTORY.products[0])


def test_a_fact_with_uncommented_columns_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _comment_probe(monkeypatch, table_comments="1", bare_columns="3")

    with pytest.raises(E2EError, match="3 column"):
        _trino._check_gold_comments(e2e_cfg(tmp_path), E2E_INVENTORY.products[0])


def _table(rows: int = 5, *, comment: str = "Documented.", undocumented: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "snapshots": 1,
        "rows": rows,
        "snapshot_id": "42",
        "committed_at": 1000.0,
        "comment": comment,
        "columns": 2,
        "undocumented": list(undocumented),
    }


def _lake() -> dict[str, dict[str, dict[str, Any]]]:
    """Every descriptor namespace, one declared Silver table per domain and one documented fact per product."""
    silver = {
        domain.silver_namespace: {entity.name: _table() for entity in E2E_INVENTORY.floe_entities(domain)}
        for domain in E2E_INVENTORY.domains
    }
    gold = {product.gold_namespace: {"fct_orders": _table()} for product in E2E_INVENTORY.products}
    return silver | gold


def _without_trino(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lake: dict[str, dict[str, dict[str, Any]]]
) -> tuple[E2EConfig, list[list[str]]]:
    calls: list[list[str]] = []

    def kubectl(_cfg: object, args: list[str], **_kwargs: Any) -> str:
        calls.append(args)
        if args[7] == _trino._PROBE_WRITE:
            return ""
        return "noise\n" + json.dumps({schema: lake.get(schema) for schema in args[8:]}) + "\n"

    monkeypatch.setattr(dagster_jobs, "kubectl", kubectl)
    monkeypatch.setattr(dagster_jobs, "expected_repository_location_names", lambda _cfg: ["sales"])
    monkeypatch.setattr(dagster_jobs, "expected_user_code_pods", lambda _cfg, names: [f"{names[0]}-pod"])
    cfg = dataclasses.replace(
        e2e_cfg(tmp_path),
        environ={"OPENLAKEFORGE_QUERY_TRINO_CATALOG": "lakehouse_dev"},
        provider_contracts={"stages": {"dev": {"query": {"coordinator": "none"}}}},
    )
    return cfg, calls


def test_without_trino_every_read_goes_to_the_user_code_pod(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg, calls = _without_trino(monkeypatch, tmp_path, _lake())

    _trino.check_catalog_namespaces(cfg)
    _trino.check_trino_product_tables_and_marts(cfg, E2E_INVENTORY.default_product)
    _trino.check_trino_tables_and_marts(cfg)
    _trino.check_trino_write(cfg)

    assert calls
    assert all(args[:7] == ["exec", "-n", "lakehouse", "sales-pod", "--", "python", "-c"] for args in calls)
    assert calls[-1][7:] == [_trino._PROBE_WRITE, "zz_olf_e2e_probe"]


@pytest.mark.parametrize(
    ("namespace", "tables", "message"),
    [
        ("gold", {"fct_orders": _table(rows=0)}, "to contain rows, got 0"),
        ("gold", {}, "Polaris lists no tables"),
        ("gold", None, "Polaris has no namespace"),
        ("gold", {"fct_orders": _table(comment="")}, "to carry a table comment"),
        ("gold", {"fct_orders": _table(undocumented=("id",))}, "1 column\\(s\\) of .* have no comment"),
        ("silver", {}, "Polaris lists no tables"),
        ("silver", {"stray": _table()}, "no Floe entity declares: stray"),
    ],
)
def test_without_trino_a_bad_table_still_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, namespace: str, tables: dict | None, message: str
) -> None:
    lake: dict = _lake()
    product = E2E_INVENTORY.default_product
    lake[product.gold_namespace if namespace == "gold" else product.silver_namespace] = tables
    cfg, _calls = _without_trino(monkeypatch, tmp_path, lake)

    with pytest.raises(E2EError, match=message):
        _trino.check_trino_tables_and_marts(cfg)


def test_without_trino_a_missing_namespace_is_not_read_as_an_empty_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lake = _lake()
    del lake["order_revenue_gold"]
    cfg, _calls = _without_trino(monkeypatch, tmp_path, lake)

    with pytest.raises(E2EError, match="missing descriptor-derived namespaces: order_revenue_gold"):
        _trino.check_catalog_namespaces(cfg)


def test_without_trino_a_refused_commit_fails_the_write_probe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg, _calls = _without_trino(monkeypatch, tmp_path, _lake())

    def refuse(_cfg: object, _args: list[str], **_kwargs: Any) -> str:
        raise E2EError("ForbiddenError: not authorized")

    monkeypatch.setattr(dagster_jobs, "kubectl", refuse)

    with pytest.raises(E2EError, match="not authorized"):
        _trino.check_trino_write(cfg)


def test_the_contract_of_a_run_that_carries_none_is_read_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    reads: list[object] = []

    def load(_cfg: object) -> dict:
        reads.append(_cfg)
        return {"stages": {"dev": {"query": {"coordinator": "none"}}}}

    monkeypatch.setattr(_trino, "load_provider_contracts_or_raise", load)
    cfg = dataclasses.replace(e2e_cfg(tmp_path), environ={"OPENLAKEFORGE_QUERY_TRINO_CATALOG": "lakehouse_dev"})

    assert (_trino.has_trino(cfg), _trino.has_trino(cfg), len(reads)) == (False, False, 1)


def test_an_aws_contract_has_a_trino(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = dataclasses.replace(e2e_cfg(tmp_path, env="aws"), environ={}, provider_contracts={"stages": {"dev": {}}})

    assert _trino.has_trino(cfg)


def test_the_isolation_and_data_file_reads_go_to_the_user_code_pod(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg, _calls = _without_trino(monkeypatch, tmp_path, _lake())
    calls: list[list[str]] = []
    monkeypatch.setattr(
        dagster_jobs, "kubectl", lambda _cfg, args, **_kw: calls.append(args) or 'warning\n{"a": null}\n'
    )

    assert _trino.catalog_isolation_answers(cfg, "lakehouse_prod", "s3://prod/x") == {"a": None}
    assert _trino.catalog_data_files(cfg, ["sales_gold"]) == {"a": None}

    assert all(args[:7] == ["exec", "-n", "lakehouse", "sales-pod", "--", "python", "-c"] for args in calls)
    assert [args[8:] for args in calls] == [["lakehouse_prod", "zz_olf_e2e_probe", "s3://prod/x"], ["sales_gold"]]
