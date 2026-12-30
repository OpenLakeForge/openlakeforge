"""Superset settings for the identity.oidc contract (ADR 0014, ADR 0019 section 9).

The module rides to every Superset pod as a ConfigMap file (`extraConfigs`), so
the image stays the official one plus the `trino` driver. The release's
`configOverrides` imports it and applies `settings`, `trino_settings`,
`db_connection_mutator` and `install`. Superset, Flask and the trino client are
imported inside functions, so tests import this file without any of them. A Helm
`tpl` renders this file: it must not contain a double opening brace.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

SESSION_SECONDS = 15 * 60
# Holds nothing. It is the registration role (FAB adds it to every user) and
# the anonymous role, so neither a user with no mapped role nor a visitor gets
# anything. FAB creates it at startup because it is `AUTH_ROLE_PUBLIC`.
EMPTY_ROLE = "olf_no_access"
DATA_ROLE = "olf_data_access"
TRINO_AUDIENCE = "audience:server:client_id:olf-cli"
# Dex tokens expire on their own clock; counting one as expired a minute early
# keeps a query from starting with a token that dies mid-request.
EXPIRY_MARGIN_SECONDS = 60

# The native roles behind each `reporting` grant in release/identity-roles.yaml.
# Analysts and viewers also hold the data scope role, which carries only
# schema_access grants. Superset's `Public` is its read-only dashboard role
# (`PUBLIC_ROLE_LIKE`); the anonymous role is another one, so signed-in viewers
# are the only holders.
NATIVE_ROLES = {
    "Admin": ["Admin"],
    "Alpha": ["Alpha"],
    "Gamma": ["Gamma", DATA_ROLE],
    "read-only": ["Public", DATA_ROLE],
}

# Legacy viz.py chart types: their cache key has no user, so one user's cached
# result would be served to another. `CACHE_QUERY_BY_USER` covers the rest.
LEGACY_VIZ_TYPES = [
    "time_table", "cal_heatmap", "bubble", "bullet", "line", "time_pivot", "compare", "chord", "country_map",
    "world_map", "para", "horizon", "mapbox", "deck_multi", "deck_scatter", "deck_screengrid", "deck_grid",
    "deck_path", "deck_polygon", "deck_hex", "deck_heatmap", "deck_contour", "deck_geojson", "deck_arc",
    "event_flow", "paired_ttest", "rose", "partition",
]  # fmt: skip


def roles_mapping(role_mapping: dict[str, list[str]], grants: dict[str, str]) -> dict[str, list[str]]:
    """Claim value -> native roles; a value shared by several roles gets the union."""
    mapping: dict[str, list[str]] = {}
    for role, claim_values in role_mapping.items():
        if role not in grants:
            continue
        for value in claim_values:
            mapping[value] = sorted({*mapping.get(value, []), *NATIVE_ROLES[grants[role]]})
    return mapping


def _sign_in_scope(cfg: dict) -> str:
    """The sign-in token is reused for Trino (`_seed_trino_token`), so it must be one Trino and Polaris take.

    Trino requires its audience; Polaris names the person from `federated_claims`.
    Naming any audience replaces the default one in Dex, so Superset's own is
    named too, or the login's id_token fails its audience check.
    """
    if not cfg.get("people_catalog"):
        return cfg["scope"]
    return f"{cfg['scope']} federated:id {TRINO_AUDIENCE} audience:server:client_id:{cfg['client_id']}"


def _endpoints(cfg: dict) -> dict:
    """Authlib's view of the issuer.

    A deployed issuer has an in-cluster Service (`internal_url`): the browser is
    sent to the public authorize URL, while the pod's own calls (code exchange,
    keys, userinfo) go to the Service, so they need neither the public name's
    DNS nor its CA. Discovery names only public URLs, so Authlib is told the
    issuer instead, and checks the ID token's `iss` against it. An external
    issuer is publicly reachable and trusted, so it is discovered as is.
    """
    issuer = cfg["issuer_url"].rstrip("/")
    internal = (cfg.get("internal_url") or "").rstrip("/")
    if not internal:
        return {"server_metadata_url": f"{issuer}/.well-known/openid-configuration"}
    return {
        "issuer": issuer,
        "authorize_url": f"{issuer}/auth",
        "access_token_url": f"{internal}/token",
        "jwks_uri": f"{internal}/keys",
        "userinfo_endpoint": f"{internal}/userinfo",
        # Discovery would say this; without it Authlib also takes an ES256 ID token.
        "id_token_signing_alg_values_supported": ["RS256"],
    }


def settings(cfg: dict, client_secret: str) -> dict:
    issuer = cfg["issuer_url"].rstrip("/")
    return {
        "AUTH_TYPE": 4,  # flask_appbuilder.const.AUTH_OAUTH
        # The platform's service client logs in to the REST API with the admin's database account
        # (`provider: "db"`). Flask-AppBuilder 5 (Superset 7) refuses that provider under OAuth
        # unless this is on; Superset 6.1 accepted it.
        "AUTH_API_LOGIN_ALLOW_MULTIPLE_PROVIDERS": True,
        "OAUTH_PROVIDERS": [
            {
                "name": "olf",
                "icon": "fa-key",
                "token_key": "access_token",
                "remote_app": {
                    "client_id": cfg["client_id"],
                    "client_secret": client_secret,
                    **_endpoints(cfg),
                    "api_base_url": issuer,
                    "client_kwargs": {"scope": _sign_in_scope(cfg)},
                },
            }
        ],
        "OLF_ROLE_CLAIM": cfg["role_claim"],
        # FAB ends Superset's own session; the perimeter cookie would sign the
        # user straight back in, so end that one too (ADR 0014).
        "LOGOUT_REDIRECT_URL": cfg["sign_out_url"],
        "AUTH_ROLES_MAPPING": roles_mapping(cfg["role_mapping"], cfg["grants"]),
        "AUTH_ROLES_SYNC_AT_LOGIN": True,
        "AUTH_USER_REGISTRATION": True,
        "AUTH_USER_REGISTRATION_ROLE": EMPTY_ROLE,
        "AUTH_ROLE_PUBLIC": EMPTY_ROLE,
        "PUBLIC_ROLE_LIKE": "Public",
        "PERMANENT_SESSION_LIFETIME": SESSION_SECONDS,
        "SESSION_REFRESH_EACH_REQUEST": False,
    }


def trino_settings(cfg: dict, client_secret: str) -> dict:
    """Superset's per-user Trino sign-in on the same client as the login (ADR 0019 section 9)."""
    issuer = cfg["issuer_url"].rstrip("/")
    # Superset's server makes the token request, the browser the authorization one.
    token_base = (cfg.get("internal_url") or issuer).rstrip("/")
    return {
        # The issuer's Service, and on a local cluster its public name, are addresses inside the cluster,
        # which Superset 7 refuses for a database's OAuth2 endpoints (Superset 6.1 had no such check), so
        # no token would ever be refreshed. Only an Admin can edit a database connection, which is who
        # this check guards against.
        "DATABASE_OAUTH2_ALLOW_INTERNAL_HOSTS": True,
        "DATABASE_OAUTH2_CLIENTS": {
            "Trino": {
                "id": cfg["client_id"],
                "secret": client_secret,
                "scope": f"openid email groups federated:id offline_access {TRINO_AUDIENCE}",
                "authorization_request_uri": f"{issuer}/auth",
                "token_request_uri": f"{token_base}/token",
                "request_content_type": "data",  # Dex takes a form body, not JSON
            }
        },
        "DATABASE_OAUTH2_REDIRECT_URI": cfg["database_redirect_uri"],
        # Alerts, reports, thumbnails and cache warm-up run as owners that hold
        # no Dex token.
        "FEATURE_FLAGS": {
            "CACHE_QUERY_BY_USER": True,
            "CACHE_IMPERSONATION": True,
            "ALERT_REPORTS": False,
            "THUMBNAILS": False,
        },
        "VIZ_TYPE_DENYLIST": LEGACY_VIZ_TYPES,
    }


