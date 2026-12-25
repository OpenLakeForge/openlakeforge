"""`olf query`: a person's own SQL through Trino's query_api route or, on DuckDB, the platform API (ADR 0019, 0026)."""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from olf.cli import app
from olf.platform import api as platform_api
from olf.platform import query as person_query
from olf.platform import session as sessions

GITHUB_PROFILE = str(Path(__file__).parents[1] / "fixtures/profiles/valid_github_identity.yaml")
EMAIL = "ada@example.com"


def _jwt(claims: dict[str, object]) -> str:
    def part(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature-not-checked"


def _token() -> str:
    # Minted per test: a module-level token is signed at collection and expires before a slow full run reaches it.
    return _jwt(
        {
            "exp": int(time.time()) + 300,
            "email": EMAIL,
            "groups": ["acme:analysts"],
            "federated_claims": {"connector_id": "github"},
        }
    )


class FakeTrino:
    """POST /v1/statement then one nextUri, as Trino pages a result; or a canned refusal."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.error: dict[str, Any] | None = None
        self.columns = ["id", "name"]
        self.url = ""
        self.token = _token()
        trino = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, body: dict[str, Any]) -> None:
                self.send_response(trino.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                trino.requests.append({"headers": dict(self.headers), "sql": self.rfile.read(length).decode()})
                if trino.error is not None:
                    self._reply({"error": trino.error})
                    return
                self._reply(
                    {
                        "columns": [{"name": c} for c in trino.columns],
                        "data": [[1, "a"]],
                        "nextUri": f"{trino.url}/next",
                    }
                )

            def do_GET(self) -> None:
                trino.requests.append({"headers": dict(self.headers)})
                self._reply({"data": [[2, None]]})

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/statement"


@pytest.fixture
def trino(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeTrino]:
    monkeypatch.setenv("OLF_HOME", str(tmp_path / "home"))
    fake = FakeTrino()
    threading.Thread(target=fake.server.serve_forever, daemon=True).start()
    monkeypatch.setattr(person_query, "statement_url", lambda instance, stage: fake.url)
    yield fake
    fake.server.shutdown()


def _sign_in(token: str) -> None:
    instance = sessions.resolve_instance(GITHUB_PROFILE)
    sessions.save(instance, sessions.Session(instance.issuer, token, "", "refresh"))


def _query(*args: str) -> Any:
    return CliRunner().invoke(app, ["query", "-f", GITHUB_PROFILE, *args])


def test_a_query_carries_the_person_token_twice_and_their_email_and_stage(trino: FakeTrino) -> None:
    _sign_in(trino.token)

    result = _query("--stage", "prod", "SELECT * FROM sales_gold.orders")

    assert result.exit_code == 0, result.output
    assert result.stdout == "id | name\n---+-----\n1  | a   \n2  | NULL\n(2 rows)\n"
    first = trino.requests[0]
    assert first["sql"] == "SELECT * FROM sales_gold.orders"
    assert first["headers"]["Authorization"] == f"Bearer {trino.token}"
    assert first["headers"]["X-Trino-Extra-Credential"] == f"token={trino.token}"
    assert first["headers"]["X-Trino-User"] == EMAIL
    assert first["headers"]["X-Trino-Catalog"] == "lakehouse_prod"
    assert trino.requests[1]["headers"]["Authorization"] == f"Bearer {trino.token}"


def test_a_query_needs_no_cluster_access(trino: FakeTrino, monkeypatch: pytest.MonkeyPatch) -> None:
    # The platform path reaches Trino's public route with the person's token, never kubectl.
    monkeypatch.setenv("KUBECONFIG", "/nonexistent")
    _sign_in(trino.token)

    result = _query("SELECT 1")

    assert result.exit_code == 0, result.output
    assert trino.requests[0]["headers"]["Authorization"] == f"Bearer {trino.token}"


@pytest.mark.parametrize(
    ("output_format", "expected"),
    [
        ("csv", "id,name\n1,a\n2,\n"),
        ("json", '{"id": 1, "name": "a"}\n{"id": 2, "name": null}\n'),
    ],
)
def test_csv_and_json_output(trino: FakeTrino, output_format: str, expected: str) -> None:
    _sign_in(trino.token)

    result = _query("--format", output_format, "SELECT 1")

    assert result.exit_code == 0, result.output
    assert result.stdout == expected


def _failure(*messages: str) -> dict[str, Any]:
    info: dict[str, Any] | None = None
    for message in reversed(messages):
        info = {"message": message, "cause": info}
    return {"message": messages[0], "failureInfo": info}


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            _failure(
                "Failed to list namespaces",
                "Forbidden: Principal 'github' with activated PrincipalRoles '[olf-signed-in, olf-analyst]' "
                "is not authorized for op LIST_TABLES",
            ),
            "Polaris refused this on stage dev: your role does not reach it",
        ),
        (
            _failure(
                "Error committing write to Parquet file", "Put failed for bucket [gold]", "Access Denied. (Service: S3)"
            ),
            "your role may only read on stage dev",
        ),
        (
            _failure("Access Denied: Cannot access catalog lakehouse_dev"),
            "only the stage catalogs lakehouse_dev, lakehouse_uat, lakehouse_prod",
        ),
    ],
)
def test_a_refusal_is_explained_from_the_cause_chain(trino: FakeTrino, error: dict[str, Any], expected: str) -> None:
    _sign_in(trino.token)
    trino.error = error

    result = _query("SELECT 1")

    assert result.exit_code == 1
    assert expected in result.stderr


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "run `olf login`"), (403, "your GitHub teams map to no OpenLakeForge role"), (404, "no query route")],
)
def test_the_perimeter_or_trino_refusing_the_request_says_what_to_do(
    trino: FakeTrino, status: int, expected: str
) -> None:
    _sign_in(trino.token)
    trino.status = status

    result = _query("SELECT 1")

    assert result.exit_code == 1
    assert expected in result.stderr


def test_a_session_from_before_olf_query_asks_to_sign_in_again(trino: FakeTrino) -> None:
    _sign_in(_jwt({"exp": int(time.time()) + 300, "email": EMAIL, "groups": ["acme:analysts"]}))

    result = _query("SELECT 1")

    assert result.exit_code == 1
    assert "run `olf login` again" in result.stderr
    assert trino.requests == []


def test_a_deployment_without_github_sign_in_points_to_the_workload_path(tmp_path: Path) -> None:
    profile = tmp_path / "openlakeforge.yaml"
    profile.write_text(
        "apiVersion: openlakeforge.io/v1beta1\nkind: DeploymentProfile\nmetadata: {name: fixture}\n"
        "spec:\n  provider: {type: local}\n  preset: slim\n  stages: {dev: {enabled: true}}\n"
        "  access: {base_domain: olf.example.com, tls: local-ca}\n"
        "  identity: {issuer: external, issuer_url: 'https://login.example.com', role_claim: groups,"
        " role_mapping: {platform-admin: [admins]}}\n"
    )

    result = CliRunner().invoke(app, ["query", "-f", str(profile), "SELECT 1"])

    assert result.exit_code == 1
    assert "olf infra query" in result.stderr


def test_json_keeps_every_value_of_a_repeated_column_name(trino: FakeTrino) -> None:
    _sign_in(trino.token)
    trino.columns = ["id", "id"]

    result = _query("--format", "json", "SELECT 1 AS id, 'a' AS id")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == '{"id": 1, "id_2": "a"}'


def test_every_page_asks_for_a_current_token_and_only_the_submission_carries_the_extra_credential(
    trino: FakeTrino,
) -> None:
    tokens = iter(["first", "refreshed"])

    person_query.run_statement(trino.url, "SELECT 1", bearer=lambda: next(tokens), user=EMAIL, stage="dev")

    submitted, page = (request["headers"] for request in trino.requests)
    assert (submitted["Authorization"], submitted["X-Trino-Extra-Credential"]) == ("Bearer first", "token=first")
    assert page["Authorization"] == "Bearer refreshed"
    assert "X-Trino-Extra-Credential" not in page


def test_each_stage_is_queried_on_its_own_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLF_HOME", str(tmp_path / "home"))
    instance = sessions.resolve_instance(GITHUB_PROFILE)

    urls = {stage: person_query.statement_url(instance, stage) for stage in ("dev", "prod")}

    assert {stage: url.split("/")[2] for stage, url in urls.items()} == {
        "dev": f"trino-dev.{instance.base_domain}",
        "prod": f"trino-prod.{instance.base_domain}",
    }


def test_a_published_cloud_stack_says_it_serves_no_query_yet(trino: FakeTrino, monkeypatch: pytest.MonkeyPatch) -> None:
    published = sessions.Instance("olf.example.com", "https://auth.olf.example.com", "olf-cli", dex=True)
    monkeypatch.setattr(sessions, "resolve_instance", lambda profile_file: published)

    result = _query("SELECT 1")

    assert result.exit_code == 1, result.output
    assert "does not serve `olf query` yet" in result.output
    assert trino.requests == []


QUERY_ID = "signed-id"
QUERIES = "/api/v1/stages/dev/queries"
COLUMNS = [{"name": "id", "type": "INTEGER"}, {"name": "name", "type": "VARCHAR"}]


def _page(rows: list[list[Any]], cursor: str | None = None, **changes: Any) -> dict[str, Any]:
    page = {
        "id": QUERY_ID,
        "status": "running" if cursor else "succeeded",
        "columns": COLUMNS if rows else [],
        "rows": rows,
        "truncated": False,
        "next_cursor": cursor,
    }
    return page | changes


class FakeQueryAPI:
    """The query routes: a pod that starts on the second ask, then `pages` in turn (the submit, then each GET)."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.profile = ""
        self.pod = [(202, {"state": "starting"}), (200, {"state": "ready"})]
        self.pages = [_page([], "c1"), _page([[1, "a"]], "c2"), _page([], "c3"), _page([[2, None]])]
        self.refusal: tuple[int, str] | None = None
        self.token = _token()
        api_ = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.answer()

            def do_GET(self) -> None:
                self.answer()

            def do_DELETE(self) -> None:
                self.answer()

            def answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                api_.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "body": json.loads(self.rfile.read(length)) if length else None,
                    }
                )
                if api_.refusal is not None:
                    status, body = api_.refusal[0], {"detail": api_.refusal[1]}
                elif self.path == f"{QUERIES}/pod":
                    status, body = api_.pod.pop(0)
                elif self.command == "DELETE":
                    status, body = 200, _page([], status="cancelled")
                else:
                    status, body = 200, api_.pages.pop(0)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/api"

    def calls(self) -> list[str]:
        return [f"{request['method']} {request['path'].removeprefix(QUERIES)}" for request in self.requests]


