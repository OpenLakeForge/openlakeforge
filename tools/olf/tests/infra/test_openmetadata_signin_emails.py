"""The repair of self-registered OpenMetadata users whose email sign-in refuses (#1397)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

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
        assert path == "/api/v1/users" and params["isBot"] == "false" and "owns" in params["fields"]
        return self.users

    def request(self, method: str, path: str, **kwargs: Any) -> Mapping[str, Any]:
        if path == "/api/v1/system/config/authorizer":
            return {"principalDomain": "open-metadata.org"}
        if method == "GET":
            uid = path.split("/")[4]
            return {"updatedBy": self.creators[uid]}
        self.writes.append((method, path, kwargs.get("json_body") or kwargs.get("params")))
        return {}


def test_a_self_registered_user_with_the_token_email_is_recreated_with_its_roles_and_teams() -> None:
    ada = _user("u1", "ada", "ada@example.com", roles=[{"id": "r1"}], teams=[{"id": "t1"}])
    client = FakeClient([ada], {"u1": "ada"})

    assert _signin_emails.repair_signin_emails(cast(OpenMetadataClient, client)) == ["ada"]
    assert client.writes == [
        ("DELETE", "/api/v1/users/u1", {"hardDelete": "true"}),
        ("POST", "/api/v1/users", {"name": "ada", "email": "ada@open-metadata.org", "roles": ["r1"], "teams": ["t1"]}),
    ]


def test_users_sign_in_accepts_admin_made_users_and_owners_are_left_alone() -> None:
    users = [
        _user("u1", "ada", "Ada@open-metadata.org"),  # already the derived email
        _user("u2", "demo-owner", "demo-owner@openlakeforge.invalid"),  # the demo seed, made by an admin
        _user("u3", "grace", "grace@example.com", owns=[{"id": "table"}]),  # self-registered, owns assets
    ]
    client = FakeClient(users, {"u1": "ada", "u2": "admin", "u3": "grace"})

    assert _signin_emails.repair_signin_emails(cast(OpenMetadataClient, client)) == []
    assert client.writes == []
