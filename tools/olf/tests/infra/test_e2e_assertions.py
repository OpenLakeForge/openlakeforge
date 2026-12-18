from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import write_dashboard_fixture, write_two_product_fixture
from openlakeforge_core import load_lakehouse_inventory
from openlakeforge_services.openmetadata import OpenMetadataClient, OpenMetadataError

from olf.infra.e2e import _assertions, _health
from olf.infra.e2e._shell import E2EConfig, E2EError


def test_openmetadata_data_product_candidates_try_short_and_domain_names() -> None:
    seen: list[str] = []

    def request(method: str, path: str, **_kwargs) -> dict[str, Any]:
        seen.append(path)
        if path.endswith("/sales.sales_order_revenue"):
            return {}
        raise OpenMetadataError(f"{method} {path} failed with HTTP 404: not found")

    client = OpenMetadataClient("http://openmetadata")
    client.request = request

    assert _assertions._first_existing_data_product(client, ("sales_order_revenue", "sales.sales_order_revenue")) == (
        "sales.sales_order_revenue"
    )
    assert seen == [
        "/api/v1/dataProducts/name/sales_order_revenue",
        "/api/v1/dataProducts/name/sales.sales_order_revenue",
    ]


def test_two_product_fixture_repo_drives_exactly_its_own_jobs_dashboards_and_marts(tmp_path: Path) -> None:
    """A descriptor change alone must move e2e's discovered work."""
    write_two_product_fixture(
        tmp_path,
        dashboards=(
            ("widgets_alpha_overview", "widgets_alpha"),
            ("widgets_beta_main", "widgets_beta"),
            ("widgets_beta_detail", "widgets_beta"),
        ),
    )
    inventory = load_lakehouse_inventory(tmp_path)
    fixture_cfg = E2EConfig(
        env="local",
        suite="full",
        namespace="lakehouse",
        kube_context="kind-openlakeforge-local",
        repo_root=tmp_path,
        distribution_root=tmp_path,
        foundation_terraform_dir=tmp_path / "foundation",
        contract_terraform_dir=tmp_path / "contract",
        inventory=inventory,
    )

    assert fixture_cfg.inventory.job_names == ("widgets_alpha_pipeline", "widgets_beta_pipeline")

    # Dashboard identity comes from the exported Superset YAML, not the
    # descriptor's name — a title/slug that doesn't match that convention,
    # and a product with two dashboards, must both work.
    overview = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "widgets_alpha_overview")
    beta_main = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "widgets_beta_main")
    beta_detail = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "widgets_beta_detail")
    write_dashboard_fixture(
        tmp_path,
        overview.report_source_dir,
        "Overview_1.yaml",
        slug="widgets-alpha-overview",
        title="Widgets Alpha Overview Board",
    )
    write_dashboard_fixture(
        tmp_path, beta_main.report_source_dir, "Beta_Main_1.yaml", slug="widgets-beta-main", title="Widgets Beta"
    )
    write_dashboard_fixture(
        tmp_path, beta_detail.report_source_dir, "Beta_Detail_1.yaml", slug="widgets-beta-detail", title="Beta Detail"
    )

    expected = _assertions.discovered_dashboards(fixture_cfg)

    assert expected == {
        "widgets-alpha-overview": "Widgets Alpha Overview Board",
        "widgets-beta-main": "Widgets Beta",
        "widgets-beta-detail": "Beta Detail",
    }
    _assertions.assert_superset_dashboards(
        [
            {"slug": "widgets-alpha-overview", "dashboard_title": "Widgets Alpha Overview Board"},
            {"slug": "widgets-beta-main", "dashboard_title": "Widgets Beta"},
            {"slug": "widgets-beta-detail", "dashboard_title": "Beta Detail"},
        ],
        expected,
    )
    # Pipeline Job attempts are assessed by the launch-and-poll assertion, not
    # by the initial platform readiness check. Historical failed attempts must
    # not prevent a later suite from starting.
    assert (
        _health.classify_pod_health(
            {
                "items": [
                    {
                        "metadata": {
                            "name": "widgets-alpha-run-pod",
                            "ownerReferences": [{"kind": "Job", "name": "widgets_alpha_pipeline-run"}],
                        },
                        "status": {"phase": "Failed"},
                    }
                ]
            }
        )
        == []
    )


