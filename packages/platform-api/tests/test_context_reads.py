"""Governed context reads: declared glossary, metrics and product context from the activated revision."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from _alerting_fakes import FakeBucket
from _declared_fakes import publish_project, replaced
from conftest import ROLE_MAPPING, Mint, bearer
from fastapi.testclient import TestClient

from openlakeforge_platform_api.app import create_app
from openlakeforge_platform_api.settings import QueryEndpointSetting, QueryGatewaySetting, Settings

OPS = "olf-ops"
TRINO = "https://trino.example.com/v1/statement"


def _headers(mint: Mint, role: str) -> dict[str, str]:
    return bearer(mint(groups=list(ROLE_MAPPING[role])))


@pytest.fixture
def bucket() -> FakeBucket:
    fake = FakeBucket()
    publish_project(fake, stage="dev")
    return fake


def _client(settings: Settings, bucket: FakeBucket, **extra: Any) -> TestClient:
    values: dict[str, Any] = {
        "stages": ("dev", "prod"),
        "ops_bucket": OPS,
        "openmetadata_url": "http://openmetadata.invalid",
        "query_endpoints": {"dev": QueryEndpointSetting(TRINO, "lakehouse_dev")},
        **extra,
    }
    return TestClient(create_app(replace(settings, **values), files_store=bucket))  # type: ignore[arg-type]


@pytest.fixture
def client(settings: Settings, bucket: FakeBucket) -> TestClient:
    return _client(settings, bucket)


@pytest.fixture
def viewer(mint: Mint) -> dict[str, str]:
    return _headers(mint, "viewer")


def _get(client: TestClient, path: str, headers: dict[str, str], **params: Any) -> Any:
    response = client.get(f"/api/v1/stages/dev/{path}", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


# --- glossary ---------------------------------------------------------------------------------------------------


def test_a_term_leads_to_its_metric_columns_and_products_with_provenance(client: TestClient, viewer: dict) -> None:
    body = _get(client, "glossary/terms/sales.NetRevenue", viewer)

    declared = body["declared"]
    term = declared["term"]
    assert declared["state"] == "ok"
    assert declared["project_revision"].startswith("sha256:") and declared["activation_revision"].startswith("sha256:")
    assert term["fqn"] == "sales.NetRevenue"
    assert term["description"]
    assert "sales_core.net_revenue" in term["metrics"]
    assert any(c["model"] == "fct_order_lines" and c["column"] == "net_amount" for c in term["columns"])
    assert term["file"] == "lakehouse_code/glossaries/sales.yml"
    assert all(c["file"].startswith("lakehouse_code/gold/") for c in term["columns"])


def test_search_matches_names_synonyms_and_descriptions_best_first(client: TestClient, viewer: dict) -> None:
    exact = _get(client, "glossary", viewer, q="netrevenue")["declared"]["terms"]
    assert exact[0]["fqn"] == "sales.NetRevenue"

    everything = _get(client, "glossary", viewer)["declared"]
    assert everything["page"]["total"] == len(_get(client, "glossary", viewer, limit=100)["declared"]["terms"])
    assert [t["fqn"] for t in everything["terms"]] == sorted(t["fqn"] for t in everything["terms"])


def test_search_pages_and_refuses_an_oversized_page(client: TestClient, viewer: dict) -> None:
    first = _get(client, "glossary", viewer, limit=1)["declared"]
    second = _get(client, "glossary", viewer, limit=1, offset=1)["declared"]

    assert len(first["terms"]) == len(second["terms"]) == 1
    assert first["terms"] != second["terms"]
    assert first["page"] == {"total": first["page"]["total"], "limit": 1, "offset": 0}
    assert client.get("/api/v1/stages/dev/glossary", headers=viewer, params={"limit": 101}).status_code == 422
    assert client.get("/api/v1/stages/dev/glossary", headers=viewer, params={"q": "x" * 201}).status_code == 422
    assert client.get("/api/v1/stages/dev/glossary", headers=viewer, params={"q": "a\x00b"}).status_code == 422


def test_an_unknown_term_is_404_not_an_empty_answer(client: TestClient, viewer: dict) -> None:
    assert client.get("/api/v1/stages/dev/glossary/terms/sales.Nope", headers=viewer).status_code == 404


# --- metrics ----------------------------------------------------------------------------------------------------


def test_a_metric_carries_its_expression_filter_ai_context_and_stage_table(client: TestClient, viewer: dict) -> None:
    metric = _get(client, "semantic/metrics/net_revenue", viewer)["declared"]["metric"]

    assert "order_status = 'fulfilled'" in metric["expression"]
    assert metric["metric_type"] == "SUM"
    assert metric["ai_context"]["instructions"].startswith("Fulfilled orders only")
    assert "net sales" in metric["ai_context"]["synonyms"]
    assert metric["source_dataset"] == "fct_order_lines"
    assert metric["source_table"] == "lakehouse_dev.sales_core_gold.fct_order_lines"
    assert metric["product"] == "sales_core" and metric["domain"] == "sales"
    assert "fct_order_lines.net_amount" in metric["references"]
    assert metric["glossary_terms"] == ["sales.NetRevenue"]
    assert metric["ossie_version"] and metric["content_hash"]
    assert metric["file"].endswith("sales.ossie.yaml")


def test_a_stage_with_no_trino_endpoint_names_no_table_rather_than_guessing(
    settings: Settings, bucket: FakeBucket, viewer: dict
) -> None:
    quiet = _client(settings, bucket, query_endpoints={})

    metric = _get(quiet, "semantic/metrics/net_revenue", viewer)["declared"]["metric"]

    assert metric["source_dataset"] == "fct_order_lines"
    assert metric["source_table"] is None


@pytest.mark.parametrize("endpoints", [{}, {"dev": QueryEndpointSetting(TRINO, "lakehouse_dev")}])
def test_a_duckdb_stage_names_the_table_as_its_query_pod_does_with_or_without_trino(
    settings: Settings, bucket: FakeBucket, viewer: dict, endpoints: dict
) -> None:
    gateway = QueryGatewaySetting("http://gateway:8080", "http://polaris:8181/api/catalog", "lakehouse_dev")
    duckdb = _client(
        settings, bucket, query_engine="duckdb", query_endpoints=endpoints, query_gateways={"dev": gateway}
    )

    metric = _get(duckdb, "semantic/metrics/net_revenue", viewer)["declared"]["metric"]

    assert metric["source_table"] == "lake.sales_core_gold.fct_order_lines"


def test_a_duckdb_stage_with_no_gateway_names_no_table(settings: Settings, bucket: FakeBucket, viewer: dict) -> None:
    quiet = _client(settings, bucket, query_engine="duckdb")

    assert _get(quiet, "semantic/metrics/net_revenue", viewer)["declared"]["metric"]["source_table"] is None


def test_metrics_list_by_product_and_page(client: TestClient, viewer: dict) -> None:
    everything = _get(client, "semantic/metrics", viewer, limit=100)["declared"]
    assert everything["page"]["total"] == len(everything["metrics"]) >= 2
    assert {m["product"] for m in everything["metrics"]} == {"sales_core", "customer_health"}

    one = _get(client, "semantic/metrics", viewer, product="sales_core", limit=1, offset=1)["declared"]
    sales_core = [m for m in everything["metrics"] if m["product"] == "sales_core"]
    assert len(one["metrics"]) == 1 and one["page"]["total"] == len(sales_core)
    assert _get(client, "semantic/metrics", viewer, product="inventory_reliability")["declared"]["metrics"] == []
    assert client.get("/api/v1/stages/dev/semantic/metrics", headers=viewer, params={"limit": 0}).status_code == 422


_SECOND_MODEL = """\
version: "0.1.1"
semantic_model:
  - name: customer_view
    datasets:
      - name: dim_account
        source: sales_core_gold.dim_account
        primary_key: [account_id]
        fields:
          - name: account_id
            expression: {dialects: [{dialect: ANSI_SQL, expression: account_id}]}
    metrics:
      - name: net_revenue
        expression:
          dialects:
            - dialect: ANSI_SQL
              expression: COUNT(dim_account.account_id)
