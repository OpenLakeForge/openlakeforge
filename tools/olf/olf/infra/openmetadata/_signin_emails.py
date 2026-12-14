"""Repair the people OpenMetadata's own sign-in locks out over their email (#1397).

Up to 0.8.0-beta.1 the platform API registered a person it saw first through the portal or CLI with the
token's email. OpenMetadata's sign-in derives `<name>@<principalDomain>` and refuses a user stored with
another ("Account already exists"), and it never updates a stored email (1.13.6 `UserUpdater` keeps the
original). So such a user is deleted and created again with the derived email, keeping its roles and teams.

Only GitHub sign-in is repaired: a GitHub login never holds an `@`, so the derived email is certain, whereas
another issuer's email-form claim is the email itself and the stored one may be right. Only users that
registered themselves are touched: demo, bot and admin-made users keep their emails. A user with state the
re-creation cannot carry (assets, follows, personas, domains, a profile) is left for an administrator.
"""

from __future__ import annotations

from collections.abc import Mapping

from openlakeforge_services.openmetadata import OpenMetadataClient

from olf.common import log

# Every User field OpenMetadata 1.13.6 lists (UserResource.FIELDS); each but roles and teams is state a
# re-created user would lose, so any of them set rules the user out.
_KEPT = ("roles", "teams")
# Plain User fields CreateUser also takes, carried over as they are.
_COPIED = ("displayName", "description", "timezone")
_LOST = ("owns", "follows", "domains", "personas", "defaultPersona", "personaPreferences", "profile")


def _signs_in_with_github(environ: Mapping[str, str] | None) -> bool:
    from olf.common import config
    from olf.common.profile import load_deployment_profile
    from olf.infra.openmetadata._role_sync import deployment_profile_path

    path = deployment_profile_path(environ)
    if not path.is_file():
        return False
    identity = load_deployment_profile(path, distribution_root=config.distribution_root(environ=environ)).identity
    return identity is not None and identity.github is not None


def repair_signin_emails(client: OpenMetadataClient, environ: Mapping[str, str] | None = None) -> list[str]:
    """Recreate every self-registered user whose email is not the one sign-in derives; the names repaired."""
    if not _signs_in_with_github(environ):
        return []
    domain = client.request("GET", "/api/v1/system/config/authorizer")["principalDomain"]
    repaired: list[str] = []
    for user in client.list_entities("/api/v1/users", {"fields": ",".join(_KEPT + _LOST), "isBot": "false"}):
        name = str(user["name"])
        email = f"{name}@{domain}".lower()
        if str(user.get("email", "")).lower() == email:
            continue
        # The first version's author is its creator: the person themself for a self-registration.
        if client.request("GET", f"/api/v1/users/{user['id']}/versions/0.1").get("updatedBy") != name:
            continue
        if held := [field for field in _LOST if user.get(field)]:
            log.warn(
                f"OpenMetadata user '{name}' cannot sign in (its email is not {email}) and has {', '.join(held)},"
                " which re-creating it would lose; an administrator must re-create it."
            )
            continue
        roles = user.get("roles") or []
        teams = user.get("teams") or []
        # Logged first: if the re-creation fails, this line is the record of what to restore.
        log.step(
            f"Re-creating OpenMetadata user '{name}' as {email}, with roles "
            f"{[r.get('name') for r in roles]} and teams {[t.get('name') for t in teams]}."
        )
        client.request("DELETE", f"/api/v1/users/{user['id']}", params={"hardDelete": "true"})
        client.request(
            "POST",
            "/api/v1/users",
            json_body={
                "name": name,
                "email": email,
                "roles": [role["id"] for role in roles],
                "teams": [team["id"] for team in teams],
                **{field: user[field] for field in _COPIED if user.get(field)},
            },
            ok_statuses=(200, 201),
        )
        repaired.append(name)
    return repaired
