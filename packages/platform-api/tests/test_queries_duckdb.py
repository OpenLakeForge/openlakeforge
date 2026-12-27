"""The DuckDB engine: the query routes through the stage gateway, and schemas and tables from Polaris's REST API."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
import requests
from _query_fakes import TRINO, FakeTrino
from conftest import ROLE_MAPPING, Mint, bearer
from fastapi.testclient import TestClient

from openlakeforge_platform_api.app import create_app
from openlakeforge_platform_api.settings import (
    QUERY_SIGNING_KEY_ENV,
    QueryEndpointSetting,
    QueryGatewaySetting,
    Settings,
    SettingsError,
    query_gateway_key_env,
)

GATEWAY = "http://gateway.dev.svc:8080"
CATALOG = "http://polaris.svc:8181/api/catalog"
GATEWAY_KEY = "g" * 40
COLUMNS = [{"name": "n", "type": "bigint"}, {"name": "label", "type": "varchar"}]


def _response(status: int, body: Any = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = b"" if body is None else json.dumps(body).encode()
    return response


class FakeGateway:
    """The stage gateway and Polaris behind one injected `send`, told apart by URL."""

    def __init__(self) -> None:
        # One result page per entry; page i's `next` is page i + 1, as the gateway numbers them.
        self.pages: list[list[list[Any]]] = [[[1, "a"], [2, "b"]]]
        self.error: tuple[int, str, str] | None = None
        self.raises: Exception | None = None
        self.pod_ready = False
        self.namespaces: list[list[str]] = []
        self.tables: dict[str, list[str]] = {}
        self.catalog_status = 200
        self.sent: list[dict[str, Any]] = []

    def gateway(self, method: str, path: str, kwargs: dict[str, Any]) -> requests.Response:
        if self.error:
            status, code, message = self.error
            return _response(status, {"error": {"code": code, "message": message}})
        if method == "POST" and path == "/v1/pod":
            return _response(200 if self.pod_ready else 202, {"state": "ready" if self.pod_ready else "starting"})
        if method == "DELETE":
            return _response(204)
        number = 0 if method == "POST" else int(path.split("page=")[1].split("&")[0])
        following = f"/v1/statements/s1?page={number + 1}&page_size=1000" if number + 1 < len(self.pages) else None
        rows = self.pages[number]
        return _response(
            200,
            {
                "id": "s1",
                "state": "more" if following else "finished",
                "columns": COLUMNS,
                "rows": rows,
                "next": following,
            },
        )

    def catalog(self, url: str, kwargs: dict[str, Any]) -> requests.Response:
        if self.catalog_status != 200:
            return _response(self.catalog_status, {})
        path, params = url.removeprefix(CATALOG), kwargs.get("params") or {}
        if path == "/v1/config":
            return _response(200, {"overrides": {"prefix": "pfx"}})
        # Two items a page, so listing has to follow `next-page-token`.
        items: list[Any]
        if path == "/v1/pfx/namespaces":
            key, items = "namespaces", self.namespaces
        else:
            key = "identifiers"
            items = [{"namespace": [], "name": name} for name in self.tables[path.split("/")[4]]]
        start = int(params.get("pageToken", 0))
        more = str(start + 2) if start + 2 < len(items) else None
        return _response(200, {key: items[start : start + 2], "next-page-token": more})

    def __call__(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if self.raises:
            raise self.raises
        self.sent.append({"method": method, "url": url, **kwargs})
        if url.startswith(GATEWAY):
            return self.gateway(method, url.removeprefix(GATEWAY), kwargs)
        return self.catalog(url, kwargs)

    def statements(self) -> list[dict[str, Any]]:
        return [call for call in self.sent if call["url"].startswith(GATEWAY)]


@pytest.fixture
def fake() -> FakeGateway:
    return FakeGateway()


@pytest.fixture(autouse=True)
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(QUERY_SIGNING_KEY_ENV, "k" * 40)
    monkeypatch.setenv(query_gateway_key_env("dev"), GATEWAY_KEY)


def _api(settings: Settings, send: Any, **overrides: Any) -> TestClient:
    values: dict[str, Any] = {
        "stages": ("dev", "prod"),
        "person_query": True,
        "query_engine": "duckdb",
        "query_gateways": {"dev": QueryGatewaySetting(GATEWAY, CATALOG, "lakehouse_dev")},
        "query_wait_seconds": 0.0,
        "public_origin": "https://portal.example.com",
        **overrides,
    }
    return TestClient(create_app(replace(settings, **values), query_send=send))


def _token(mint: Mint, sub: str = "user-1") -> str:
    return mint(
        sub=sub,
        email=f"{sub}@example.com",
        groups=list(ROLE_MAPPING["viewer"]),
        federated_claims={"connector_id": "github", "user_id": sub},
    )


@pytest.fixture
def token(mint: Mint) -> str:
    return _token(mint)


@pytest.fixture
def api(settings: Settings, fake: FakeGateway) -> TestClient:
    return _api(settings, fake)


def _submit(api: TestClient, token: str, sql: str = "SELECT n, label FROM s.t") -> Any:
    return api.post("/api/v1/stages/dev/queries", json={"sql": sql}, headers=bearer(token))


def test_submit_runs_on_the_gateway_as_the_person_and_returns_the_rows(
    api: TestClient, fake: FakeGateway, token: str
) -> None:
    response = _submit(api, token)
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["columns"], body["rows"]) == ("succeeded", COLUMNS, [[1, "a"], [2, "b"]])
    (call,) = fake.statements()
    assert (call["method"], call["url"], call["json"]) == (
        "POST",
        GATEWAY + "/v1/statements",
        {"sql": "SELECT n, label FROM s.t", "page_size": 1000},
    )
    assert call["headers"]["X-OpenLakeForge-Gateway-Key"] == GATEWAY_KEY
    assert call["headers"]["Authorization"] == f"Bearer {token}"
    assert call["timeout"] == 100.0  # the gateway may wait for a running statement, then for a cold pod
    assert token not in response.text and GATEWAY_KEY not in response.text


def test_a_cursor_pages_through_a_result_and_cancel_deletes_the_statement(
    settings: Settings, fake: FakeGateway, token: str
) -> None:
    fake.pages = [[[1, "a"]], [[2, "b"]], [[3, "c"]]]
    api = _api(settings, fake, query_page_rows=1)
    first = _submit(api, token).json()
    assert (first["status"], first["rows"]) == ("running", [[1, "a"]])
    base = f"/api/v1/stages/dev/queries/{first['id']}"
    second = api.get(base, params={"cursor": first["next_cursor"]}, headers=bearer(token)).json()
    assert second["rows"] == [[2, "b"]]
    cancelled = api.delete(base, headers=bearer(token)).json()
    assert cancelled["status"] == "cancelled"
    assert fake.statements()[-1]["method"] == "DELETE"
    assert fake.statements()[-1]["url"] == GATEWAY + "/v1/statements/s1"


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE t",
        "INSERT INTO t VALUES (1)",
        "COPY t TO 'x'",
        "SELECT 1; DROP TABLE t",
        "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
        "with x as (select 1) delete from t",
    ],
)
def test_only_one_query_is_accepted_and_the_gateway_never_sees_the_rest(
    api: TestClient, fake: FakeGateway, token: str, sql: str
) -> None:
    assert _submit(api, token, sql).status_code in (400, 403)
    assert fake.sent == []


@pytest.mark.parametrize(
    "sql",
    [
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "-- note\nSELECT 'a;b'",
        "FROM t",
        "(SELECT 1)",
        'SELECT "update" FROM t',
        "SELECT 'delete'",
    ],
)
def test_ordinary_queries_pass_the_read_check(api: TestClient, fake: FakeGateway, token: str, sql: str) -> None:
    assert _submit(api, token, sql).status_code == 200


@pytest.mark.parametrize(
    ("gateway_error", "status", "detail"),
    [
        ((409, "busy", "x"), 409, "a query is still running; cancel it or wait"),
        ((410, "killed", "x"), 400, "the query was stopped: it exceeded its pod's memory or time limit"),
        ((410, "time_limit", "it ran longer than 15 minutes"), 400, "it ran longer than 15 minutes"),
        ((503, "unavailable", "secret"), 503, "the query engine for stage 'dev' is unavailable"),
        ((404, "not_found", "x"), 404, "no such query"),
        ((400, "sql", "Parser Error: syntax error"), 400, "Parser Error: syntax error"),
        ((403, "catalog_denied", "no access to lake.s"), 403, "no access to lake.s"),
        ((401, "unauthorized", "x"), 401, "Trino refused the token"),
        ((409, "page_out_of_order", "x"), 409, "the query's pages were asked for out of order"),
        ((500, "boom", "internal"), 502, "the query gateway for stage 'dev' answered with an error"),
    ],
)
def test_each_gateway_error_is_the_contracts_status(
    api: TestClient, fake: FakeGateway, token: str, gateway_error: tuple[int, str, str], status: int, detail: str
) -> None:
    fake.error = gateway_error
    response = _submit(api, token)
    assert (response.status_code, response.json()["detail"]) == (status, detail)


@pytest.mark.parametrize(
    ("raises", "status"), [(requests.ConnectionError("refused"), 502), (requests.Timeout("slow"), 504)]
)
def test_a_gateway_that_cannot_be_reached_is_502_and_one_that_is_slow_504(
    api: TestClient, fake: FakeGateway, token: str, raises: Exception, status: int
) -> None:
    fake.raises = raises
    assert _submit(api, token).status_code == status


def test_a_missing_or_short_gateway_key_answers_503_and_offers_no_stage(
    settings: Settings, fake: FakeGateway, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(query_gateway_key_env("dev"), "short")
    api = _api(settings, fake)
    assert _submit(api, token).status_code == 503
    assert api.get("/api/v1/stages/dev/schemas", headers=bearer(token)).status_code == 503
    assert api.get("/api/v1/query-capabilities", headers=bearer(token)).json()["stages"] == []
    assert fake.sent == []


def test_capabilities_name_duckdb_for_a_stage_with_a_gateway(api: TestClient, token: str) -> None:
    body = api.get("/api/v1/query-capabilities", headers=bearer(token)).json()
    assert [(s["stage"], s["query"]["engine"]) for s in body["stages"]] == [("dev", "duckdb")]
    assert GATEWAY not in str(body)


def test_a_person_cannot_read_cancel_or_export_another_persons_statement(
    api: TestClient, fake: FakeGateway, mint: Mint
) -> None:
    query_id = _submit(api, _token(mint, "user-1")).json()["id"]
    fake.sent.clear()
    other = bearer(_token(mint, "user-2"))
    base = f"/api/v1/stages/dev/queries/{query_id}"
    assert api.get(base, headers=other).status_code == 404
    assert api.delete(base, headers=other).status_code == 404
    assert api.get(base + "/export", params={"format": "csv"}, headers=other).status_code == 404
    assert fake.sent == []


def test_a_handle_of_one_engine_is_refused_by_the_other(settings: Settings, fake: FakeGateway, token: str) -> None:
    trino = FakeTrino()
    trino_api = _api(
        settings,
        trino,
        query_engine="trino",
        query_endpoints={"dev": QueryEndpointSetting(TRINO, "lakehouse_dev")},
    )
    duckdb_api = _api(settings, fake)
    trino_id = _submit(trino_api, token).json()["id"]
    duckdb_id = _submit(duckdb_api, token).json()["id"]
    fake.sent.clear()
    trino.sent.clear()
    assert duckdb_api.get(f"/api/v1/stages/dev/queries/{trino_id}", headers=bearer(token)).status_code == 404
    assert trino_api.get(f"/api/v1/stages/dev/queries/{duckdb_id}", headers=bearer(token)).status_code == 404
    assert fake.sent == [] and trino.sent == []


def test_export_streams_csv_and_a_result_past_the_cap_is_413_and_cancelled(
    settings: Settings, fake: FakeGateway, token: str
) -> None:
    fake.pages = [[[1, "a"], [2, "=b"]], [[3, "c"]]]
    api = _api(settings, fake, query_page_rows=2)
    query_id = _submit(api, token).json()["id"]
    export = api.get(f"/api/v1/stages/dev/queries/{query_id}/export", params={"format": "csv"}, headers=bearer(token))
    assert export.status_code == 200
    assert export.text.splitlines() == ["n,label", "1,a", "2,'=b", "3,c"]
    fake.pages = [[[1, "a"], [2, "b"]], [[3, "c"]], [[4, "d"]]]
    small = _api(settings, fake, query_page_rows=2, query_export_max_rows=2)
    fake.sent.clear()
    over = small.get(f"/api/v1/stages/dev/queries/{query_id}/export", params={"format": "csv"}, headers=bearer(token))
    assert over.status_code == 413
    assert fake.statements()[-1]["method"] == "DELETE"


def test_the_pod_route_answers_ready_or_starting_and_is_404_on_a_trino_stage(
    settings: Settings, fake: FakeGateway, token: str
) -> None:
    api = _api(settings, fake)
    starting = api.post("/api/v1/stages/dev/queries/pod", headers=bearer(token))
    assert (starting.status_code, starting.json()) == (202, {"state": "starting"})
    fake.pod_ready = True
    ready = api.post("/api/v1/stages/dev/queries/pod", headers=bearer(token))
    assert (ready.status_code, ready.json()) == (200, {"state": "ready"})
    assert fake.statements()[-1]["url"] == GATEWAY + "/v1/pod"
    trino_api = _api(
        settings,
        FakeTrino(),
        query_engine="trino",
        query_endpoints={"dev": QueryEndpointSetting(TRINO, "lakehouse_dev")},
    )
    assert trino_api.post("/api/v1/stages/dev/queries/pod", headers=bearer(token)).status_code == 404


def test_schemas_come_from_polaris_as_the_person_following_page_tokens(
    api: TestClient, fake: FakeGateway, token: str
) -> None:
    fake.namespaces = [["raw"], ["gold", "sales"], ["silver"], ["Bronze"], ["misc"]]
    first = api.get("/api/v1/stages/dev/schemas", params={"limit": 3}, headers=bearer(token)).json()
    assert first["schemas"] == ["Bronze", "gold.sales", "misc"]
    after = api.get(
        "/api/v1/stages/dev/schemas", params={"limit": 3, "cursor": first["next_cursor"]}, headers=bearer(token)
    ).json()
    assert (after["schemas"], after["next_cursor"]) == (["raw", "silver"], None)
    found = api.get("/api/v1/stages/dev/schemas", params={"q": "GOLD"}, headers=bearer(token)).json()
    assert found["schemas"] == ["gold.sales"]
    config, namespaces = fake.sent[0], fake.sent[1]
    assert config["url"] == CATALOG + "/v1/config" and config["params"] == {"warehouse": "lakehouse_dev"}
    assert namespaces["url"] == CATALOG + "/v1/pfx/namespaces"
    assert namespaces["headers"]["Authorization"] == f"Bearer {token}"
    assert not any(call["url"].startswith(GATEWAY) for call in fake.sent)
    assert any(call.get("params") == {"pageToken": "2"} for call in fake.sent)


def test_tables_of_a_nested_schema_are_base_tables(api: TestClient, fake: FakeGateway, token: str) -> None:
    fake.tables = {"gold%1Fsales": ["orders", "refunds", "customers"]}
    response = api.get("/api/v1/stages/dev/schemas/gold.sales/tables", params={"limit": 5}, headers=bearer(token))
    assert [(t["name"], t["type"]) for t in response.json()["tables"]] == [
        ("customers", "table"),
        ("orders", "table"),
        ("refunds", "table"),
    ]
    assert fake.sent[-1]["url"] == CATALOG + "/v1/pfx/namespaces/gold%1Fsales/tables"


@pytest.mark.parametrize(("catalog_status", "status"), [(401, 401), (403, 403), (404, 404), (500, 502)])
def test_a_catalog_refusal_or_failure_is_the_contracts_status(
    api: TestClient, fake: FakeGateway, token: str, catalog_status: int, status: int
) -> None:
    fake.catalog_status = catalog_status
    assert api.get("/api/v1/stages/dev/schemas", headers=bearer(token)).status_code == status


def test_settings_accept_duckdb_and_refuse_a_gateway_for_a_stage_that_is_not_enabled(settings: Settings) -> None:
    base = {
        "issuer_url": settings.issuer_url,
        "audiences": list(settings.audiences),
        "role_claim": "groups",
        "role_mapping": {},
        "precedence": list(settings.precedence),
        "stages": ["dev"],
        "query_engine": "duckdb",
    }
    gateway = {"url": GATEWAY, "catalog_url": CATALOG, "catalog": "lakehouse_dev"}
    assert Settings.from_mapping({**base, "query_gateways": {"dev": gateway}}).query_gateways["dev"].catalog == (
        "lakehouse_dev"
    )
    with pytest.raises(SettingsError, match="query_gateways names stages that are not enabled"):
        Settings.from_mapping({**base, "query_gateways": {"uat": gateway}})


def test_export_ends_the_open_statement_first_so_the_gateway_is_not_busy(
    settings: Settings, fake: FakeGateway, token: str
) -> None:
    fake.pages = [[[1, "a"]], [[2, "b"]]]
    api = _api(settings, fake, query_page_rows=1)
    first = _submit(api, token).json()
    assert first["status"] == "running"
    fake.sent.clear()
    export = api.get(
        f"/api/v1/stages/dev/queries/{first['id']}/export", params={"format": "csv"}, headers=bearer(token)
    )
    assert export.status_code == 200
    assert [(c["method"], c["url"].split("?")[0]) for c in fake.statements()][0] == (
        "DELETE",
        GATEWAY + "/v1/statements/s1",
    )


def test_export_runs_when_the_statement_it_would_end_is_already_gone(
    settings: Settings, fake: FakeGateway, token: str
) -> None:
    def send(method: str, url: str, **kwargs: Any) -> requests.Response:
        if method == "DELETE":
            return _response(404, {"error": {"code": "not_found", "message": "no such statement"}})
        return fake(method, url, **kwargs)

    fake.pages = [[[1, "a"]], [[2, "b"]]]
    api = _api(settings, send, query_page_rows=1)
    query_id = _submit(api, token).json()["id"]
    export = api.get(f"/api/v1/stages/dev/queries/{query_id}/export", params={"format": "csv"}, headers=bearer(token))
    assert export.status_code == 200
