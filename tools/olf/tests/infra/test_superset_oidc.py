from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
MODULE = ROOT / "infra/terraform/modules/analytics/superset"
_spec = importlib.util.spec_from_file_location("olf_superset", MODULE / "olf_superset.py")
assert _spec and _spec.loader
olf_superset = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(olf_superset)

GRANTS = yaml.safe_load((ROOT / "release/identity-roles.yaml").read_text())["grants"]["reporting"]
# Dex: `<organisation>:<team-slug>`. A bare issuer: the group named as the role.
DEX = {
    "platform-admin": ["acme:admins"],
    "data-engineer": ["acme:engineers"],
    "analyst": ["acme:analysts"],
    "viewer": ["acme:viewers"],
}
SIGN_OUT = "https://oauth2.olf.localhost/oauth2/sign_out?rd=https%3A%2F%2Folf.localhost%2Fsigned-out.html"
BARE = {role: [role] for role in DEX}


def _cfg(role_mapping: dict[str, list[str]]) -> dict[str, Any]:
    return {
        "issuer_url": "https://auth.olf.localhost/",
        "client_id": "superset",
        "scope": "openid email profile groups offline_access",
        "role_claim": "groups",
        "role_mapping": role_mapping,
        "grants": GRANTS,
        "sign_out_url": SIGN_OUT,
    }


def test_each_canonical_role_maps_to_its_native_roles() -> None:
    mapping = olf_superset.settings(_cfg(DEX), "s")["AUTH_ROLES_MAPPING"]

    assert mapping == {
        "acme:admins": ["Admin"],
        "acme:engineers": ["Alpha"],
        "acme:analysts": ["Gamma", "olf_data_access"],
        "acme:viewers": ["Public", "olf_data_access"],
    }


def test_the_mapping_follows_the_contract_claim_values_not_the_issuer() -> None:
    mapping = olf_superset.settings(_cfg(BARE), "s")["AUTH_ROLES_MAPPING"]

    assert mapping["platform-admin"] == ["Admin"]
    assert mapping["viewer"] == ["Public", "olf_data_access"]


def test_a_claim_value_shared_by_two_roles_gets_the_union() -> None:
    mapping = olf_superset.roles_mapping({"analyst": ["g"], "data-engineer": ["g"]}, GRANTS)

    assert mapping == {"g": ["Alpha", "Gamma", "olf_data_access"]}


def test_a_role_without_a_reporting_grant_maps_to_nothing() -> None:
    assert olf_superset.roles_mapping({"intruder": ["x"]}, GRANTS) == {}


def test_an_unknown_grant_fails_loudly() -> None:
    with pytest.raises(KeyError):
        olf_superset.roles_mapping({"viewer": ["g"]}, {"viewer": "Superuser"})


def test_login_goes_through_the_issuer_with_least_privilege_and_a_bounded_session() -> None:
    cfg = olf_superset.settings(_cfg(DEX), "the-secret")
    remote = cfg["OAUTH_PROVIDERS"][0]["remote_app"]

    # Without an internal_url the issuer is discovered at its public URL.
    assert remote["server_metadata_url"] == "https://auth.olf.localhost/.well-known/openid-configuration"
    assert "access_token_url" not in remote
    assert remote["client_kwargs"]["scope"] == "openid email profile groups offline_access"
    assert remote["client_secret"] == "the-secret"
    assert cfg["AUTH_USER_REGISTRATION_ROLE"] == "olf_no_access"
    assert cfg["AUTH_ROLES_SYNC_AT_LOGIN"] is True
    assert cfg["PERMANENT_SESSION_LIFETIME"] == 15 * 60
    assert cfg["SESSION_REFRESH_EACH_REQUEST"] is False
    assert cfg["LOGOUT_REDIRECT_URL"] == SIGN_OUT


INTERNAL = "http://dex.olf-system.svc.cluster.local:5556"


