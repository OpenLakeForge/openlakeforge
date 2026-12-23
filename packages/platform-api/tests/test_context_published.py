"""The `published` section of the governed-context reads against a loopback OpenMetadata that records its writes."""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import test_context_reads
from _alerting_fakes import FakeBucket
from _dagster_fakes import UNREACHABLE, _Handler, _Server
from conftest import ROLE_MAPPING, Mint, bearer
from fastapi.testclient import TestClient
from test_context_reads import _client, _get

from openlakeforge_platform_api.settings import Settings, SettingsError

bucket = test_context_reads.bucket
viewer = test_context_reads.viewer

HASH = "0123456789abcdef"
METRIC: dict[str, Any] = {
    "id": "m-1",
    "name": "net_revenue_dev",
    "fullyQualifiedName": "net_revenue_dev",
    "updatedAt": 1_764_000_000_000,
    "metricType": "SUM",
    # As OpenMetadata 1.13.6 returns it: the quotes are HTML-escaped.
    "metricExpression": {
        "language": "SQL",
        "code": "SUM(CASE WHEN order_status = &#x27;fulfilled&#x27; THEN net_amount END)",
    },
    "owners": [{"type": "team", "name": "finance"}],
    "tags": [
        {"tagFQN": "sales.NetRevenue", "source": "Glossary"},
        {"tagFQN": "PII.None", "source": "Classification"},
    ],
    "domains": [{"fullyQualifiedName": "sales"}],
    "dataProducts": [{"fullyQualifiedName": "sales_core"}],
    "extension": {
        "olfOssieVersion": "0.1.1",
        "olfSourceFile": "semantic/sales_core/sales.ossie.yaml",
        "olfContentHash": HASH,
    },
}
TERM = {
    "fullyQualifiedName": "sales.NetRevenue",
    "displayName": "Net revenue",
    "description": "Revenue after discounts.",
    "synonyms": ["net sales"],
    "entityStatus": "Approved",
    "updatedAt": 1_764_000_100_000,
    "owners": [{"type": "team", "name": "finance"}],
    "reviewers": [{"type": "user", "name": "ada"}],
    "relatedTerms": [{"term": {"fullyQualifiedName": "sales.GrossRevenue"}, "relationType": "relatedTo"}],
}
PRODUCT = {
    "name": "sales_core",
    "fullyQualifiedName": "sales_core",
    "updatedAt": 1_764_000_200_000,
    "domains": [{"fullyQualifiedName": "sales"}],
    "owners": [{"type": "team", "name": "finance"}],
}
TABLE = {
    "name": "fct_order_lines",
    "fullyQualifiedName": "polaris.lakehouse_dev.sales_core_gold.fct_order_lines",
    "updatedAt": 1_764_000_300_000,
    "tableConstraints": [
        {"constraintType": "PRIMARY_KEY", "columns": ["line_id"]},
        {
            "constraintType": "FOREIGN_KEY",
            "columns": ["account_id"],
            "referredColumns": ["polaris.lakehouse_dev.sales_core_gold.dim_account.account_id"],
            "relationshipType": "MANY_TO_ONE",
        },
    ],
    "columns": [{"name": "net_amount", "description": "Amount after discounts."}, {"name": "line_id"}],
}
DATABASE = "polaris.lakehouse_dev"
SCHEMA = f"{DATABASE}.sales_core_gold"