def test_discovered_dashboards_rejects_a_product_with_no_dashboard_export(tmp_path: Path) -> None:
    """A missing dashboard export must fail loudly, not pass by contributing nothing."""
    write_two_product_fixture(
        tmp_path,
        dashboards=(
            ("widgets_alpha_overview", "widgets_alpha"),
            ("widgets_beta_overview", "widgets_beta"),
        ),
    )
    inventory = load_lakehouse_inventory(tmp_path)
    fixture_cfg = E2EConfig(
        env="local",
        suite="full",
        namespace="lakehouse",
        kube_context="kind-openlakeforge-local",
        repo_root=tmp_path,
        distribution_root=tmp_path,
        foundation_terraform_dir=tmp_path / "foundation",
        contract_terraform_dir=tmp_path / "contract",
        inventory=inventory,
    )
    # Only the alpha dashboard exports; the beta bundle exists but exports none.
    overview = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "widgets_alpha_overview")
    write_dashboard_fixture(
        tmp_path,
        overview.report_source_dir,
        "Overview_1.yaml",
        slug="widgets-alpha-overview",
        title="Widgets Alpha Overview Board",
    )

    with pytest.raises(E2EError, match="exports no Superset dashboards"):
        _assertions.discovered_dashboards(fixture_cfg)


def test_discovered_dashboards_accepts_yml_suffixed_exports(tmp_path: Path) -> None:
    """reports.build_report_bundle packages both .yaml and .yml — discovery must match."""
    write_two_product_fixture(
        tmp_path,
        dashboards=(
            ("widgets_alpha_overview", "widgets_alpha"),
            ("widgets_beta_main", "widgets_beta"),
        ),
    )
    inventory = load_lakehouse_inventory(tmp_path)
    fixture_cfg = E2EConfig(
        env="local",
        suite="full",
        namespace="lakehouse",
        kube_context="kind-openlakeforge-local",
        repo_root=tmp_path,
        distribution_root=tmp_path,
        foundation_terraform_dir=tmp_path / "foundation",
        contract_terraform_dir=tmp_path / "contract",
        inventory=inventory,
    )
    overview = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "widgets_alpha_overview")
    beta_main = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "widgets_beta_main")
    write_dashboard_fixture(
        tmp_path,
        overview.report_source_dir,
        "Overview_1.yaml",
        slug="widgets-alpha-overview",
        title="Widgets Alpha Overview Board",
    )
    write_dashboard_fixture(
        tmp_path, beta_main.report_source_dir, "Beta_Main_1.yml", slug="widgets-beta-main", title="Widgets Beta"
    )

    assert _assertions.discovered_dashboards(fixture_cfg) == {
        "widgets-alpha-overview": "Widgets Alpha Overview Board",
        "widgets-beta-main": "Widgets Beta",
    }


