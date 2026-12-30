from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from olf.common.profile import GitHubOAuthRef, GitHubSpec
from olf.infra import k8s
from olf.infra.openmetadata import _role_sync
from olf.infra.openmetadata import role_sync_script as script

GITHUB = GitHubSpec(
    organization="acme",
    teams={"platform-admin": ("admins",), "data-engineer": ("eng",), "analyst": ("analysts",), "viewer": ("eng",)},
    oauth_app_secret_ref=GitHubOAuthRef(name="github-app"),
)


class FakeOpenMetadata:
    """In-memory users; records PATCHes so tests assert the resulting state, not the calls."""

    def __init__(self, users: list[dict]) -> None:
        self.users = {u["id"]: u for u in users}

    def __call__(self, method: str, url: str, token: str, body=None, content_type: str = ""):
        if "/roles/name/" in url:
            return {"id": "role-ds"}, ""
        if method == "GET":
            return {"data": list(self.users.values()), "paging": {}}, ""
        user = self.users[url.rsplit("/", 1)[1]]
        assert content_type == "application/json-patch+json"
        for op in body:
            if op["path"] == "/isAdmin":
                user["isAdmin"] = op["value"]
            else:
                names = {"role-ds": "DataSteward"}
                user["roles"] = [{"id": r["id"], "name": names.get(r["id"], "Other")} for r in op["value"]]
        return {}, ""


def _user(name: str, *, admin: bool = False, write: bool = False, bot: bool = False) -> dict:
    roles = [{"id": "role-ds", "name": "DataSteward"}] if write else []
    return {"id": f"id-{name}", "name": name, "isAdmin": admin, "isBot": bot, "roles": roles}


def test_reconcile_grants_demotes_and_revokes() -> None:
    om = FakeOpenMetadata(
        [
            _user("alice"),  # promoted
            _user("bob", admin=True),  # moved to analysts: demoted
            _user("carol", write=True),  # left every team: revoked
            _user("dave", write=True),  # stays data-engineer
            _user("admin", admin=True),  # local admin: untouched
            _user("ingestion-bot", admin=True, bot=True),
        ]
    )
    held = {"alice": "platform-admin", "bob": "analyst", "dave": "data-engineer"}

    changed = script.reconcile("http://om", "t", held, om)

    assert sorted(changed) == ["alice", "bob", "carol"]
    state = {u["name"]: (u["isAdmin"], [r["name"] for r in u["roles"]]) for u in om.users.values()}
    assert state == {
        "alice": (True, []),
        "bob": (False, []),
        "carol": (False, []),
        "dave": (False, ["DataSteward"]),
        "admin": (True, []),
        "ingestion-bot": (True, []),
    }
    assert script.reconcile("http://om", "t", held, om) == []  # converged: a second run changes nothing


def test_team_roles_takes_the_highest_role_and_follows_pagination() -> None:
    pages = {
        "https://gh/orgs/acme/teams/admins/teams?per_page=1": ([], ""),
        "https://gh/orgs/acme/teams/eng/teams?per_page=1": ([], ""),
        "https://gh/orgs/acme/teams/admins/members?per_page=100": ([{"login": "Alice"}], ""),
        "https://gh/orgs/acme/teams/eng/members?per_page=100": (
            [{"login": "alice"}, {"login": "Bob"}],
            '<https://gh/page2>; rel="next"',
        ),
        "https://gh/page2": ([{"login": "Carol"}], ""),
    }
    teams = {"platform-admin": ["admins"], "viewer": ["eng"], "data-engineer": []}

    http = lambda _m, url, _t, *_a: pages[url]  # noqa: E731
    precedence = ["platform-admin", "data-engineer", "analyst", "viewer"]

    held = script.team_roles("https://gh", "tok", "acme", teams, precedence, http)

    assert held == {"alice": "platform-admin", "bob": "viewer", "carol": "viewer"}
    # The order comes from the caller, not the script: reversed, alice's two teams resolve the other way.
    assert script.team_roles("https://gh", "tok", "acme", teams, precedence[::-1], http)["alice"] == "viewer"


def test_a_mapped_team_with_child_teams_stops_the_sync() -> None:
    def http(_method: str, url: str, _token: str, *_a):
        assert url.endswith("/teams?per_page=1"), "members must not be read for a parent team"
        return [{"slug": "interns"}], ""

    with pytest.raises(SystemExit, match="map direct teams only; admins has child teams"):
        script.team_roles("https://gh", "tok", "acme", {"platform-admin": ["admins"]}, ["platform-admin"], http)