class FakeEntities(_Server):
    """Answers a GET by its decoded path with a body, or `(status, body)`; records the token and query of each."""

    def __init__(self) -> None:
        self.entities: dict[str, Any] = {}
        self.seen: list[dict[str, Any]] = []
        self.unknown: set[str] = set()
        self.registered: list[dict[str, Any]] = []
        # Answers a path `entities` does not hold; the default is an unknown entity.
        self.fallback: Callable[[str], Any] = lambda _path: (404, {"message": "entity instance not found"})
        server = self

        class Handler(_Handler):
            def do_GET(self) -> None:
                url = urllib.parse.urlsplit(self.path)
                path = urllib.parse.unquote(url.path)
                server.seen.append(
                    {
                        "path": path,
                        "query": urllib.parse.parse_qs(url.query),
                        "authorization": self.headers.get("Authorization"),
                    }
                )
                if path == "/api/v1/system/config/authorizer":
                    return self.reply(200, {"principalDomain": "open-metadata.org"})
                if server.unknown:
                    return self.reply(404, {"message": f"user instance for {next(iter(server.unknown))} not found"})
                answer = server.entities[path] if path in server.entities else server.fallback(path)
                status, body = answer if isinstance(answer, tuple) else (200, answer)
                self.reply(status, body)

            def do_POST(self) -> None:
                user = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.registered.append(user)
                server.unknown.discard(user["name"])
                self.reply(201, user)

        super().__init__(Handler)


@pytest.fixture
def om() -> Iterator[FakeEntities]:
    fake = FakeEntities()
    fake.entities.update(
        {
            "/api/v1/metrics/name/net_revenue_dev": METRIC,
            "/api/v1/glossaryTerms/name/sales.NetRevenue": TERM,
            "/api/v1/dataProducts/name/sales_core": PRODUCT,
            "/api/v1/tables": {"data": [TABLE]},
        }
    )
    yield fake
    fake.close()


def _api(settings: Settings, bucket: FakeBucket, om: FakeEntities, **extra: Any) -> TestClient:
    return _client(settings, bucket, openmetadata_url=om.url, openmetadata_databases={"dev": DATABASE}, **extra)


@pytest.fixture
def client(settings: Settings, bucket: FakeBucket, om: FakeEntities) -> TestClient:
    return _api(settings, bucket, om)


def test_a_metric_shows_what_openmetadata_holds_and_whether_it_matches_git(
    client: TestClient, om: FakeEntities, mint: Mint
) -> None:
    token = mint(groups=list(ROLE_MAPPING["viewer"]))
    declared = _get(client, "semantic/metrics/net_revenue", bearer(token))["declared"]["metric"]
    om.entities["/api/v1/metrics/name/net_revenue_dev"] = {
        **METRIC,
        "extension": {**METRIC["extension"], "olfContentHash": declared["content_hash"]},
    }

    published = _get(client, "semantic/metrics/net_revenue", bearer(token))["published"]

    assert published == {
        "state": "ok",
        "reason": "",
        "as_of": "2025-11-24T16:00:00+00:00",
        "fqn": "net_revenue_dev",
        "metric_type": "SUM",
        "expression": "SUM(CASE WHEN order_status = 'fulfilled' THEN net_amount END)",
        "glossary_terms": ["sales.NetRevenue"],
        "owners": [{"type": "team", "ref": "finance"}],
        "domains": ["sales"],
        "data_products": ["sales_core"],
        "ossie_version": "0.1.1",
        "source_file": "semantic/sales_core/sales.ossie.yaml",
        "content_hash": declared["content_hash"],
        "in_sync": True,
    }
    assert {request["authorization"] for request in om.seen} == {f"Bearer {token}"}


def test_a_metric_published_from_older_content_is_flagged_out_of_sync(client: TestClient, viewer: dict) -> None:
    published = _get(client, "semantic/metrics/net_revenue", viewer)["published"]

    assert published["state"] == "ok" and published["in_sync"] is False