def test_discovered_dashboards_checks_every_dashboard_declared_for_a_product(tmp_path: Path) -> None:
    """Two dashboards on one product must both be checked, not just the first found."""
    lakehouse_dir = tmp_path / "lakehouse_code"
    source_dir = lakehouse_dir / "bronze" / "crm"
    source_dir.mkdir(parents=True)
    (source_dir / "source.yaml").write_text(
        """apiVersion: openlakeforge.io/v1beta1
kind: Source
name: crm
displayName: CRM
description: CRM source.
status: planned
resources:
  - name: orders
""",
        encoding="utf-8",
    )
    (lakehouse_dir / "governance.yml").write_text(
        """\
apiVersion: openlakeforge.io/v1beta2
kind: Governance
domains:
  - name: sales
    displayName: Sales
    description: Sales domain.
    products:
      - id: orders
        displayName: Orders
        description: Orders product.
""",
        encoding="utf-8",
    )
    for name in ("orders_overview", "orders_detail"):
        bundle = lakehouse_dir / "dashboards" / "superset" / name
        bundle.mkdir(parents=True)
        (bundle / "metadata.yaml").write_text("type: assets\n", encoding="utf-8")
    inventory = load_lakehouse_inventory(tmp_path)
    fixture_cfg = E2EConfig(
        env="local",
        suite="full",
        namespace="lakehouse",
        kube_context="kind-openlakeforge-local",
        repo_root=tmp_path,
        distribution_root=tmp_path,
        foundation_terraform_dir=tmp_path / "foundation",
        contract_terraform_dir=tmp_path / "contract",
        inventory=inventory,
    )
    overview = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "orders_overview")
    detail = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "orders_detail")
    write_dashboard_fixture(
        tmp_path, overview.report_source_dir, "Overview_1.yaml", slug="orders-overview", title="Orders Overview"
    )

    # Only orders_overview exports a dashboard; orders_detail has none yet.
    with pytest.raises(E2EError, match="exports no Superset dashboards"):
        _assertions.discovered_dashboards(fixture_cfg)

    write_dashboard_fixture(
        tmp_path, detail.report_source_dir, "Detail_1.yaml", slug="orders-detail", title="Orders Detail"
    )

    assert _assertions.discovered_dashboards(fixture_cfg) == {
        "orders-overview": "Orders Overview",
        "orders-detail": "Orders Detail",
    }


def test_discovered_dashboards_skips_a_canonical_product_with_no_declared_dashboard(tmp_path: Path) -> None:
    """A product with no dashboard bundle is valid and must not be checked."""
    lakehouse_dir = tmp_path / "lakehouse_code"
    source_dir = lakehouse_dir / "bronze" / "crm"
    source_dir.mkdir(parents=True)
    (source_dir / "source.yaml").write_text(
        """apiVersion: openlakeforge.io/v1beta1
kind: Source
name: crm
displayName: CRM
description: CRM source.
status: planned
resources:
  - name: orders
""",
        encoding="utf-8",
    )
    (lakehouse_dir / "governance.yml").write_text(
        """\
apiVersion: openlakeforge.io/v1beta2
kind: Governance
domains:
  - name: sales
    displayName: Sales
    description: Sales domain.
    products:
      - id: orders
        displayName: Orders
        description: Orders product.
      - id: internal_only
        displayName: Internal Only
        description: Product with no dashboard.
""",
        encoding="utf-8",
    )
    for name in ("orders_overview",):
        bundle = lakehouse_dir / "dashboards" / "superset" / name
        bundle.mkdir(parents=True)
        (bundle / "metadata.yaml").write_text("type: assets\n", encoding="utf-8")
    inventory = load_lakehouse_inventory(tmp_path)
    fixture_cfg = E2EConfig(
        env="local",
        suite="full",
        namespace="lakehouse",
        kube_context="kind-openlakeforge-local",
        repo_root=tmp_path,
        distribution_root=tmp_path,
        foundation_terraform_dir=tmp_path / "foundation",
        contract_terraform_dir=tmp_path / "contract",
        inventory=inventory,
    )
    overview = next(dashboard for dashboard in inventory.dashboards if dashboard.name == "orders_overview")
    write_dashboard_fixture(
        tmp_path, overview.report_source_dir, "Overview_1.yaml", slug="orders-overview", title="Orders Overview"
    )

    # internal_only has no dashboard entry at all -- must not raise.
    assert _assertions.discovered_dashboards(fixture_cfg) == {
        "orders-overview": "Orders Overview",
    }


def _registered(*paths: str) -> OpenMetadataClient:
    """An OpenMetadata that answers 200 for `paths` and 404 for anything else."""
    client = OpenMetadataClient("http://openmetadata")

    def request(method: str, path: str, *, ok_statuses: tuple[int, ...] = (200,), **_kwargs) -> dict[str, Any]:
        status = 200 if path in paths else 404
        if status not in ok_statuses:
            raise OpenMetadataError(f"{method} {path} failed with HTTP {status}")
        return {}

    client.request = request  # type: ignore[method-assign]
    return client