def test_a_deployed_issuer_sends_the_browser_public_and_the_pod_to_the_service() -> None:
    cfg = olf_superset.settings({**_cfg(DEX), "internal_url": f"{INTERNAL}/"}, "s")
    remote = cfg["OAUTH_PROVIDERS"][0]["remote_app"]

    assert remote["authorize_url"] == "https://auth.olf.localhost/auth"
    assert remote["access_token_url"] == f"{INTERNAL}/token"
    assert remote["jwks_uri"] == f"{INTERNAL}/keys"
    assert remote["userinfo_endpoint"] == f"{INTERNAL}/userinfo"
    # Without discovery these are what Authlib checks the ID token against.
    assert remote["issuer"] == "https://auth.olf.localhost"
    assert remote["id_token_signing_alg_values_supported"] == ["RS256"]
    assert "server_metadata_url" not in remote


@pytest.mark.parametrize(
    ("internal_url", "token_uri"),
    [(None, "https://auth.olf.localhost/token"), (INTERNAL, f"{INTERNAL}/token")],
)
def test_the_per_user_trino_token_is_requested_from_the_pod_and_authorized_in_the_browser(
    internal_url: str | None, token_uri: str
) -> None:
    cfg = {**_cfg(DEX), "internal_url": internal_url, "database_redirect_uri": "x"}
    client = olf_superset.trino_settings(cfg, "s")["DATABASE_OAUTH2_CLIENTS"]["Trino"]

    assert client["token_request_uri"] == token_uri
    assert client["authorization_request_uri"] == "https://auth.olf.localhost/auth"


def test_viewers_hold_the_native_read_only_role_and_anonymous_visitors_hold_nothing() -> None:
    cfg = olf_superset.settings(_cfg(DEX), "s")

    # `Public` gets Superset's read-only dashboard permissions; as the anonymous role it would
    # show them to anyone, so the anonymous role is another one, which holds no permission.
    assert cfg["PUBLIC_ROLE_LIKE"] == "Public"
    assert cfg["AUTH_ROLE_PUBLIC"] == "olf_no_access"
    assert "Public" in cfg["AUTH_ROLES_MAPPING"]["acme:viewers"]
    assert not {"Public"} & set(cfg["AUTH_ROLES_MAPPING"]["acme:analysts"] + cfg["AUTH_ROLES_MAPPING"]["acme:admins"])


def test_the_superset_module_keeps_local_login_unless_an_issuer_is_given() -> None:
    module = MODULE
    variables = (module / "variables.tf").read_text()
    oidc = variables[variables.index('variable "oidc"') :]

    assert "default = null" in oidc
    assert "var.oidc == null ? [] :" in (module / "main.tf").read_text()


def test_the_superset_client_redirects_to_the_exact_callback() -> None:
    contracts = (ROOT / "infra/terraform/environments/local/contracts.tf").read_text()

    assert '/oauth-authorized/olf",' in contracts
    assert '/api/v1/database/oauth2/",' in contracts


def test_superset_signs_visitors_in_as_admin_only_without_an_issuer() -> None:
    main = (ROOT / "infra/terraform/modules/analytics/superset/main.tf").read_text()

    assert "var.oidc != null || !var.public_admin ? [] :" in main
    assert "login_user(user)" in main


def test_logout_lands_on_a_signed_out_page_outside_the_perimeter() -> None:
    contracts = (ROOT / "infra/terraform/environments/local/contracts.tf").read_text()
    route = contracts[contracts.index('"portal/signed-out"') :].split("}", 1)[0]
    protected = contracts[contracts.index("perimeter_protected_refs =") :].split("\n", 1)[0]

    assert 'group        = ""' in route and '"/signed-out.html"' in route
    assert "signed-out" not in protected  # built from access_routes, which lacks it


def test_the_sign_in_token_names_trino_only_with_a_stage_catalog() -> None:
    plain = {"scope": "openid offline_access", "client_id": "superset"}
    assert olf_superset._sign_in_scope(plain) == "openid offline_access"

    scopes = olf_superset._sign_in_scope({**plain, "people_catalog": "lakehouse_dev"}).split()
    assert {"federated:id", "audience:server:client_id:olf-cli", "audience:server:client_id:superset"} <= set(scopes)