@pytest.fixture
def duckdb_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeQueryAPI]:
    monkeypatch.setenv("OLF_HOME", str(tmp_path / "home"))
    profile = tmp_path / "openlakeforge.yaml"
    profile.write_text(Path(GITHUB_PROFILE).read_text() + "  query:\n    engine: duckdb\n")
    fake = FakeQueryAPI()
    fake.profile = str(profile)
    threading.Thread(target=fake.server.serve_forever, daemon=True).start()
    monkeypatch.setattr(platform_api, "base_url", lambda instance: fake.url)
    monkeypatch.setattr(person_query, "statement_url", lambda instance, stage: pytest.fail("Trino was called"))
    monkeypatch.setattr(person_query.time, "sleep", lambda seconds: None)
    _sign_in(fake.token)
    yield fake
    fake.server.shutdown()


def _duckdb_query(api: FakeQueryAPI, *args: str) -> Any:
    return _query("-f", api.profile, *args)


@pytest.mark.parametrize(
    ("output_format", "expected"),
    [
        ("table", "id | name\n---+-----\n1  | a   \n2  | NULL\n(2 rows)\n"),
        ("csv", "id,name\n1,a\n2,\n"),
        ("json", '{"id": 1, "name": "a"}\n{"id": 2, "name": null}\n'),
    ],
)
def test_a_duckdb_query_opens_the_pod_then_reads_every_page_through_the_api(
    duckdb_api: FakeQueryAPI, output_format: str, expected: str
) -> None:
    result = _duckdb_query(duckdb_api, "--format", output_format, "SELECT * FROM lake.sales_gold.orders")

    assert result.exit_code == 0, result.output
    assert result.stdout == expected
    assert "waiting for your query pod" in result.stderr
    assert duckdb_api.calls() == ["POST /pod", "POST /pod", "POST ", "GET /signed-id?cursor=c1",
                                  "GET /signed-id?cursor=c2", "GET /signed-id?cursor=c3"]  # fmt: skip
    assert duckdb_api.requests[2]["body"] == {"sql": "SELECT * FROM lake.sales_gold.orders"}
    assert {request["authorization"] for request in duckdb_api.requests} == {f"Bearer {duckdb_api.token}"}


