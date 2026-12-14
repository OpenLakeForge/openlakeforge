"""Repair the people OpenMetadata's own sign-in locks out over their email (#1397).

Up to 0.8.0-beta.1 the platform API registered a person it saw first through the portal or CLI with the
token's email. OpenMetadata's sign-in derives `<name>@<principalDomain>` and refuses a user stored with
another ("Account already exists"), and it never updates a stored email (1.13.6 `UserUpdater` keeps the
original). So such a user is deleted and created again with the derived email, keeping its roles and teams.
Only users that registered themselves are touched: demo, bot and admin-made users are created by an
administrator, and their emails are theirs to keep. A user that owns assets is left for an administrator.
"""

from __future__ import annotations

from openlakeforge_services.openmetadata import OpenMetadataClient

from olf.common import log


def repair_signin_emails(client: OpenMetadataClient) -> list[str]:
    """Recreate every self-registered user whose email is not the one sign-in derives; the names repaired."""
    domain = client.request("GET", "/api/v1/system/config/authorizer")["principalDomain"]
    repaired: list[str] = []
    for user in client.list_entities("/api/v1/users", {"fields": "roles,teams,owns", "isBot": "false"}):
        name = str(user["name"])
        email = f"{name}@{domain}".lower()
        if str(user.get("email", "")).lower() == email:
            continue
        # The first version's author is its creator: the person themself for a self-registration.
        if client.request("GET", f"/api/v1/users/{user['id']}/versions/0.1").get("updatedBy") != name:
            continue
        if user.get("owns"):
            log.warn(
                f"OpenMetadata user '{name}' cannot sign in (its email is not {email}) and owns assets;"
                " give them another owner and the next deploy repairs it."
            )
            continue
        client.request("DELETE", f"/api/v1/users/{user['id']}", params={"hardDelete": "true"})
        client.request(
            "POST",
            "/api/v1/users",
            json_body={
                "name": name,
                "email": email,
                "roles": [role["id"] for role in user.get("roles") or []],
                "teams": [team["id"] for team in user.get("teams") or []],
            },
            ok_statuses=(200, 201),
        )
        log.step(f"Repaired OpenMetadata user '{name}': its email is now {email}, so it can sign in.")
        repaired.append(name)
    return repaired