def user_info(claims: dict, role_claim: str) -> dict:
    """FAB's user dict from the issuer's claims; FAB's own providers read only `groups`."""
    values = claims.get(role_claim, [])
    # Prefixed so an issuer user can never resolve to the local `admin`
    # account, whose roles a login would rewrite.
    return {
        "username": f"oidc-{claims.get('preferred_username') or claims['sub']}",
        "email": claims.get("email", ""),
        "first_name": claims.get("name", ""),
        "last_name": "",
        "role_keys": [values] if isinstance(values, str) else list(values),
    }


def db_connection_mutator(uri, params, username, security_manager, source):
    """Send the user's bearer to Trino as the `token` extra credential.

    Stock `impersonate_user` puts the token in an `Authorization` header only.
    Trino with keyless authentication reads the token from the extra
    credential, and the session user must be the email claim.
    """
    if uri.get_backend_name() != "trino":
        return uri, params
    args = params.get("connect_args") or {}
    session = args.get("http_session")
    scheme, _, token = (session.headers.get("Authorization", "") if session else "").partition(" ")
    if scheme != "Bearer" or not token:
        # No bearer: leave the connection alone and let Trino's 401 start the
        # OAuth2 flow. Nothing here may invent an identity.
        return uri, params

    args["extra_credential"] = [("token", token)]
    user = security_manager.find_user(username=username) if username else None
    if identity := getattr(user, "email", None) or username:
        args["user"] = identity
    # trino/dbapi.py builds its own session, and applies `verify`, only when
    # none is supplied; the supplied one keeps requests' default.
    if "verify" in args:
        session.verify = args["verify"]
    # A URI password makes trino/sqlalchemy/dialect.py replace the bearer with
    # basic authentication, silently.
    if uri.password:
        uri = uri.set(password=None)
    return uri, params


