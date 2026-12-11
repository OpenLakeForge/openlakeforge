"""Demo seeding: the OpenMetadata users and Group teams the bundled demo's `governance.yml` names.

`MetadataReconciler.resolve_reference` never creates a user or team, so a deploy whose descriptors name owners
fails on a fresh stack where nobody exists yet. This step runs before the governance deploy, on any provider, and
creates what `lakehouse_code/local-demo-teams.yml` lists, only when the project ships that file (#1823). Real
projects ship no such file and create their teams in OpenMetadata or their identity provider.

It lives beside the bootstrap because that is where local stack setup already prepares OpenMetadata, and it needs
the same admin client. It reads before it writes, so a repeat run makes no request that changes anything.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from openlakeforge_services.openmetadata import OpenMetadataClient, OpenMetadataError

from olf.common import log
from olf.infra.openmetadata._bootstrap import new_admin_password

DEMO_FILE = "local-demo-teams.yml"
_KIND = "LocalDemoTeams"
_EMAIL_DOMAIN = "openlakeforge.invalid"


@dataclass(frozen=True)
class DemoUser:
    name: str
    display_name: str


@dataclass(frozen=True)
class DemoTeam:
    name: str
    display_name: str
    members: tuple[str, ...]


@dataclass(frozen=True)
class DemoSeed:
    users: tuple[DemoUser, ...]
    teams: tuple[DemoTeam, ...]


def _names(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise OpenMetadataError(f"{where} must be a list of names")
    return tuple(value)


def load_demo_seed(path: Path) -> DemoSeed:
    document = yaml.safe_load(path.read_text())
    if not isinstance(document, Mapping) or document.get("kind") != _KIND:
        raise OpenMetadataError(f"{path}: kind must be {_KIND!r}")
    unexpected = sorted(set(document) - {"apiVersion", "kind", "users", "teams"})
    if unexpected:
        raise OpenMetadataError(f"{path}: must not contain {unexpected!r}")
    users = tuple(
        DemoUser(str(entry["name"]), str(entry.get("displayName") or entry["name"]))
        for entry in document.get("users") or []
    )
    known = {user.name for user in users}
    teams = []
    for entry in document.get("teams") or []:
        members = _names(entry.get("members", []), f"{path}: team {entry.get('name')!r} members")
        missing = [member for member in members if member not in known]
        if missing:
            raise OpenMetadataError(f"{path}: team {entry['name']!r} lists {missing!r}, which `users` does not declare")
        teams.append(DemoTeam(str(entry["name"]), str(entry.get("displayName") or entry["name"]), members))
    return DemoSeed(users, tuple(teams))


def _get(client: OpenMetadataClient, collection: str, name: str, fields: str = "") -> Mapping[str, Any] | None:
    entity = client.request(
        "GET",
        f"/api/v1/{collection}/name/{urllib.parse.quote(name, safe='')}",
        params={"fields": fields} if fields else None,
        ok_statuses=(200, 404),
    )
    return entity if entity.get("id") else None


def user_body(user: DemoUser) -> dict[str, Any]:
    """A `CreateUser` (1.13.6): `name` and `email` are required and no other key is accepted.

    Under basic login the default `USER_CREATE` mails an invitation, which a stack without an SMTP server
    cannot send; `ADMIN_CREATE` takes a password instead. It is generated and dropped, so the demo user has no
    sign-in, and under SSO the server ignores it.
    """
    password = new_admin_password()
    return {
        "name": user.name,
        "displayName": user.display_name,
        "email": f"{user.name}@{_EMAIL_DOMAIN}",
        "createPasswordType": "ADMIN_CREATE",
        "password": password,
        "confirmPassword": password,
    }


def team_body(team: DemoTeam, user_ids: Sequence[str]) -> dict[str, Any]:
    """A `CreateTeam` (1.13.6): `teamType` Group, because only a Group (or a user) may own an entity."""
    return {"name": team.name, "displayName": team.display_name, "teamType": "Group", "users": list(user_ids)}


def seed_demo_teams(client: OpenMetadataClient, seed: DemoSeed) -> int:
    """Create the missing users, then the missing teams, then add members a present team lacks. Returns the writes."""
    writes = 0
    ids: dict[str, str] = {}
    for user in seed.users:
        found = _get(client, "users", user.name)
        if found is None:
            client.request("POST", "/api/v1/users", json_body=user_body(user), ok_statuses=(200, 201))
            writes += 1
            found = _get(client, "users", user.name)
            if found is None:
                raise OpenMetadataError(f"OpenMetadata did not keep the demo user {user.name!r}.")
        ids[user.name] = str(found["id"])
    for team in seed.teams:
        member_ids = [ids[member] for member in team.members]
        found = _get(client, "teams", team.name, "users")
        if found is None:
            client.request("POST", "/api/v1/teams", json_body=team_body(team, member_ids), ok_statuses=(200, 201))
            writes += 1
            continue
        if found.get("teamType") != "Group":
            raise OpenMetadataError(
                f"team {team.name!r} exists with teamType {found.get('teamType')!r}; the demo needs a Group team."
            )
        held = {member["id"] for member in found.get("users") or []}
        operations = [
            {"op": "add", "path": "/users/-", "value": {"id": member_id, "type": "user"}}
            for member_id in member_ids
            if member_id not in held
        ]
        if operations:
            client.request(
                "PATCH",
                f"/api/v1/teams/{found['id']}",
                json_body=operations,
                content_type="application/json-patch+json",
            )
            writes += 1
    return writes


def seed_demo_owners(client: OpenMetadataClient, code_root: Path) -> None:
    """Seed the local demo people when the project carries `local-demo-teams.yml`; otherwise do nothing."""
    path = code_root / DEMO_FILE
    if not path.is_file():
        log.info(f"No {DEMO_FILE} in the project: not seeding demo owners.")
        return
    seed = load_demo_seed(path)
    writes = seed_demo_teams(client, seed)
    log.info(
        f"Local demo owners: {len(seed.users)} user(s), {len(seed.teams)} Group team(s), "
        + (f"{writes} created or completed." if writes else "already in place.")
    )
