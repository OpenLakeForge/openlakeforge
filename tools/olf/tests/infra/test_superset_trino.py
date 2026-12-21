from __future__ import annotations

import importlib.util
import types
from pathlib import Path
from typing import Any

import pytest
import requests

ROOT = Path(__file__).resolve().parents[4]


_spec = importlib.util.spec_from_file_location(
    "olf_superset", ROOT / "infra/terraform/modules/analytics/superset/olf_superset.py"
)
assert _spec and _spec.loader
olf_superset = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(olf_superset)


class _Url:
    """The slice of sqlalchemy's immutable URL the mutator uses."""

    def __init__(self, backend: str = "trino", password: str | None = None) -> None:
        self.backend, self.password = backend, password

    def get_backend_name(self) -> str:
        return self.backend

    def set(self, password: str | None) -> _Url:
        return _Url(self.backend, password)


class _Security:
    def find_user(self, username: str) -> Any:
        return types.SimpleNamespace(email=f"{username}@acme.org") if username == "oidc-ada" else None


def _params(token: str | None = "tok", **args: Any) -> dict[str, Any]:
    connect_args = dict(args)
    if token:
        session = requests.Session()
        session.headers["Authorization"] = f"Bearer {token}"
        connect_args["http_session"] = session
    return {"connect_args": connect_args}


def _mutate(uri: _Url, params: dict[str, Any], username: str | None = "oidc-ada") -> tuple[_Url, dict[str, Any]]:
    return olf_superset.db_connection_mutator(uri, params, username, _Security(), "chart")


def test_the_bearer_travels_as_the_token_extra_credential_for_the_email_user() -> None:
    uri, params = _mutate(_Url(), _params("abc"))

    assert params["connect_args"]["extra_credential"] == [("token", "abc")]
    assert params["connect_args"]["user"] == "oidc-ada@acme.org"
    assert uri.password is None


def test_a_uri_password_is_stripped_so_it_cannot_replace_the_bearer() -> None:
    uri, _ = _mutate(_Url(password="secret"), _params())

    assert uri.password is None


def test_verify_reaches_the_supplied_session() -> None:
    _, params = _mutate(_Url(), _params(verify="/ca.pem"))

    assert params["connect_args"]["http_session"].verify == "/ca.pem"


def test_a_user_without_an_email_keeps_the_superset_username() -> None:
    _, params = _mutate(_Url(), _params(), username="oidc-bob")

    assert params["connect_args"]["user"] == "oidc-bob"


@pytest.mark.parametrize("backend", ["trino", "postgresql"])
def test_without_a_bearer_nothing_changes_and_no_identity_is_invented(backend: str) -> None:
    uri = _Url(backend, password="kept")
    params = _params(token=None)

    out_uri, out_params = _mutate(uri, params)

    assert out_uri is uri
    assert out_params == {"connect_args": {}}


def test_another_engine_is_left_alone_even_with_a_bearer() -> None:
    _, params = _mutate(_Url("postgresql"), _params())

    assert "extra_credential" not in params["connect_args"]