def test_superset_metadata_uri_carries_no_password() -> None:
    # Superset 6.1.0 prints its metadata URI with str() on a SQLAlchemy 1.4 URL when the first
    # query fails, and that keeps the password. The chart takes SQLALCHEMY_DATABASE_URI
    # verbatim, so the password must reach libpq through PGPASSWORD and never a string.
    main = (ROOT / "infra/terraform/modules/analytics/superset/main.tf").read_text()
    uri = re.search(r'name\s*=\s*"SQLALCHEMY_DATABASE_URI"\s*value\s*=\s*"([^"]+)"', main)
    assert uri, "the module must set SQLALCHEMY_DATABASE_URI so the chart does not build one with DB_PASS"

    authority = uri.group(1).split("://", 1)[1].split("@", 1)[0]
    assert ":" not in authority
    assert "pass" not in uri.group(1).lower()
    assert 'name = "PGPASSWORD"' in main
    assert re.search(r'name\s*=\s*"DB_PASS"', main) is None


def test_a_refreshed_token_expires_a_minute_early(app: Any, engine_spec: Any) -> None:
    olf_superset.install(app)

    assert engine_spec.get_oauth2_fresh_token({"token_request_uri": "u"}, "r")["expires_in"] == 240


def test_the_trino_sign_in_reuses_the_superset_client_and_keeps_shared_caches_per_user() -> None:
    cfg = {
        "issuer_url": "https://auth.olf.localhost/",
        "client_id": "superset",
        "database_redirect_uri": "https://superset-prod.olf.localhost/api/v1/database/oauth2/",
        "people_catalog": "lakehouse_prod",
    }

    out = olf_superset.trino_settings(cfg, "s")
    client = out["DATABASE_OAUTH2_CLIENTS"]["Trino"]

    assert (client["id"], client["secret"]) == ("superset", "s")
    assert client["token_request_uri"] == "https://auth.olf.localhost/token"
    assert "audience:server:client_id:olf-cli" in client["scope"].split()
    assert out["FEATURE_FLAGS"] == {
        "CACHE_QUERY_BY_USER": True,
        "CACHE_IMPERSONATION": True,
        "ALERT_REPORTS": False,
        "THUMBNAILS": False,
    }
    assert "line" in out["VIZ_TYPE_DENYLIST"]
    # Without it Superset 7 refuses the in-cluster issuer's token endpoint, and no token is refreshed.
    assert out["DATABASE_OAUTH2_ALLOW_INTERNAL_HOSTS"] is True


def test_the_service_clients_database_login_stays_allowed_under_oauth() -> None:
    # Flask-AppBuilder 5 (Superset 7) refuses `provider: "db"` on /api/v1/security/login under OAuth without it.
    assert olf_superset.settings(_cfg({}), "s")["AUTH_API_LOGIN_ALLOW_MULTIPLE_PROVIDERS"] is True


class _Globals:
    """Flask's `g`: attributes set during one request, with `pop`."""

    def pop(self, name: str, default: Any = None) -> Any:
        return self.__dict__.pop(name, default)


class _Signal:
    def __init__(self) -> None:
        self.receivers: list[Any] = []

    def connect(self, receiver: Any, _app: Any, weak: bool = True) -> None:
        self.receivers.append(receiver)

    def send(self, user: Any) -> None:
        for receiver in self.receivers:
            receiver(object(), user=user)


class _App:
    """The slice of Flask and Flask-AppBuilder that `install` wires into."""

    def __init__(self, claims: dict[str, Any]) -> None:
        self.config = {"OLF_ROLE_CLAIM": "groups"}
        self.before_request_hooks: list[Any] = []
        self.getter: Any = None
        manager = types.SimpleNamespace(
            oauth_remotes={"olf": types.SimpleNamespace(userinfo=lambda: claims)},
            oauth_user_info_getter=self._register_getter,
        )
        self.appbuilder = types.SimpleNamespace(sm=manager)

    def _register_getter(self, func: Any) -> None:
        self.getter = lambda provider, response=None: func(self.appbuilder.sm, provider, response)

    def before_request(self, func: Any) -> Any:
        self.before_request_hooks.append(func)
        return func


@pytest.fixture
def flask_session(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    session: dict[str, Any] = {}
    flask = types.ModuleType("flask")
    flask.session = session  # type: ignore[attr-defined]
    flask.g = _Globals()  # type: ignore[attr-defined]
    flask_login = types.ModuleType("flask_login")
    flask_login.user_logged_in = _Signal()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "flask", flask)
    monkeypatch.setitem(sys.modules, "flask_login", flask_login)
    return session