_PROD_ROOTS = (
    "/api/v1/databases/name/polaris.lakehouse_prod",
    "/api/v1/services/pipelineServices/name/dagster_prod",
    "/api/v1/services/dashboardServices/name/superset_prod",
)
_PROD_CONTRACT = {
    "orchestration": {"pipeline_service_name": "dagster_prod"},
    "reporting": {"dashboard_service_name": "superset_prod"},
}


def test_stage_roots_accept_a_stage_registered_under_its_own_names() -> None:
    _assertions.assert_openmetadata_stage_roots(
        _registered(*_PROD_ROOTS), stage="prod", stage_contract=_PROD_CONTRACT, database_fqn="polaris.lakehouse_prod"
    )


@pytest.mark.parametrize("missing", _PROD_ROOTS)
def test_stage_roots_reject_a_missing_root(missing: str) -> None:
    client = _registered(*(path for path in _PROD_ROOTS if path != missing))

    with pytest.raises(E2EError, match="missing stage prod's"):
        _assertions.assert_openmetadata_stage_roots(
            client, stage="prod", stage_contract=_PROD_CONTRACT, database_fqn="polaris.lakehouse_prod"
        )


def test_stage_roots_need_no_dashboard_service_without_analytics() -> None:
    _assertions.assert_openmetadata_stage_roots(
        _registered(*_PROD_ROOTS[:2]),
        stage="prod",
        stage_contract={"orchestration": _PROD_CONTRACT["orchestration"]},
        database_fqn="polaris.lakehouse_prod",
    )


def test_stage_roots_reject_a_dashboard_service_left_after_analytics_is_off() -> None:
    with pytest.raises(E2EError, match="should not be registered still is .*superset_prod"):
        _assertions.assert_openmetadata_stage_roots(
            _registered(*_PROD_ROOTS),
            stage="prod",
            stage_contract={"orchestration": _PROD_CONTRACT["orchestration"]},
            database_fqn="polaris.lakehouse_prod",
        )