def test_a_metric_openmetadata_does_not_hold_is_not_published(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    del om.entities["/api/v1/metrics/name/net_revenue_dev"]

    body = _get(client, "semantic/metrics/net_revenue", viewer)

    assert body["published"]["state"] == "not_published"
    assert "net_revenue_dev" in body["published"]["reason"]
    assert body["published"]["expression"] is None
    assert body["declared"]["state"] == "ok"


@pytest.mark.parametrize(
    ("status", "state"),
    [(403, "permission_denied"), (401, "permission_denied"), (500, "openmetadata_unavailable")],
)
def test_a_refusal_or_failure_is_a_state_not_an_http_error(
    client: TestClient, om: FakeEntities, viewer: dict, status: int, state: str
) -> None:
    om.entities["/api/v1/metrics/name/net_revenue_dev"] = (status, {"message": "no"})

    body = _get(client, "semantic/metrics/net_revenue", viewer)

    assert body["published"]["state"] == state
    assert body["published"]["reason"].startswith("OpenMetadata")
    assert body["declared"]["state"] == "ok" and body["declared"]["metric"]


def test_an_unreachable_openmetadata_is_unavailable_not_empty(
    settings: Settings, bucket: FakeBucket, viewer: dict
) -> None:
    down = _client(settings, bucket, openmetadata_url=UNREACHABLE)

    body = _get(down, "glossary/terms/sales.NetRevenue", viewer)

    assert body["published"]["state"] == "openmetadata_unavailable"
    assert body["published"]["description"] is None
    assert body["declared"]["term"]["fqn"] == "sales.NetRevenue"


def test_a_term_shows_its_published_definition_status_and_people(client: TestClient, viewer: dict) -> None:
    published = _get(client, "glossary/terms/sales.NetRevenue", viewer)["published"]

    assert published == {
        "state": "ok",
        "reason": "",
        "as_of": "2025-11-24T16:01:40+00:00",
        "fqn": "sales.NetRevenue",
        "display_name": "Net revenue",
        "description": "Revenue after discounts.",
        "synonyms": ["net sales"],
        "status": "Approved",
        "owners": [{"type": "team", "ref": "finance"}],
        "reviewers": [{"type": "user", "ref": "ada"}],
        "related_terms": ["sales.GrossRevenue"],
    }


def test_a_product_shows_its_data_product_constraints_and_column_descriptions(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    published = _get(client, "products/sales_core/context", viewer)["published"]

    assert published["state"] == "ok" and published["tables_reason"] == ""
    assert published["data_product"] == {
        "name": "sales_core",
        "fqn": "sales_core",
        "domains": ["sales"],
        "owners": [{"type": "team", "ref": "finance"}],
    }
    table = published["tables"][0]
    assert table["name"] == "fct_order_lines"
    assert [c["type"] for c in table["constraints"]] == ["PRIMARY_KEY", "FOREIGN_KEY"]
    assert table["constraints"][1]["relationship_type"] == "MANY_TO_ONE"
    assert table["constraints"][1]["referred_columns"] == [f"{SCHEMA}.dim_account.account_id"]
    assert {c["name"]: c["description"] for c in table["columns"]} == {
        "net_amount": "Amount after discounts.",
        "line_id": "",
    }
    assert published["as_of"] == "2025-11-24T16:05:00+00:00"
    listing = next(r for r in om.seen if r["path"] == "/api/v1/tables")
    assert listing["query"]["databaseSchema"] == [SCHEMA]
    assert listing["query"]["limit"] == ["60"]


def test_a_product_not_yet_published_still_lists_the_tables_the_crawl_found(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    del om.entities["/api/v1/dataProducts/name/sales_core"]

    published = _get(client, "products/sales_core/context", viewer)["published"]

    assert published["state"] == "not_published" and "sales_core" in published["reason"]
    assert published["data_product"] is None
    assert [t["name"] for t in published["tables"]] == ["fct_order_lines"]


def test_a_refused_table_listing_is_explained_and_does_not_hide_the_data_product(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    om.entities["/api/v1/tables"] = (403, {"message": "denied"})

    published = _get(client, "products/sales_core/context", viewer)["published"]

    assert published["state"] == "ok" and published["data_product"]["name"] == "sales_core"
    assert published["tables"] == []
    assert published["tables_reason"] == "OpenMetadata denied reading the tables to this user"


def test_a_stage_with_no_database_named_looks_up_no_tables(
    settings: Settings, bucket: FakeBucket, om: FakeEntities, viewer: dict
) -> None:
    unnamed = _client(settings, bucket, openmetadata_url=om.url)

    published = _get(unnamed, "products/sales_core/context", viewer)["published"]

    assert published["state"] == "ok" and published["tables"] == []
    assert "no OpenMetadata database" in published["tables_reason"]
    assert all(request["path"] != "/api/v1/tables" for request in om.seen)


def test_a_list_makes_no_openmetadata_call_and_says_to_read_one_item(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    for route in ("glossary", "semantic/metrics"):
        published = _get(client, route, viewer)["published"]
        assert published["state"] == "unknown" and "read one item" in published["reason"]

    assert om.seen == []


def test_an_unreadable_declared_project_means_nothing_is_looked_up(
    client: TestClient, om: FakeEntities, mint: Mint
) -> None:
    admin = bearer(mint(groups=list(ROLE_MAPPING["platform-admin"])))

    body = client.get("/api/v1/stages/prod/products/sales_core/context", headers=admin).json()

    assert body["declared"]["state"] == "unknown"
    assert body["published"]["state"] == "unknown"
    assert "declared project could not be read" in body["published"]["reason"]
    assert om.seen == []


def test_without_openmetadata_every_detail_says_capability_unavailable(
    settings: Settings, bucket: FakeBucket, viewer: dict
) -> None:
    api = _client(settings, bucket, openmetadata_url=None)

    for route in ("glossary/terms/sales.NetRevenue", "semantic/metrics/net_revenue", "products/sales_core/context"):
        body = _get(api, route, viewer)
        assert body["declared"]["state"] == "ok", route
        assert body["published"]["state"] == "capability_unavailable", route
        assert body["observed"]["state"] == "capability_unavailable", route


def test_a_person_openmetadata_has_never_seen_is_registered_then_read(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    om.unknown = {"ada"}

    published = _get(client, "semantic/metrics/net_revenue", viewer)["published"]

    assert om.registered == [{"name": "ada", "email": "ada@open-metadata.org"}]
    assert published["state"] == "ok"


def test_published_never_has_a_field_for_a_sample_value_or_a_row(client: TestClient, viewer: dict) -> None:
    keys: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            keys.update(value)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    for route in ("glossary/terms/sales.NetRevenue", "semantic/metrics/net_revenue", "products/sales_core/context"):
        walk(_get(client, route, viewer)["published"])

    assert not keys & {"rows", "row", "data", "sample", "samples", "sample_values", "values", "profile", "sampleData"}


def test_a_stage_without_an_activation_is_unaffected_by_openmetadata(
    settings: Settings, om: FakeEntities, mint: Mint
) -> None:
    empty = _api(settings, FakeBucket(), om)
    admin = bearer(mint(groups=list(ROLE_MAPPING["platform-admin"])))

    body = empty.get("/api/v1/stages/dev/glossary/terms/sales.NetRevenue", headers=admin).json()

    assert body["declared"]["state"] == "unknown" and body["published"]["state"] == "unknown"
    assert om.seen == []


def _from_file(settings: Settings, **extra: Any) -> Settings:
    return Settings.from_mapping(
        {
            "issuer_url": settings.issuer_url,
            "audiences": list(settings.audiences),
            "role_claim": settings.role_claim,
            "role_mapping": {role: list(values) for role, values in settings.role_mapping.items()},
            "precedence": list(settings.precedence),
            "stages": ["dev", "prod"],
            **extra,
        }
    )


@pytest.mark.parametrize(
    "databases",
    [
        {"qa": "polaris.lakehouse_qa"},
        {"dev": "polaris.lakehouse_prod"},
        {"dev": "lakehouse_dev"},
        {"dev": "a.b.lakehouse_dev"},
    ],
)
def test_a_database_that_is_not_the_stages_own_root_is_refused_at_startup(
    settings: Settings, databases: dict[str, str]
) -> None:
    with pytest.raises(SettingsError, match="openmetadata_databases"):
        _from_file(settings, openmetadata_databases=databases)


def test_the_database_of_each_stage_is_read_from_the_settings_file(settings: Settings) -> None:
    configured = _from_file(settings, openmetadata_databases={"dev": "polaris.lakehouse_dev"})

    assert dict(configured.openmetadata_databases) == {"dev": "polaris.lakehouse_dev"}