def test_app_jwt_is_a_verifiable_rs256_token() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()

    head, claims, signature = script._app_jwt("123", pem, now=1000).split(".")

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    def pad(part: str) -> bytes:
        import base64

        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    key.public_key().verify(pad(signature), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    assert json.loads(pad(claims)) == {"iat": 940, "exp": 1540, "iss": "123"}


def test_installation_token_mints_from_the_org_installation() -> None:
    calls: list[tuple[str, str]] = []

    def http(method: str, url: str, _token: str, *_a):
        calls.append((method, url))
        return ({"id": 7} if method == "GET" else {"token": "inst"}), ""

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()

    assert script.installation_token("https://gh", "acme", "1", pem, http) == "inst"
    assert calls == [
        ("GET", "https://gh/orgs/acme/installation"),
        ("POST", "https://gh/app/installations/7/access_tokens"),
    ]


def test_main_names_what_is_missing_without_leaking_values() -> None:
    with pytest.raises(SystemExit) as exc:
        script.main({"GITHUB_ORG": "acme", "OM_JWT": "secret-token"})
    assert "APP_ID" in str(exc.value)
    assert "secret-token" not in str(exc.value)


def test_manifests_carry_secret_references_not_values() -> None:
    configmap, cronjob = _role_sync.role_sync_manifests(
        GITHUB,
        image="img@sha256:x",
        namespace="olf-system",
        om_url="http://openmetadata:8585",
        precedence=["platform-admin", "data-engineer", "analyst", "viewer"],
    )

    assert "def reconcile" in configmap["data"]["role_sync.py"]
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    env = {e["name"]: e for e in pod["containers"][0]["env"]}
    assert env["PRIVATE_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "github-app", "key": "private-key"}
    assert env["OM_JWT"]["valueFrom"]["secretKeyRef"]["key"] == "OPENMETADATA_AUTOMATION_JWT"
    assert env["GITHUB_API"]["value"] == "https://api.github.com"
    assert json.loads(env["ROLE_TEAMS"]["value"])["data-engineer"] == ["eng"]
    assert json.loads(env["ROLE_PRECEDENCE"]["value"])[0] == "platform-admin"
    assert cronjob["spec"]["schedule"] == "*/5 * * * *"
    assert cronjob["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"] == {
        "openlakeforge.io/job": "openmetadata-role-sync"
    }


def test_enterprise_host_selects_its_api_prefix() -> None:
    assert _role_sync.github_api("ghe.example.com") == "https://ghe.example.com/api/v3"


@pytest.mark.parametrize("host", [None, "github.com"])
def test_github_dot_com_uses_the_api_subdomain(host: str | None) -> None:
    assert _role_sync.github_api(host) == "https://api.github.com"


_READ_ERROR = "<the read fails>"


def _apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identity,
    app_id: str | None,
    bot: str | None = "jwt",
    sso: bool = True,
) -> tuple[str, list[dict]]:
    applied: list[dict] = []
    (tmp_path / "openlakeforge.yaml").write_text("")
    monkeypatch.setenv("OPENLAKEFORGE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "olf.common.profile.load_deployment_profile", lambda *_a, **_k: SimpleNamespace(identity=identity)
    )
    monkeypatch.setattr(k8s, "apply_manifest", lambda manifest, **_kwargs: applied.append(manifest))

    def secret(name: str, *_args: object, missing_ok: bool = False, **_kwargs: object) -> str:
        value = bot if name == _role_sync.AUTOMATION_BOT else app_id
        if value == _READ_ERROR:
            raise k8s.KubectlError("Unable to connect to the server")
        if value is None:
            if missing_ok:  # kubectl --ignore-not-found prints nothing
                return ""
            raise k8s.KubectlError("not found")
        return value

    monkeypatch.setattr(k8s, "secret_value", secret)
    monkeypatch.setattr(k8s, "configmap_data", lambda *_a, **_k: {} if sso else None)
    return _role_sync.apply_role_sync("olf-system", om_url="http://om"), applied


def test_no_sync_without_a_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_PROJECT_ROOT", str(tmp_path))
    assert "no Deployment Profile" in _role_sync.apply_role_sync("olf-system", om_url="http://om")


@pytest.mark.parametrize("identity", [None, SimpleNamespace(github=None)])  # authentication off; issuer external
def test_no_sync_for_auth_off_or_external_issuer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: object
) -> None:
    message, applied = _apply(tmp_path, monkeypatch, identity, "1")
    assert "no role sync" in message
    assert applied == []