def test_openmetadata_check_skips_stage_roots_for_a_v2_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A pre-stage (v2) contract has no stage index; its asset checks still run."""
    from contextlib import contextmanager
    from dataclasses import replace

    from conftest import e2e_cfg

    @contextmanager
    def _port_forward(*_args, **_kwargs):
        yield 18585

    def _secret_value(name: str, *_args: object, **_kwargs: object) -> str:
        if name != "openmetadata-admin":  # no automation bot: basic login
            raise _assertions.k8s.KubectlError("not found")
        return "generated"

    checked: list[str] = []
    monkeypatch.setattr(_assertions.k8s, "secret_value", _secret_value)
    monkeypatch.setattr(_assertions.k8s, "port_forward", _port_forward)
    monkeypatch.setattr(_assertions.k8s, "http_wait", lambda *_a, **_k: True)
    monkeypatch.setattr(_assertions.OpenMetadataClient, "login", lambda *_a: checked.append("login"))
    monkeypatch.setattr(_assertions, "assert_openmetadata_assets", lambda *_a: checked.append("assets"))
    monkeypatch.setattr(_assertions, "load_provider_contracts_or_raise", lambda _cfg: {"version": 2})
    monkeypatch.setattr(
        _assertions, "assert_openmetadata_stage_roots", lambda *_a, **_k: pytest.fail("v2 has no stage roots")
    )

    _assertions.check_openmetadata_assets(replace(e2e_cfg(tmp_path), openmetadata_local_port=18585))

    assert checked == ["login", "assets"]


@pytest.mark.parametrize(("engine", "lineage_checked"), [("trino", True), ("spark", False)])
def test_openmetadata_check_skips_gold_lineage_only_on_spark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, engine: str, lineage_checked: bool
) -> None:
    """Gold on Spark runs plain dbt, which emits no OpenLineage events, so its lineage cannot be asserted."""
    from dataclasses import replace
    from types import SimpleNamespace

    from conftest import e2e_cfg

    from olf.common.profile import ComputeEngine

    @contextmanager
    def client(_cfg: E2EConfig) -> Iterator[tuple[object, str | None]]:
        yield object(), "bot"

    checked: list[str] = []
    monkeypatch.setattr(_assertions, "openmetadata_client", client)
    monkeypatch.setattr(_assertions, "assert_openmetadata_assets", lambda *_a: None)
    monkeypatch.setattr(_assertions, "load_provider_contracts_or_raise", lambda _cfg: {"stages": {"dev": {}}})
    monkeypatch.setattr(_assertions, "stage_catalog_name", lambda _cfg: "lakehouse_dev")
    monkeypatch.setattr(_assertions, "assert_openmetadata_stage_roots", lambda *_a, **_k: None)
    monkeypatch.setattr(_assertions, "product_gold_tables", lambda *_a: ["order_revenue_gold.mart_order_revenue"])
    monkeypatch.setattr(_assertions, "_project", lambda _cfg: SimpleNamespace(code_root=tmp_path))
    monkeypatch.setattr(_assertions, "assert_openmetadata_product_graph", lambda *_a, **_k: checked.append("graph"))
    monkeypatch.setattr(_assertions, "assert_openmetadata_stage_lineage", lambda *_a, **_k: checked.append("lineage"))
    deployment = SimpleNamespace(topology=SimpleNamespace(compute_engine=ComputeEngine(engine)))

    _assertions.check_openmetadata_assets(replace(e2e_cfg(tmp_path), deployment=deployment))

    assert checked == (["graph", "lineage"] if lineage_checked else ["graph"])


def _drift_cfg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, items: list, seen: list, token: str | None = "bot"
) -> E2EConfig:
    @contextmanager
    def client(_cfg: E2EConfig) -> Iterator[tuple[object, str | None]]:
        yield object(), token

    def drift_report(_environ: object, _client: object, **login: object) -> list:
        seen.append(login)
        return items

    monkeypatch.setattr(_assertions, "openmetadata_client", client)
    monkeypatch.setattr(_assertions, "admin_password", lambda *_a, **_k: "admin-secret")
    monkeypatch.setattr("olf.infra.openmetadata._drift.drift_report", drift_report)
    from conftest import e2e_cfg

    return e2e_cfg(tmp_path)


def test_drift_check_passes_when_openmetadata_matches_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _assertions.check_openmetadata_drift(_drift_cfg(tmp_path, monkeypatch, [], []))


def test_drift_check_logs_in_as_the_admin_when_the_client_has_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list = []

    cfg = _drift_cfg(tmp_path, monkeypatch, [], seen, token=None)

    _assertions.check_openmetadata_drift(cfg)

    project = seen[0].pop("project")
    assert project.root == cfg.repo_root  # the project this run deploys, not whatever the environment names
    assert seen == [{"admin_email": "admin@open-metadata.org", "admin_password": "admin-secret"}]


def test_drift_check_names_each_difference_after_a_deploy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openlakeforge_services.drift import DriftItem

    cfg = _drift_cfg(tmp_path, monkeypatch, [DriftItem("stale", "table", "polaris.lakehouse_dev.x.y", "dev")], [])

    with pytest.raises(E2EError, match="stale +dev +table polaris.lakehouse_dev.x.y"):
        _assertions.check_openmetadata_drift(cfg)


def test_stage_roots_reject_a_leftover_unqualified_service() -> None:
    client = _registered(*_PROD_ROOTS, "/api/v1/services/pipelineServices/name/dagster")

    with pytest.raises(E2EError, match="service that should not be registered still is"):
        _assertions.assert_openmetadata_stage_roots(
            client, stage="prod", stage_contract=_PROD_CONTRACT, database_fqn="polaris.lakehouse_prod"
        )


def _lineage(nodes: tuple[str, ...], *, upstream: bool) -> OpenMetadataClient:
    """An OpenMetadata whose every table lineage holds `nodes`."""
    client = OpenMetadataClient("http://openmetadata")

    def request(_method: str, _path: str, **_kwargs) -> dict[str, Any]:
        return {
            "nodes": [{"fullyQualifiedName": fqn} for fqn in nodes],
            "upstreamEdges": [{"fromEntity": "a", "toEntity": "b"}] if upstream else [],
        }

    client.request = request  # type: ignore[method-assign]
    return client


def test_stage_lineage_accepts_edges_inside_the_stage_database() -> None:
    client = _lineage(("polaris.lakehouse_prod.sales_silver.orders", "s3_storage.bronze"), upstream=True)

    _assertions.assert_openmetadata_stage_lineage(
        client, stage="prod", database_fqn="polaris.lakehouse_prod", tables=["sales_gold.revenue"]
    )


def test_stage_lineage_rejects_an_edge_into_another_stage() -> None:
    client = _lineage(("polaris.lakehouse_dev.sales_silver.orders",), upstream=True)

    with pytest.raises(E2EError, match="another stage's tables"):
        _assertions.assert_openmetadata_stage_lineage(
            client, stage="prod", database_fqn="polaris.lakehouse_prod", tables=["sales_gold.revenue"]
        )


def test_stage_lineage_requires_upstream_edges() -> None:
    with pytest.raises(E2EError, match="no upstream lineage"):
        _assertions.assert_openmetadata_stage_lineage(
            _lineage((), upstream=False), stage="prod", database_fqn="polaris.lakehouse_prod", tables=["g.t"]
        )


def test_a_gold_model_that_reads_no_table_is_not_required_to_have_lineage(tmp_path: Path) -> None:
    models = tmp_path / "gold" / "models" / "sales_core"
    models.mkdir(parents=True)
    (models / "dim_date.sql").write_text(
        "select d from unnest(sequence(date '2024-02-01', date '2024-02-02')) as t (d)\n"
    )
    (models / "fct_order_lines.sql").write_text("select * from {{ source('sales', 'order_lines') }}\n")
    (models / "dim_account.sql").write_text("select * from {{ ref ( 'stg_accounts' ) }}\n")

    assert _assertions.gold_models_without_inputs(tmp_path / "gold") == {"dim_date"}
    assert _assertions.gold_models_without_inputs(tmp_path / "missing") == set()


def test_the_lineage_log_keeps_openlineage_requests_and_resolver_warnings(monkeypatch, tmp_path: Path) -> None:
    log_text = "\n".join(
        [
            '10.0.0.1 - - "GET /api/v1/system/health HTTP/1.1" 200 2',
            '10.0.0.9 - - "POST /api/v1/openlineage/lineage HTTP/1.1" 200 180',
            "WARN [OpenLineageMapper] Could not resolve output dataset: trino://trino:8443.lakehouse_dev.g.t",
            '127.0.0.1 - - "GET /api/v1/lineage/table/name/polaris.lakehouse_dev.g.t?upstreamDepth=3 HTTP/1.1" 200 243',
        ]
    )
    calls: list[list[str]] = []

    def kubectl(_cfg: Any, args: list[str], **_kwargs: Any) -> str:
        calls.append(args)
        return log_text

    monkeypatch.setattr(_assertions, "kubectl", kubectl)
    cfg = E2EConfig(
        env="local",
        suite="full",
        namespace="lakehouse",
        kube_context="kind-openlakeforge-local",
        repo_root=tmp_path,
        distribution_root=tmp_path,
        foundation_terraform_dir=tmp_path / "foundation",
        contract_terraform_dir=tmp_path / "contract",
        inventory=None,  # type: ignore[arg-type]
    )

    lines = _assertions.openmetadata_lineage_log(cfg).splitlines()

    assert calls == [["logs", "-n", cfg.platform_namespace, "deploy/openmetadata"]]
    assert lines == log_text.splitlines()[1:3]
