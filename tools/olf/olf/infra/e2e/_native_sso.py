"""Single sign-on into Superset's and OpenMetadata's own logins (ADR 0014).

One browser signs in at the perimeter, then opens each tool's own login. That login must run through Dex and GitHub
on redirects alone and land signed in on the tool: a page answering on the way (Dex's connector or approval page,
the tool's password form) would be a second login. The stub answers GitHub's authorize page at once, as GitHub does
for a person still signed in there; that GitHub skips the page while its session lasts is GitHub's own behaviour.

Superset must then apply the role the model maps (`identity-service-permissions.md`, permission matrix): it maps
native roles from the token at each login. OpenMetadata's roles come from the role sync, which reads GitHub through a
GitHub App the stub does not serve, so only its sign-in and the person it names are checked.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import requests

from olf.common import log
from olf.infra.e2e._identity_github import REQUEST_TIMEOUT
from olf.infra.e2e._shell import E2EError

GOVERNANCE_REF = "shared/governance_service"
# Superset native role behind each `reporting` grant -> may it write dashboards, may it write datasets.
SUPERSET_WRITES = {
    "Admin": (True, True),
    "Alpha": (True, True),
    "Gamma": (True, False),
    "read-only": (False, False),
}
_JSON = {"Accept": "application/json"}


def require_single_sign_on(tool: str, reply: requests.Response, *, tool_host: str, through: tuple[str, ...]) -> None:
    """`reply` ended on `tool_host` and got there on redirects alone, through every host of `through`."""
    hops = [urlsplit(r.url).hostname for r in reply.history]
    landed = urlsplit(reply.url)
    missing = [host for host in through if host not in hops]
    if reply.status_code >= 400 or landed.hostname != tool_host or missing:
        raise E2EError(
            f"{tool}'s own login did not end signed in on {tool_host} through {', '.join(through)}: "
            f"HTTP {reply.status_code} at {reply.url}, hops {hops}"
        )
    if landed.path.rstrip("/").endswith(("/login", "/signin")):
        raise E2EError(f"{tool}'s own login stopped at its sign-in page {reply.url}: a second login")


def id_token_from(reply: requests.Response) -> str | None:
    """The ID token OpenMetadata hands its UI after the callback, from the query or fragment of any hop."""
    for hop in (*reply.history, reply):
        url = urlsplit(hop.headers.get("Location") or hop.url)
        for part in (url.query, url.fragment):
            if token := parse_qs(part).get("id_token"):
                return token[0]
    return None


def _permissions(browser: requests.Session, base: str, resource: str) -> list[str]:
    query = quote("(keys:!(permissions))")
    reply = browser.get(f"{base}/api/v1/{resource}/_info?q={query}", headers=_JSON, timeout=REQUEST_TIMEOUT)
    if reply.status_code == 403:  # a role with no permission on the resource at all, as the viewer on datasets
        return []
    if reply.status_code != 200:
        raise E2EError(f"Superset {resource} permissions: HTTP {reply.status_code} {reply.text[:200]}")
    return list(reply.json().get("permissions", []))


def check_superset_role(role: str, grant: str, browser: requests.Session, base: str) -> None:
    dashboards, datasets = _permissions(browser, base, "dashboard"), _permissions(browser, base, "dataset")
    if "can_read" not in dashboards:
        raise E2EError(f"{role} signed in to Superset but may not read dashboards: {dashboards}")
    want_dashboard, want_dataset = SUPERSET_WRITES[grant]
    if ("can_write" in dashboards, "can_write" in datasets) != (want_dashboard, want_dataset):
        raise E2EError(
            f"{role} holds Superset's {grant} grant, which writes dashboards={want_dashboard} and "
            f"datasets={want_dataset}; Superset gave dashboards {dashboards}, datasets {datasets}"
        )


def check_openmetadata_person(login: str, browser: requests.Session, reply: requests.Response, base: str) -> None:
    token = id_token_from(reply)
    headers = _JSON | ({"Authorization": f"Bearer {token}"} if token else {})
    me = browser.get(f"{base}/api/v1/users/loggedInUser", headers=headers, timeout=REQUEST_TIMEOUT)
    name = me.json().get("name", "") if me.status_code == 200 else ""
    if name.lower() != login.lower():
        raise E2EError(
            f"OpenMetadata after its own login (token {'found' if token else 'not found'} in the redirects): "
            f"loggedInUser HTTP {me.status_code} {me.text[:200]}; expected {login}"
        )


def check_native_sso(
    identity: Mapping[str, Any],
    routes: Mapping[str, str],
    stage: str,
    logins: Mapping[str | None, str],
    sign_in: Callable[[str, str], tuple[requests.Session, requests.Response]],
    *,
    portal: str,
    stub: str,
) -> None:
    grants = identity["roles"]["grants"]
    dex = urlsplit(identity["issuer_url"]).hostname or ""
    superset = routes.get(f"stage/{stage}/reporting", "").rstrip("/")
    openmetadata = routes.get(GOVERNANCE_REF, "").rstrip("/")
    for role in ("analyst", "viewer"):
        if role not in logins:
            log.info(f"Skipping native single sign-on as {role}: the profile maps no team to it.")
            continue
        browser, _ = sign_in(portal, logins[role])
        if superset and role in grants.get("reporting", {}):
            log.step(f"Checking {role} reaches Superset on {stage} without a second login, with its mapped role...")
            reply = browser.get(f"{superset}/login/olf", timeout=REQUEST_TIMEOUT)
            require_single_sign_on("Superset", reply, tool_host=urlsplit(superset).hostname or "", through=(dex, stub))
            check_superset_role(role, grants["reporting"][role], browser, superset)
        if openmetadata and role in grants.get("governance_service", {}):
            log.step(f"Checking {role} reaches OpenMetadata without a second login...")
            reply = browser.get(
                f"{openmetadata}/api/v1/auth/login",
                params={"redirectUri": f"{openmetadata}/auth/callback"},
                timeout=REQUEST_TIMEOUT,
            )
            require_single_sign_on(
                "OpenMetadata", reply, tool_host=urlsplit(openmetadata).hostname or "", through=(dex, stub)
            )
            check_openmetadata_person(logins[role], browser, reply, openmetadata)