@pytest.fixture
def engine_spec(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Superset's refresh, answering with a token of 300 seconds."""

    class TrinoEngineSpec:
        @classmethod
        def get_oauth2_fresh_token(cls, config: dict, refresh_token: str) -> dict:
            return {"access_token": "new", "expires_in": 300}

    modules = {
        "superset": types.ModuleType("superset"),
        "superset.db_engine_specs": types.ModuleType("superset.db_engine_specs"),
        "superset.db_engine_specs.trino": types.ModuleType("superset.db_engine_specs.trino"),
    }
    modules["superset.db_engine_specs.trino"].TrinoEngineSpec = TrinoEngineSpec  # type: ignore[attr-defined]
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    return TrinoEngineSpec


@pytest.fixture
def app(flask_session: dict[str, Any], engine_spec: Any) -> _App:
    return _App({"preferred_username": "admin", "email": "a@x", "groups": "acme:admins"})


def test_user_info_reads_the_contract_claim_and_prefixes_the_username(app: _App) -> None:
    olf_superset.install(app)

    info = app.getter("olf", {"access_token": "at"})

    assert info["username"] == "oidc-admin"  # never the local `admin`, whose roles a login rewrites
    assert info["role_keys"] == ["acme:admins"]


def test_user_info_reads_another_claim_named_by_the_contract(app: _App) -> None:
    app.config["OLF_ROLE_CLAIM"] = "roles"
    app.appbuilder.sm.oauth_remotes["olf"] = types.SimpleNamespace(userinfo=lambda: {"sub": "u1", "roles": ["r"]})
    olf_superset.install(app)

    info = app.getter("olf", {})

    assert (info["username"], info["role_keys"]) == ("oidc-u1", ["r"])


def test_the_sign_in_token_seeds_the_trino_row_and_leaves_the_cookie(
    app: _App, flask_session: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    stored: list[tuple[int, dict[str, Any]]] = []
    monkeypatch.setattr(olf_superset, "store_login_token", lambda user_id, token: stored.append((user_id, token)))
    olf_superset.install(app)
    response = {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}
    flask_session["oauth"] = ("at", "")  # FAB's set_oauth_session; userinfo() needs it

    app.getter("olf", response)
    sys.modules["flask_login"].user_logged_in.send(types.SimpleNamespace(id=7))  # type: ignore[attr-defined]

    assert "oauth" not in flask_session
    assert stored == [(7, response)]
    assert isinstance(flask_session["olf_login_at"], float)


def test_a_login_that_did_not_come_from_the_issuer_changes_nothing(
    app: _App, flask_session: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(olf_superset, "store_login_token", lambda *_: pytest.fail("no sign-in token to store"))
    olf_superset.install(app)

    sys.modules["flask_login"].user_logged_in.send(types.SimpleNamespace(id=1))  # type: ignore[attr-defined]

    assert "olf_login_at" not in flask_session


def test_the_session_ends_fifteen_minutes_after_login_however_active_it_is(
    app: _App, flask_session: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    olf_superset.install(app)
    (expire,) = app.before_request_hooks
    now = 1_000_000.0
    monkeypatch.setattr(olf_superset.time, "time", lambda: now)
    flask_session["olf_login_at"] = now - 14 * 60

    expire()
    assert "olf_login_at" in flask_session

    flask_session["olf_login_at"] = now - 16 * 60
    expire()
    assert flask_session == {}


def test_the_sign_in_code_reaches_every_pod_as_a_configmap_and_not_through_the_image() -> None:
    main = (MODULE / "main.tf").read_text()
    dockerfile = (ROOT / "images/superset/Dockerfile").read_text()

    assert 'file("${path.module}/olf_superset.py")' in main
    assert "CUSTOM_SECURITY_MANAGER" not in main
    assert '"trino==' in dockerfile
    assert "COPY" not in dockerfile
    assert not list((ROOT / "images/superset").glob("*.py"))


def test_the_data_scope_role_exists_before_a_report_import_grants_into_it() -> None:
    main = (MODULE / "main.tf").read_text()

    assert '"olf_data_access"' in main
    assert 'var.oidc == null ? "" : <<-SH' in main