"""


def test_a_metric_name_two_products_declare_must_be_picked_by_product(settings: Settings, viewer: dict) -> None:
    def add_model(group: dict[str, dict[str, bytes]]) -> None:
        group["descriptors"]["lakehouse_code/semantic/customer_health/view.ossie.yaml"] = _SECOND_MODEL.encode()

    both = FakeBucket()
    publish_project(both, edit=add_model)
    client = _client(settings, both)

    ambiguous = client.get("/api/v1/stages/dev/semantic/metrics/net_revenue", headers=viewer)
    picked = _get(client, "semantic/metrics/net_revenue", viewer, product="customer_health")

    assert ambiguous.status_code == 409
    assert "customer_health" in ambiguous.json()["detail"] and "sales_core" in ambiguous.json()["detail"]
    assert picked["declared"]["metric"]["product"] == "customer_health"


def test_an_unknown_metric_is_404(client: TestClient, viewer: dict) -> None:
    assert client.get("/api/v1/stages/dev/semantic/metrics/nope", headers=viewer).status_code == 404


# --- product context --------------------------------------------------------------------------------------------


def test_a_product_context_gives_columns_keys_join_paths_and_metrics(client: TestClient, viewer: dict) -> None:
    declared = _get(client, "products/sales_core/context", viewer)["declared"]

    datasets = {d["name"]: d for d in declared["datasets"]}
    facts = datasets["fct_order_lines"]
    assert facts["role"] == "Fact" and datasets["dim_account"]["role"] == "Dimension"
    assert facts["table"] == "lakehouse_dev.sales_core_gold.fct_order_lines"
    assert facts["primary_key"]
    net_amount = next(c for c in facts["columns"] if c["name"] == "net_amount")
    assert net_amount["description"] and net_amount["glossary_terms"] == ["sales.NetRevenue"]
    paths = {(j["from_dataset"], j["to_dataset"]) for j in declared["join_paths"]}
    assert paths >= {
        ("fct_order_lines", "dim_account"),
        ("fct_order_lines", "dim_channel"),
        ("fct_order_lines", "dim_product"),
        ("fct_order_lines", "dim_promotion"),
    }
    assert all(
        j["cardinality"] == "many_to_one" and j["backed_by"] == "dbt relationships test" for j in declared["join_paths"]
    )
    assert {m["name"] for m in declared["metrics"]} >= {"net_revenue", "gross_revenue"}
    assert declared["tier"] == "Tier1" and declared["domain"] == "sales"
    # Inherited from the domain: sales_core declares no owner of its own.
    assert declared["owner"] == {"type": "team", "ref": "sales-analytics"}
    assert declared["sla"] == {
        "tier": "SILVER",
        "maximum_age": "PT26H",
        "ready_by": None,
        "timezone": None,
        "schedule": None,
        "grace_period": None,
        "minimum_quality_score": None,
    }
    fuller = _get(client, "products/order_revenue/context", viewer)["declared"]["sla"]
    assert fuller["tier"] == "GOLD" and fuller["maximum_age"] == "PT27H"
    assert fuller["ready_by"] == "06:00" and fuller["timezone"] == "Europe/Paris"
    assert fuller["schedule"] == "0 2 * * *" and fuller["grace_period"] == "PT3H"


def test_a_product_without_an_ossie_model_still_answers_from_dbt(client: TestClient, viewer: dict) -> None:
    declared = _get(client, "products/inventory_reliability/context", viewer)["declared"]

    assert declared["state"] == "ok"
    assert declared["join_paths"] == [] and declared["metrics"] == []
    assert declared["datasets"]
    assert declared["sla"] is None


_ALIAS_MODEL = """\
version: "0.1.1"
semantic_model:
  - name: channel_alias
    datasets:
      - name: fct_order_lines
        source: sales_core_gold.fct_order_lines
        primary_key: [line_id]
        fields:
          - name: line_id
            expression: {dialects: [{dialect: ANSI_SQL, expression: line_id}]}
          - name: channel_id
            expression: {dialects: [{dialect: ANSI_SQL, expression: channel_id}]}
      - name: dim_account
        source: sales_core_gold.dim_channel
        primary_key: [channel_id]
        fields:
          - name: channel_id
            expression: {dialects: [{dialect: ANSI_SQL, expression: channel_id}]}
    relationships:
      - name: lines_to_channel_alias
        from: fct_order_lines
        to: dim_account
        from_columns: [channel_id]
        to_columns: [channel_id]
