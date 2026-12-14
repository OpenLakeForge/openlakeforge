"""The native single sign-on check: a redirect-only login through Dex and the stub, and the mapped Superset role."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from olf.infra.e2e import _native_sso as native_sso
from olf.infra.e2e._shell import E2EError

DEX, STUB, TOOL = "auth.olf.localhost", "github-stub.olf-system.svc", "superset.olf.localhost"


def _hop(url: str, location: str = "") -> Any:
    return SimpleNamespace(url=url, headers={"Location": location} if location else {})


def _reply(url: str, history: list[Any], status: int = 200) -> Any:
    return SimpleNamespace(url=url, history=history, status_code=status, headers={})


CHAIN = [_hop(f"https://{TOOL}/login/"), _hop(f"https://{DEX}/auth"), _hop(f"https://{STUB}/login/oauth/authorize")]


def test_a_redirect_only_login_through_dex_and_the_stub_passes() -> None:
    reply = _reply(f"https://{TOOL}/superset/welcome/", CHAIN)
    native_sso.require_single_sign_on("Superset", reply, tool_host=TOOL, through=(DEX, STUB))


@pytest.mark.parametrize(
    "reply",
    [
        _reply(f"https://{DEX}/auth/github", CHAIN[:2]),  # stopped on a Dex page
        _reply(f"https://{TOOL}/superset/welcome/", CHAIN[:1]),  # never went through Dex: no sign-in was tested
        _reply(f"https://{TOOL}/login/", CHAIN),  # back at the tool's own sign-in page
        _reply(f"https://{TOOL}/superset/welcome/", CHAIN, status=403),
    ],
)
def test_a_login_that_stops_or_skips_the_issuer_fails(reply: Any) -> None:
    with pytest.raises(E2EError):
        native_sso.require_single_sign_on("Superset", reply, tool_host=TOOL, through=(DEX, STUB))


def test_the_id_token_is_found_in_a_redirect_query_or_fragment() -> None:
    query = _reply("https://om/auth/callback?id_token=abc", [])
    fragment = _reply("https://om/", [_hop("https://om/callback", "https://om/auth/callback#id_token=xyz&name=a")])
    assert native_sso.id_token_from(query) == "abc"
    assert native_sso.id_token_from(fragment) == "xyz"
    assert native_sso.id_token_from(_reply("https://om/", [])) is None


def _browser(dashboard: list[str] | None, dataset: list[str] | None) -> Any:
    """Superset's `_info` replies; None is its 403 to a role without any permission on the resource."""

    def get(url: str, **_: Any) -> Any:
        permissions = dashboard if "/dashboard/" in url else dataset
        status = 403 if permissions is None else 200
        return SimpleNamespace(status_code=status, json=lambda: {"permissions": permissions}, text="")

    return SimpleNamespace(get=get)


@pytest.mark.parametrize(
    ("grant", "dashboard", "dataset"),
    [
        ("Gamma", ["can_read", "can_write"], ["can_read"]),
        ("read-only", ["can_read"], ["can_read"]),
        ("read-only", ["can_read"], None),  # olf_viewer: Superset refuses its dataset _info
        ("Alpha", ["can_read", "can_write"], ["can_read", "can_write"]),
    ],
)
def test_the_mapped_superset_role_passes(grant: str, dashboard: list[str], dataset: list[str] | None) -> None:
    native_sso.check_superset_role("someone", grant, _browser(dashboard, dataset), "https://superset")


@pytest.mark.parametrize(
    ("grant", "dashboard", "dataset"),
    [
        ("Gamma", ["can_read", "can_write"], ["can_read", "can_write"]),  # an analyst given Alpha
        ("read-only", ["can_read", "can_write"], ["can_read"]),  # a viewer given Gamma
        ("Gamma", [], []),  # the no-access role: refusals alone must not pass
        ("read-only", None, None),  # refused even dashboards
    ],
)
def test_a_role_superset_did_not_map_fails(grant: str, dashboard: list[str] | None, dataset: list[str] | None) -> None:
    with pytest.raises(E2EError):
        native_sso.check_superset_role("someone", grant, _browser(dashboard, dataset), "https://superset")
