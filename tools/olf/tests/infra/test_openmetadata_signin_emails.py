"""The repair of self-registered OpenMetadata users whose email sign-in refuses (#1397)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

import pytest
from openlakeforge_services.openmetadata import OpenMetadataClient

from olf.infra.openmetadata import _signin_emails


def _user(uid: str, name: str, email: str, **extra: Any) -> dict[str, Any]:
    return {"id": uid, "name": name, "email": email, "roles": [], "teams": [], **extra}


class FakeClient:
    """Users and each one's creator; records the writes."""

    def __init__(self, users: list[dict[str, Any]], creators: Mapping[str, str]) -> None:
        self.users = users
        self.creators = creators
        self.writes: list[tuple[str, str, Any]] = []

    def list_entities(self, path: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        assert path == "/api/v1/users" and params["isBot"] == "false"
        assert {"owns", "follows", "personas", "profile"} <= set(params["fields"].split(","))
        return self.users

    def request(self, method: str, path: str, **kwargs: Any) -> Mapping[str, Any]:
        if path == "/api/v1/system/config/authorizer":
            return {"principalDomain": "open-metadata.org"}
        if method == "GET":
            uid = path.split("/")[4]
            return {"updatedBy": self.creators[uid]}
        self.writes.append((method, path, kwargs.get("json_body") or kwargs.get("params")))
        return {}


@pytest.fixture(autouse=True)
def github(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    signs_in = [True]
    monkeypatch.setattr(_signin_emails, "_signs_in_with_github", lambda _environ: signs_in[0])
    return signs_in


def _repair(client: FakeClient) -> list[str]:
    return _signin_emails.repair_signin_emails(cast(OpenMetadataClient, client))


def test_a_self_registered_user_with_the_token_email_is_recreated_with_its_roles_and_teams() -> None:
    ada = _user(
        "u1",
        "ada",
        "ada@example.com",
        roles=[{"id": "r1", "name": "R"}],
        teams=[{"id": "t1", "name": "T"}],
        displayName="Ada L.",
        timezone="Europe/Paris",
    )
    client = FakeClient([ada], {"u1": "ada"})

    assert _repair(client) == ["ada"]
    assert client.writes == [
        ("DELETE", "/api/v1/users/u1", {"hardDelete": "true"}),
        (
            "POST",
            "/api/v1/users",
            {
                "name": "ada",
                "email": "ada@open-metadata.org",
                "roles": ["r1"],
                "teams": ["t1"],
                "displayName": "Ada L.",
                "timezone": "Europe/Paris",
            },
        ),
    ]


def test_users_sign_in_accepts_admin_made_users_and_users_with_state_are_left_alone() -> None:
    users = [
        _user("u1", "ada", "Ada@open-metadata.org"),  # already the derived email
        _user("u2", "demo-owner", "demo-owner@openlakeforge.invalid"),  # the demo seed, made by an admin
        _user("u3", "grace", "grace@example.com", owns=[{"id": "table"}]),  # self-registered, owns assets
        _user("u4", "alan", "alan@example.com", follows=[{"id": "table"}]),  # a re-creation would drop the follow
        _user("u5", "edsger", "edsger@example.com", profile={"images": {}}),
    ]
    client = FakeClient(users, {"u1": "ada", "u2": "admin", "u3": "grace", "u4": "alan", "u5": "edsger"})

    assert _repair(client) == []
    assert client.writes == []


def test_another_issuer_is_not_repaired(github: list[bool]) -> None:
    """An email-form claim is the email itself, so the stored one may be right."""
    github[0] = False
    client = FakeClient([_user("u1", "ada", "ada@example.com")], {"u1": "ada"})

    assert _repair(client) == []
    assert client.writes == []