def test_no_sync_for_a_hand_made_oauth_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    message, applied = _apply(tmp_path, monkeypatch, SimpleNamespace(github=GITHUB), None)
    assert "app-id" in message
    assert applied == []


def test_the_role_sync_pod_passes_pod_security_restricted() -> None:
    _, cronjob = _role_sync.role_sync_manifests(
        GITHUB, image="img@sha256:x", namespace="olf-system", om_url="http://om:8585", precedence=["viewer"]
    )

    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    container = pod["containers"][0]["securityContext"]
    assert pod["securityContext"]["runAsNonRoot"] is True and pod["securityContext"]["runAsUser"] > 0
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert container["runAsNonRoot"] is True and container["allowPrivilegeEscalation"] is False
    assert container["capabilities"] == {"drop": ["ALL"]}


def test_the_profile_is_read_from_the_named_deployment_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On activation the project root is a frozen revision with no profile; the contract environment names it."""
    profile = tmp_path / "project" / "openlakeforge.yaml"
    profile.parent.mkdir()
    profile.write_text("")
    seen: list[Path] = []
    monkeypatch.setattr(
        "olf.common.profile.load_deployment_profile",
        lambda path, **_k: seen.append(Path(path)) or SimpleNamespace(identity=None),
    )
    environ = {"OPENLAKEFORGE_PROJECT_ROOT": str(tmp_path / "revision"), "OLF_DEPLOYMENT_PROFILE": str(profile)}

    assert "does not sign in with GitHub" in _role_sync.apply_role_sync(
        "olf-system", om_url="http://om", environ=environ
    )
    assert seen == [profile]


def test_no_sync_without_the_automation_bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A CronJob reading a Secret that does not exist would never start (#1819)."""
    message, applied = _apply(tmp_path, monkeypatch, SimpleNamespace(github=GITHUB), "1", bot=None)
    assert "automation bot" in message
    assert applied == []


def test_no_sync_with_the_bot_but_without_sign_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    message, applied = _apply(tmp_path, monkeypatch, SimpleNamespace(github=GITHUB), "1", sso=False)
    assert "does not sign in through the issuer" in message
    assert applied == []


def test_a_failed_read_of_the_bot_secret_fails_instead_of_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an absent Secret means no bot; a read that fails must not silently leave the CronJob unapplied."""
    with pytest.raises(k8s.KubectlError):
        _apply(tmp_path, monkeypatch, SimpleNamespace(github=GITHUB), "1", bot=_READ_ERROR)


def test_github_issuer_applies_the_script_and_the_cronjob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, applied = _apply(tmp_path, monkeypatch, SimpleNamespace(github=GITHUB), "1")
    assert [m["kind"] for m in applied] == ["ConfigMap", "CronJob"]


def test_request_retries_a_refused_connection_but_not_an_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib
    import io
    import urllib.error
    import urllib.request

    refused = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
    unauthorized = urllib.error.HTTPError("http://x", 401, "no", None, None)  # type: ignore[arg-type]
    outcomes: list = []
    calls: list[int] = []

    def urlopen(*_args, **_kwargs):
        calls.append(1)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1]  # the last outcome repeats
        if isinstance(outcome, Exception):
            raise outcome
        response = io.BytesIO(outcome)
        response.headers = {}  # type: ignore[attr-defined]
        return contextlib.closing(response)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(script.time, "sleep", lambda _s: None)

    outcomes[:] = [refused, b'{"ok": true}']
    assert script._request("POST", "http://x/a", "t", {})[0] == {"ok": True}
    assert len(calls) == 2

    calls.clear()
    outcomes[:] = [unauthorized, b"{}"]
    with pytest.raises(SystemExit, match="HTTP 401"):
        script._request("GET", "http://x/a", "t")
    assert len(calls) == 1

    calls.clear()
    outcomes[:] = [refused]
    with pytest.raises(SystemExit, match="URLError"):
        script._request("GET", "http://x/a", "t")
    assert len(calls) == 10