def test_a_pod_that_never_becomes_ready_fails_without_submitting(
    duckdb_api: FakeQueryAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(person_query, "_POD_WAIT_SECONDS", 0)

    result = _duckdb_query(duckdb_api, "SELECT 1")

    assert result.exit_code == 1
    assert "not ready" in result.stderr
    assert duckdb_api.calls() == ["POST /pod"]


def test_the_api_refusal_reaches_the_person(duckdb_api: FakeQueryAPI) -> None:
    duckdb_api.refusal = (403, "only read-only statements run here")

    result = _duckdb_query(duckdb_api, "DELETE FROM lake.sales_gold.orders")

    assert result.exit_code == 1
    assert "only read-only statements run here" in result.stderr


@pytest.mark.parametrize(
    ("last_page", "expected"),
    [
        (_page([[2, None]], truncated=True), "cut the result short"),
        (_page([], status="cancelled"), "was cancelled"),
    ],
)
def test_a_partial_duckdb_result_is_an_error(
    duckdb_api: FakeQueryAPI, last_page: dict[str, Any], expected: str
) -> None:
    duckdb_api.pages = [_page([[1, "a"]], "c1"), last_page]

    result = _duckdb_query(duckdb_api, "SELECT 1")

    assert result.exit_code == 1
    assert expected in result.stderr
    assert result.stdout == ""


def _interrupt(*args: object, **kwargs: object) -> None:
    raise KeyboardInterrupt


@pytest.mark.parametrize(("delete_refused", "expected"), [(False, "query cancelled"), (True, "could not be cancelled")])
def test_ctrl_c_while_paging_cancels_the_query_on_the_server(
    duckdb_api: FakeQueryAPI, monkeypatch: pytest.MonkeyPatch, delete_refused: bool, expected: str
) -> None:
    def get(*args: object, **kwargs: object) -> None:
        if delete_refused:
            duckdb_api.refusal = (503, "the query engine is unavailable")
        _interrupt()

    monkeypatch.setattr(platform_api, "get", get)

    result = _duckdb_query(duckdb_api, "SELECT 1")

    assert result.exit_code == 130
    assert expected in result.stderr
    assert duckdb_api.calls()[-1] == "DELETE /signed-id"


def test_ctrl_c_during_the_submit_has_nothing_to_cancel(
    duckdb_api: FakeQueryAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    post = platform_api.post

    def interrupted_submit(instance: sessions.Instance, path: str, body: dict[str, Any]) -> Any:
        return post(instance, path, body) if path.endswith("/pod") else _interrupt()

    monkeypatch.setattr(platform_api, "post", interrupted_submit)

    result = _duckdb_query(duckdb_api, "SELECT 1")

    assert result.exit_code == 130
    assert "until its time limit" in result.stderr
    assert not any(call.startswith("DELETE") for call in duckdb_api.calls())