"""


def test_a_dataset_alias_reused_by_another_model_does_not_redirect_a_join_path(
    settings: Settings, viewer: dict
) -> None:
    def add_model(group: dict[str, dict[str, bytes]]) -> None:
        group["descriptors"]["lakehouse_code/semantic/sales_core/alias.ossie.yaml"] = _ALIAS_MODEL.encode()

    bucket = FakeBucket()
    publish_project(bucket, edit=add_model)

    declared = _get(_client(settings, bucket), "products/sales_core/context", viewer)["declared"]

    assert declared["semantic_diagnostics"] == []
    ends = {j["name"]: j["to_dataset"] for j in declared["join_paths"]}
    assert ends["order_lines_to_account"] == "dim_account"
    assert ends["lines_to_channel_alias"] == "dim_channel"


def test_access_set_in_dbt_project_yml_lets_another_product_read_a_model(settings: Settings, viewer: dict) -> None:
    def move_access(group: dict[str, dict[str, bytes]]) -> None:
        schema = next(k for k in group["dbt"] if k.endswith("sales_core/schema.yml"))
        group["dbt"][schema] = group["dbt"][schema].replace(b"    access: public\n", b"")
        project = next(k for k in group["dbt"] if k.endswith("gold/dbt_project.yml"))
        group["dbt"][project] = group["dbt"][project].replace(
            b"    sales_core:\n      +group: sales_core",
            b"    sales_core:\n      +group: sales_core\n      +access: public",
        )
        group["descriptors"]["lakehouse_code/semantic/customer_health/view.ossie.yaml"] = _SECOND_MODEL.encode()

    bucket = FakeBucket()
    publish_project(bucket, edit=move_access)

    declared = _get(_client(settings, bucket), "products/customer_health/context", viewer)["declared"]

    # customer_health's model reads sales_core's dim_account, which only the project file makes public.
    assert declared["semantic_diagnostics"] == []
    assert [m["name"] for m in declared["metrics"]] == ["arr_at_risk", "net_promoter_score", "net_revenue"]
    assert [d["producer"] for d in declared["consumes_from"]] == ["sales_core"]


def test_a_pod_with_no_writable_scratch_directory_says_so_instead_of_failing(
    client: TestClient, viewer: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("No usable temporary directory found")

    monkeypatch.setattr("tempfile.TemporaryDirectory", refuse)

    body = _get(client, "glossary", viewer)

    assert body["declared"]["state"] == "unknown"
    assert "scratch space" in body["declared"]["reason"]


def test_an_unknown_product_is_404(client: TestClient, viewer: dict) -> None:
    assert client.get("/api/v1/stages/dev/products/nope/context", headers=viewer).status_code == 404


def test_a_dropped_join_path_is_explained_not_silently_missing(settings: Settings, viewer: dict) -> None:
    broken = FakeBucket()
    publish_project(
        broken,
        edit=replaced("dbt", "sales_core/schema.yml", "- relationships:", "- not_a_relationships:"),
    )

    declared = _get(_client(settings, broken), "products/sales_core/context", viewer)["declared"]

    assert declared["state"] == "ok"
    assert declared["join_paths"] == []
    assert any("relationship" in line for line in declared["semantic_diagnostics"])


# --- states ------------------------------------------------------------------------------------------------------


def test_slim_serves_declared_context_and_says_the_rest_is_unavailable(
    settings: Settings, bucket: FakeBucket, viewer: dict
) -> None:
    slim = _client(settings, bucket, openmetadata_url=None)

    body = _get(slim, "semantic/metrics/net_revenue", viewer)

    assert body["declared"]["state"] == "ok" and body["declared"]["metric"]
    assert body["published"]["state"] == "capability_unavailable"
    assert body["observed"]["state"] == "capability_unavailable"
    assert body["published"]["reason"]


def test_a_stage_with_no_activation_says_so_instead_of_answering_empty(client: TestClient, mint: Mint) -> None:
    admin = _headers(mint, "platform-admin")

    body = client.get("/api/v1/stages/prod/glossary", headers=admin).json()

    assert body["declared"]["state"] == "unknown"
    assert "no project revision is active" in body["declared"]["reason"]
    assert body["declared"]["terms"] == [] and body["declared"]["page"] is None


def test_an_unreachable_store_is_unknown_with_no_internal_names(
    client: TestClient, bucket: FakeBucket, viewer: dict
) -> None:
    bucket.down = True

    body = _get(client, "glossary", viewer)

    assert body["declared"]["state"] == "unknown"
    assert "unreachable" in body["declared"]["reason"]
    assert OPS not in body["declared"]["reason"] and "activations/" not in body["declared"]["reason"]


def test_a_file_that_no_longer_matches_the_sidecar_is_refused(
    client: TestClient, bucket: FakeBucket, viewer: dict
) -> None:
    key = next(k for k in bucket.objects if k.endswith("glossaries/sales.yml"))
    bucket.objects[key] = b"tampered: true\n"

    body = _get(client, "glossary", viewer)

    assert body["declared"]["state"] == "unknown"
    assert "does not match the digest" in body["declared"]["reason"]
    assert body["declared"]["terms"] == []


def test_a_new_activation_is_served_from_its_own_content(client: TestClient, bucket: FakeBucket, viewer: dict) -> None:
    before = _get(client, "glossary/terms/sales.NetRevenue", viewer)["declared"]
    publish_project(bucket, seed="b", edit=replaced("descriptors", "glossaries/sales.yml", "NetRevenue", "NetRevenue"))
    unchanged = _get(client, "glossary/terms/sales.NetRevenue", viewer)["declared"]
    publish_project(
        bucket,
        seed="c",
        edit=replaced("descriptors", "semantic/sales_core/sales.ossie.yaml", "Fulfilled orders only", "Shipped only"),
    )

    after = _get(client, "semantic/metrics/net_revenue", viewer)["declared"]

    assert before["activation_revision"] != unchanged["activation_revision"] != after["activation_revision"]
    assert after["metric"]["ai_context"]["instructions"].startswith("Shipped only")


# --- scope ------------------------------------------------------------------------------------------------------


def test_a_viewer_is_held_to_dev_and_an_analyst_reads_every_stage(
    settings: Settings, bucket: FakeBucket, mint: Mint
) -> None:
    publish_project(bucket, stage="prod")
    client = _client(settings, bucket)
    routes = (
        "glossary",
        "glossary/terms/sales.NetRevenue",
        "semantic/metrics",
        "semantic/metrics/net_revenue",
        "products/sales_core/context",
    )

    for route in routes:
        denied = client.get(f"/api/v1/stages/prod/{route}", headers=_headers(mint, "viewer"))
        assert denied.status_code == 403, route
        assert "only on stages: dev" in denied.json()["detail"]
        assert client.get(f"/api/v1/stages/prod/{route}", headers=_headers(mint, "analyst")).status_code == 200, route
        assert client.get(f"/api/v1/stages/dev/{route}", headers=_headers(mint, "viewer")).status_code == 200, route


def test_a_stage_the_deployment_does_not_enable_is_404_and_no_token_is_401(client: TestClient, viewer: dict) -> None:
    assert client.get("/api/v1/stages/uat/glossary", headers=viewer).status_code == 404
    assert client.get("/api/v1/stages/dev/glossary").status_code == 401


def test_each_stage_is_served_from_its_own_activation(settings: Settings, mint: Mint) -> None:
    both = FakeBucket()
    publish_project(both, stage="dev", seed="a")
    publish_project(
        both,
        stage="prod",
        seed="b",
        edit=replaced("descriptors", "semantic/sales_core/sales.ossie.yaml", "Fulfilled orders only", "Prod wording"),
    )
    client = _client(settings, both)
    admin = _headers(mint, "platform-admin")

    dev = client.get("/api/v1/stages/dev/semantic/metrics/net_revenue", headers=admin).json()["declared"]
    prod = client.get("/api/v1/stages/prod/semantic/metrics/net_revenue", headers=admin).json()["declared"]

    assert dev["metric"]["ai_context"]["instructions"].startswith("Fulfilled orders only")
    assert prod["metric"]["ai_context"]["instructions"].startswith("Prod wording")
    assert dev["project_revision"] != prod["project_revision"]


# --- content ----------------------------------------------------------------------------------------------------


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for child in value.values() for key in _keys(child)}
    if isinstance(value, list):
        return {key for child in value for key in _keys(child)}
    return set()


def test_no_response_has_a_field_for_rows_or_sample_values(client: TestClient, viewer: dict) -> None:
    routes = (
        "glossary",
        "glossary/terms/sales.NetRevenue",
        "semantic/metrics",
        "semantic/metrics/net_revenue",
        "products/sales_core/context",
    )

    keys = set().union(*(_keys(_get(client, route, viewer)) for route in routes))

    assert not keys & {"rows", "row", "data", "sample", "samples", "sample_values", "values", "examples_rows"}
    assert not any("secret" in key or "token" in key or "password" in key for key in keys)


def test_a_wide_product_is_truncated_not_unbounded(
    settings: Settings, viewer: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openlakeforge_platform_api import context_reads

    monkeypatch.setattr(context_reads, "MAX_DATASETS", 2)
    monkeypatch.setattr(context_reads, "MAX_COLUMNS", 1)
    bucket = FakeBucket()
    publish_project(bucket)

    declared = _get(_client(settings, bucket), "products/sales_core/context", viewer)["declared"]

    assert len(declared["datasets"]) == 2 and declared["datasets_truncated"] is True
    assert all(len(d["columns"]) <= 1 for d in declared["datasets"])
    assert any(d["columns_truncated"] for d in declared["datasets"])
