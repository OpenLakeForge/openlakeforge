"""The HTTP routes, the two checks on every call and the error mapping, against fake pods and a fake issuer."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from fastapi.testclient import TestClient

from openlakeforge_query_gateway.app import KEY_HEADER, Settings, create_app
from openlakeforge_query_gateway.claims import ClaimError, Pod
from openlakeforge_query_gateway.execution import Column, Sessions
from openlakeforge_query_gateway.tokens import InvalidToken, IssuerUnavailable

KEY = "k" * 32


class FakeValidator:
    """Tokens are `token-for-<subject>`; anything else is invalid."""

    unavailable = False

    def subject(self, token: str) -> str:
        if self.unavailable:
            raise IssuerUnavailable("down")
        if not token.startswith("token-for-"):
            raise InvalidToken("bad")
        return token.removeprefix("token-for-")


class FakeClaims:
    def __init__(self) -> None:
        self.ready = True
        self.fail = False

    def ensure(self, subject: str) -> Pod:
        if self.fail:
            raise ClaimError("no api")
        return Pod(f"pod-{subject}", "quack", "pod.svc" if self.ready else None)

    def wait_ready(self, pod: Pod, timeout: float) -> Pod:
        raise ClaimError("not ready")

    def extend(self, pod: Pod) -> None: ...

    def expire(self, pod: Pod) -> None: ...


class FakeConnection:
    def __init__(self, pod: Pod) -> None:
        self.sql: str | None = None
        self._left: list[Sequence[Any]] = []

    def identify(self, token: str) -> None: ...

    def execute(self, sql: str) -> list[Column]:
        if "boom" in sql:
            import duckdb

            raise duckdb.Error("Parser Error: boom")
        self.sql = sql
        self._left = [(i, f"row {i}") for i in range(5)]
        return [("n", "INTEGER"), ("s", "VARCHAR")]

    def fetchmany(self, size: int) -> list[Sequence[Any]]:
        out, self._left = self._left[:size], self._left[size:]
        return out

    def close_result(self) -> None:
        self._left = []

    def interrupt(self) -> None: ...

    def abort(self) -> None: ...

    def alive(self) -> bool:
        return True

    def close(self) -> None: ...


@pytest.fixture
def claims() -> FakeClaims:
    return FakeClaims()


@pytest.fixture
def connections() -> list[FakeConnection]:
    return []


@pytest.fixture
def client(claims: FakeClaims, connections: list[FakeConnection]) -> TestClient:
    def connect(pod: Pod) -> FakeConnection:
        connections.append(FakeConnection(pod))
        return connections[-1]

    sessions = Sessions(claims, connect, first_page_wait=0.5)
    return TestClient(create_app(KEY, FakeValidator(), claims, sessions))  # type: ignore[arg-type]


def auth(subject: str = "ada", key: str = KEY) -> dict[str, str]:
    return {KEY_HEADER: key, "Authorization": f"Bearer token-for-{subject}"}


def test_a_statement_returns_its_first_page_and_a_link_to_the_next(client: TestClient) -> None:
    response = client.post("/v1/statements", json={"sql": "SELECT 1", "page_size": 2}, headers=auth())

    body = response.json()
    assert response.status_code == 200
    assert body["state"] == "more"
    assert body["columns"] == [{"name": "n", "type": "INTEGER"}, {"name": "s", "type": "VARCHAR"}]
    assert body["rows"] == [[0, "row 0"], [1, "row 1"]]
    assert body["next"] == f"/v1/statements/{body['id']}?page=1&page_size=2"

    last = client.get(f"/v1/statements/{body['id']}?page=1&page_size=10", headers=auth()).json()
    assert last["state"] == "finished"
    assert last["rows"] == [[2, "row 2"], [3, "row 3"], [4, "row 4"]]
    assert last["next"] is None


def test_deleting_a_statement_ends_it(client: TestClient) -> None:
    statement = client.post("/v1/statements", json={"sql": "SELECT 1"}, headers=auth()).json()["id"]

    assert client.delete(f"/v1/statements/{statement}", headers=auth()).status_code == 204
    assert client.get(f"/v1/statements/{statement}?page=1", headers=auth()).status_code == 404


def test_the_pod_route_says_whether_the_pod_is_ready(client: TestClient, claims: FakeClaims) -> None:
    assert client.post("/v1/pod", headers=auth()).status_code == 200
    claims.ready = False
    response = client.post("/v1/pod", headers=auth())
    assert (response.status_code, response.json()) == (202, {"state": "starting"})


def test_page_size_is_at_most_ten_thousand(client: TestClient) -> None:
    too_big = {"sql": "SELECT 1", "page_size": 10_001}
    assert client.post("/v1/statements", json=too_big, headers=auth()).status_code == 400
    assert client.get("/v1/statements/x?page=1&page_size=10001", headers=auth()).status_code == 422


@pytest.mark.parametrize("route", [("POST", "/v1/pod"), ("GET", "/v1/statements/x?page=1")])
def test_a_wrong_or_missing_key_is_refused_before_anything_runs(
    client: TestClient, connections: list[FakeConnection], route: tuple[str, str]
) -> None:
    for headers in (auth(key="x" * 32), {"Authorization": "Bearer token-for-ada"}):
        response = client.request(route[0], route[1], headers=headers)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthorized"
    assert connections == []


@pytest.mark.parametrize("authorization", [None, "Bearer", "Basic abc", "Bearer garbage"])
def test_a_missing_or_bad_token_is_refused(client: TestClient, authorization: str | None) -> None:
    headers = {KEY_HEADER: KEY} | ({"Authorization": authorization} if authorization else {})

    assert client.post("/v1/statements", json={"sql": "SELECT 1"}, headers=headers).status_code == 401


def test_an_unreachable_issuer_is_unavailable(claims: FakeClaims) -> None:
    validator = FakeValidator()
    validator.unavailable = True
    app = create_app(KEY, validator, claims, Sessions(claims, FakeConnection))  # type: ignore[arg-type]

    response = TestClient(app).post("/v1/pod", headers=auth())

    assert (response.status_code, response.json()["error"]["code"]) == (503, "unavailable")


def test_another_persons_statement_id_is_not_found(client: TestClient) -> None:
    statement = client.post("/v1/statements", json={"sql": "SELECT 1"}, headers=auth("ada")).json()["id"]

    assert client.get(f"/v1/statements/{statement}?page=1", headers=auth("bob")).status_code == 404
    assert client.delete(f"/v1/statements/{statement}", headers=auth("bob")).status_code == 404
    assert client.get(f"/v1/statements/{statement}?page=1", headers=auth("ada")).status_code == 200


def test_errors_carry_a_code_and_a_message(client: TestClient, claims: FakeClaims) -> None:
    sql = client.post("/v1/statements", json={"sql": "boom"}, headers=auth("ada"))
    assert (sql.status_code, sql.json()["error"]["code"]) == (400, "sql")
    assert "boom" in sql.json()["error"]["message"]

    claims.fail = True
    down = client.post("/v1/statements", json={"sql": "SELECT 1"}, headers=auth("bob"))
    assert (down.status_code, down.json()["error"]["code"]) == (503, "unavailable")
    assert client.post("/v1/pod", headers=auth("bob")).status_code == 503


def test_a_second_statement_while_one_runs_is_busy(claims: FakeClaims) -> None:
    import threading

    gate = threading.Event()

    class Slow(FakeConnection):
        def execute(self, sql: str) -> list[Column]:
            gate.wait(5)
            return super().execute(sql)

    sessions = Sessions(claims, Slow, busy_wait=0.2, first_page_wait=0.1)
    client = TestClient(create_app(KEY, FakeValidator(), claims, sessions))  # type: ignore[arg-type]
    try:
        first = client.post("/v1/statements", json={"sql": "SELECT 1"}, headers=auth())
        assert first.json()["state"] == "running"
        second = client.post("/v1/statements", json={"sql": "SELECT 2"}, headers=auth())
        assert (second.status_code, second.json()["error"]["code"]) == (409, "busy")
    finally:
        gate.set()


def test_the_key_must_be_long_enough_and_healthz_needs_no_credentials(claims: FakeClaims) -> None:
    with pytest.raises(RuntimeError):
        create_app("short", FakeValidator(), claims, Sessions(claims, FakeConnection))  # type: ignore[arg-type]
    app = create_app(KEY, FakeValidator(), claims, Sessions(claims, FakeConnection))  # type: ignore[arg-type]
    assert TestClient(app).get("/healthz").status_code == 200


def test_settings_come_from_the_environment_and_refuse_to_start_without_required_ones() -> None:
    env = {
        "OPENLAKEFORGE_QUERY_GATEWAY_" + name: value
        for name, value in {
            "NAMESPACE": "dev",
            "CATALOG_URL": "https://polaris/api/catalog",
            "CATALOG_NAME": "dev",
            "CA_FILE": "/ca.crt",
            "ISSUER_URL": "https://dex",
            "AUDIENCES": "a, b",
            "KEY_FILE": "/key",
        }.items()
    }

    settings = Settings.from_env(env)

    assert settings.audiences == ("a", "b")
    assert settings.idle_ttl.total_seconds() == 900
    assert settings.max_age.total_seconds() == 8 * 3600
    with pytest.raises(RuntimeError):
        Settings.from_env({k: v for k, v in env.items() if not k.endswith("ISSUER_URL")})


def test_a_failed_catalog_sign_in_is_denied_not_a_sql_error(claims: FakeClaims) -> None:
    import duckdb

    class Denied(FakeConnection):
        def identify(self, token: str) -> None:
            raise duckdb.Error("401 Unauthorized secret-detail")

    sessions = Sessions(claims, Denied, first_page_wait=0.5)
    client = TestClient(create_app(KEY, FakeValidator(), claims, sessions))  # type: ignore[arg-type]

    response = client.post("/v1/statements", json={"sql": "SELECT 1"}, headers=auth())

    assert response.status_code == 403
    assert response.json() == {
        "error": {"code": "catalog_denied", "message": "could not sign you in to the catalog on your query pod"}
    }


def test_a_page_asked_for_again_returns_the_same_rows(client: TestClient) -> None:
    first = client.post("/v1/statements", json={"sql": "SELECT 1", "page_size": 2}, headers=auth()).json()
    url = first["next"]

    second = client.get(url, headers=auth()).json()
    repeated = client.get(url, headers=auth()).json()

    assert second["rows"] == repeated["rows"] == [[2, "row 2"], [3, "row 3"]]
    assert repeated["next"].startswith(f"/v1/statements/{first['id']}?page=2")
    assert client.get(repeated["next"], headers=auth()).json()["rows"] == [[4, "row 4"]]


def test_skipping_a_page_is_refused_rather_than_dropping_rows(client: TestClient) -> None:
    first = client.post("/v1/statements", json={"sql": "SELECT 1", "page_size": 2}, headers=auth()).json()

    skipped = client.get(f"/v1/statements/{first['id']}?page=2&page_size=2", headers=auth())

    assert (skipped.status_code, skipped.json()["error"]["code"]) == (409, "page_out_of_order")
    assert client.get(first["next"], headers=auth()).json()["rows"] == [[2, "row 2"], [3, "row 3"]]


def test_a_statement_id_with_non_ascii_characters_is_not_found(client: TestClient) -> None:
    client.post("/v1/statements", json={"sql": "SELECT 1"}, headers=auth())

    assert client.get("/v1/statements/caf\u00e9?page=1", headers=auth()).status_code == 404
    assert client.delete("/v1/statements/caf\u00e9", headers=auth()).status_code == 404