def store_login_token(user_id: int, token: dict) -> None:
    """Seed the user's Trino OAuth2 row from the sign-in token response.

    The user then opens a dashboard without a second consent. One database
    only: Dex rotates refresh tokens, so two rows sharing one would invalidate
    each other. A stack with no per-user database yet stores nothing.
    """
    from superset import db
    from superset.models.core import Database, DatabaseUserOAuth2Tokens

    database = next(
        (d for d in db.session.query(Database).filter(Database.impersonate_user.is_(True)).order_by(Database.id)
         if d.backend == "trino"),
        None,
    )  # fmt: skip
    if database is None:
        return
    row = db.session.query(DatabaseUserOAuth2Tokens).filter_by(user_id=user_id, database_id=database.id).one_or_none()
    row = row or DatabaseUserOAuth2Tokens(user_id=user_id, database_id=database.id)
    row.access_token = token["access_token"]
    row.access_token_expiration = datetime.now() + timedelta(
        seconds=max(token.get("expires_in", 0) - EXPIRY_MARGIN_SECONDS, 0)
    )
    row.refresh_token = token.get("refresh_token") or row.refresh_token
    db.session.add(row)
    db.session.commit()


def _install_sign_in(app) -> None:
    from flask import g, session
    from flask_login import user_logged_in

    def get_oauth_user_info(sm, provider, response=None):
        # The token response is needed again once FAB has the user (below).
        g.olf_login_token = response
        return user_info(sm.oauth_remotes[provider].userinfo(), app.config["OLF_ROLE_CLAIM"])

    app.appbuilder.sm.oauth_user_info_getter(get_oauth_user_info)

    def on_login(_sender, user, **_extra) -> None:
        # The sign-in token is also the user's Trino token (ADR 0019 section 9).
        token = g.pop("olf_login_token", None)
        if token is None:
            return
        session["olf_login_at"] = time.time()
        # FAB's signed (not encrypted) cookie must not carry the access token;
        # the database row does.
        session.pop("oauth", None)
        store_login_token(user.id, token)

    user_logged_in.connect(on_login, app, weak=False)

    # Re-signing the cookie on any session write (CSRF token, flash) slides
    # Flask's own lifetime, so the bound is checked against the login time
    # stored inside the signed cookie.
    @app.before_request
    def _expire() -> None:
        started = session.get("olf_login_at")
        if started is not None and time.time() - started > SESSION_SECONDS:
            session.clear()


def _install_refresh_margin() -> None:
    """Count a refreshed token as expired a minute before Dex does.

    A refresh token Dex refuses needs nothing here: Superset 7 deletes the
    stored token and asks the user to sign in again.
    """
    from superset.db_engine_specs.trino import TrinoEngineSpec

    fresh = TrinoEngineSpec.get_oauth2_fresh_token.__func__

    def get_oauth2_fresh_token(cls, config, refresh_token):
        token = fresh(cls, config, refresh_token)
        if "expires_in" in token:
            token = {**token, "expires_in": max(token["expires_in"] - EXPIRY_MARGIN_SECONDS, 0)}
        return token

    TrinoEngineSpec.get_oauth2_fresh_token = classmethod(get_oauth2_fresh_token)


def install(app) -> None:
    _install_sign_in(app)
    _install_refresh_margin()
