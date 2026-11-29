"""The local demo seeding of OpenMetadata users and Group teams, against an in-memory server."""

from __future__ import annotations

import contextlib
import json
import threading
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import yaml
from openlakeforge_core import load_governance_lakehouse_document
from openlakeforge_services.openmetadata import OpenMetadataClient, OpenMetadataError

from olf.infra.openmetadata import _demo_seed

REPO = Path(__file__).resolve().parents[4]
# Keys 1.13.6 accepts (api/teams/createUser.json, createTeam.json, additionalProperties false), checked offline.
CREATE_USER_KEYS = {
    "name", "description", "displayName", "externalId", "scimUserName", "email", "timezone", "isBot", "botName",
    "isAdmin", "profile", "teams", "roles", "personas", "defaultPersona", "authenticationMechanism",
    "createPasswordType", "password", "confirmPassword", "domains",
}  # fmt: skip
CREATE_TEAM_KEYS = {
    "teamType", "name", "email", "displayName", "externalId", "description", "profile", "parents", "children",
    "users", "defaultRoles", "defaultPersona", "owners", "isJoinable", "policies", "domains",
}  # fmt: skip


class _Server(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.entities: dict[tuple[str, str], dict] = {}
        self.writes: list[tuple[str, str, object]] = []


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *_args: object) -> None:
        pass

    def _reply(self, status: int, body: object) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _body(self) -> object:
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def do_GET(self) -> None:  # noqa: N802
        _, _, _, collection, _, name = urlsplit(self.path).path.split("/")
        entity = self.server.entities.get((collection, unquote(name)))
        self._reply(200 if entity else 404, entity or {})

    def do_POST(self) -> None:  # noqa: N802
        collection = urlsplit(self.path).path.split("/")[3]
        body = self._body()
        assert isinstance(body, dict)
        allowed = CREATE_USER_KEYS if collection == "users" else CREATE_TEAM_KEYS
        assert set(body) <= allowed, set(body) - allowed
        entity = dict(body, id=str(uuid.uuid4()))
        if collection == "teams":
            entity["users"] = [{"id": i, "type": "user"} for i in body.get("users", [])]
        self.server.entities[(collection, body["name"])] = entity
        self.server.writes.append(("POST", collection, body))
        self._reply(201, entity)

    def do_PATCH(self) -> None:  # noqa: N802
        team_id = urlsplit(self.path).path.split("/")[-1]
        operations = self._body()
        assert isinstance(operations, list)
        team = next(e for (c, _), e in self.server.entities.items() if c == "teams" and e["id"] == team_id)
        team["users"] += [op["value"] for op in operations]
        self.server.writes.append(("PATCH", "teams", operations))
        self._reply(200, team)


@contextlib.contextmanager
def _om() -> Iterator[tuple[_Server, OpenMetadataClient]]:
    server = _Server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server, OpenMetadataClient(server.url, token="t")
    finally:
        server.shutdown()
        server.server_close()


SEED = _demo_seed.DemoSeed(
    users=(_demo_seed.DemoUser("u1", "U1"), _demo_seed.DemoUser("u2", "U2")),
    teams=(_demo_seed.DemoTeam("ops", "Ops", ("u1", "u2")),),
)


def test_seeding_creates_users_and_a_group_team_with_its_members_then_makes_no_write() -> None:
    with _om() as (server, client):
        assert _demo_seed.seed_demo_teams(client, SEED) == 3
        team = server.entities[("teams", "ops")]
        assert team["teamType"] == "Group"
        assert {m["id"] for m in team["users"]} == {server.entities[("users", n)]["id"] for n in ("u1", "u2")}

        server.writes.clear()
        assert _demo_seed.seed_demo_teams(client, SEED) == 0
        assert server.writes == []


def test_a_present_team_missing_a_member_is_completed_not_recreated() -> None:
    with _om() as (server, client):
        _demo_seed.seed_demo_teams(client, SEED)
        server.entities[("teams", "ops")]["users"].pop()
        server.writes.clear()

        assert _demo_seed.seed_demo_teams(client, SEED) == 1
        assert [kind for kind, *_ in server.writes] == ["PATCH"]
        assert len(server.entities[("teams", "ops")]["users"]) == 2


def test_an_existing_team_that_is_not_a_group_is_refused() -> None:
    with _om() as (server, client):
        _demo_seed.seed_demo_teams(client, SEED)
        server.entities[("teams", "ops")]["teamType"] = "Department"

        with pytest.raises(OpenMetadataError, match="Group"):
            _demo_seed.seed_demo_teams(client, SEED)


def test_a_project_without_the_demo_file_seeds_nothing(tmp_path: Path) -> None:
    with _om() as (server, client):
        _demo_seed.seed_demo_owners(client, tmp_path)
        assert server.writes == []


def test_a_team_member_the_file_does_not_declare_is_an_error(tmp_path: Path) -> None:
    (tmp_path / _demo_seed.DEMO_FILE).write_text(
        yaml.safe_dump({"kind": "LocalDemoTeams", "users": [], "teams": [{"name": "t", "members": ["ghost"]}]})
    )
    with pytest.raises(OpenMetadataError, match="ghost"):
        _demo_seed.load_demo_seed(tmp_path / _demo_seed.DEMO_FILE)


def test_every_user_and_team_the_demo_governance_names_is_seeded() -> None:
    seed = _demo_seed.load_demo_seed(REPO / "lakehouse_code" / _demo_seed.DEMO_FILE)
    document = load_governance_lakehouse_document(REPO / "lakehouse_code" / "governance.yml")
    refs: set[tuple[str, str]] = set()
    for domain in document["domains"]:
        entries = [domain, *domain.get("products", [])]
        for entry in entries:
            for ref in [entry.get("owner"), *entry.get("experts", []), *entry.get("reviewers", [])]:
                if ref:
                    refs.add((ref["type"], ref["ref"]))
    assert refs
    seeded = {("user", u.name) for u in seed.users} | {("team", t.name) for t in seed.teams}
    assert refs <= seeded
