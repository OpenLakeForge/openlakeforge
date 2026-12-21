"""The gateway's HTTP service: the one door the platform API uses to run a person's SQL on their DuckDB pod."""

# No `from __future__ import annotations`: FastAPI resolves the dependency aliases in create_app from real objects.

import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Protocol

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, Response

from .claims import ClaimError, ClaimManager, Pod
from .execution import (
    BusyError,
    CatalogDeniedError,
    KilledError,
    NotFoundError,
    Page,
    QueryError,
    Sessions,
    UnavailableError,
    literal,
)
from .tls import TlsConnector
from .tokens import InvalidToken, IssuerUnavailable, TokenValidator

KEY_HEADER = "X-OpenLakeForge-Gateway-Key"
MIN_KEY_LENGTH = 32
MAX_PAGE_SIZE = 10_000
DEFAULT_PAGE_SIZE = 1_000
ENV = "OPENLAKEFORGE_QUERY_GATEWAY_"


class Claims(Protocol):
    def ensure(self, subject: str) -> Pod: ...


@dataclass(frozen=True)
class Settings:
    namespace: str
    pool: str
    catalog_url: str
    catalog_name: str
    ca_file: str
    issuer_url: str
    audiences: tuple[str, ...]
    key_file: str
    idle_ttl: timedelta = timedelta(minutes=15)
    max_age: timedelta = timedelta(hours=8)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> "Settings":
        def get(name: str, default: str | None = None) -> str:
            value = environ.get(ENV + name, default)
            if not value:
                raise RuntimeError(f"{ENV}{name} is not set")
            return value

        return cls(
            namespace=get("NAMESPACE"),
            pool=get("POOL", "duckdb-query"),
            catalog_url=get("CATALOG_URL"),
            catalog_name=get("CATALOG_NAME"),
            ca_file=get("CA_FILE"),
            issuer_url=get("ISSUER_URL"),
            audiences=tuple(a.strip() for a in get("AUDIENCES").split(",") if a.strip()),
            key_file=get("KEY_FILE"),
            idle_ttl=timedelta(seconds=int(get("IDLE_TTL_SECONDS", "900"))),
            max_age=timedelta(seconds=int(get("MAX_AGE_SECONDS", "28800"))),
        )


class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status, self.code, self.message = status, code, message


def _query_error(exc: QueryError) -> GatewayError:
    if isinstance(exc, BusyError):
        return GatewayError(409, "busy", str(exc))
    if isinstance(exc, NotFoundError):
        return GatewayError(404, "not_found", str(exc))
    if isinstance(exc, CatalogDeniedError):
        return GatewayError(403, "catalog_denied", str(exc))
    if isinstance(exc, KilledError):
        return GatewayError(410, "killed", str(exc))
    if isinstance(exc, UnavailableError):
        return GatewayError(503, "unavailable", str(exc))
    return GatewayError(400, "sql", str(exc))


def _body(statement_id: str, page: Page, size: int) -> dict[str, Any]:
    more = page.more or page.pending
    return {
        "id": statement_id,
        "state": "running" if page.pending else ("more" if page.more else "finished"),
        "columns": [{"name": name, "type": kind} for name, kind in page.columns],
        "rows": page.rows,
        "next": f"/v1/statements/{statement_id}?page_size={size}" if more else None,
    }


def create_app(
    key: str, validator: TokenValidator, claims: Claims, sessions: Sessions, close_sessions: bool = False
) -> FastAPI:
    if len(key) < MIN_KEY_LENGTH:
        raise RuntimeError(f"the gateway key must be at least {MIN_KEY_LENGTH} characters")
    app = FastAPI(title="OpenLakeForge query gateway", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(GatewayError)
    async def _gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status)

    def caller(
        authorization: Annotated[str | None, Header()] = None,
        gateway_key: Annotated[str | None, Header(alias=KEY_HEADER)] = None,
    ) -> str:
        """The person's subject, once the platform API (shared key) and the person (Dex token) are both proven."""
        if gateway_key is None or not hmac.compare_digest(gateway_key.encode(), key.encode()):
            raise GatewayError(401, "unauthorized", "missing or wrong gateway key")
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise GatewayError(401, "unauthorized", "a bearer token is required")
        try:
            return validator.subject(token)
        except InvalidToken:
            raise GatewayError(401, "unauthorized", "the token is not valid") from None
        except IssuerUnavailable:
            raise GatewayError(503, "unavailable", "the token issuer is unavailable") from None

    def bearer(authorization: Annotated[str | None, Header()] = None) -> str:
        return (authorization or "").partition(" ")[2]  # caller() has already required it

    Subject = Annotated[str, Depends(caller)]
    Token = Annotated[str, Depends(bearer)]
    PageSize = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]

    def start(subject: str, token: str, sql: str, size: int) -> dict[str, Any]:
        try:
            statement_id = sessions.submit(subject, token, sql)
            return _body(statement_id, sessions.page(subject, statement_id, size), size)
        except QueryError as exc:
            raise _query_error(exc) from None

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/pod")
    def pod(subject: Subject) -> JSONResponse:
        try:
            ready = claims.ensure(subject).fqdn is not None
        except ClaimError:
            raise GatewayError(503, "unavailable", "your query pod is not available") from None
        return JSONResponse({"state": "ready" if ready else "starting"}, status_code=200 if ready else 202)

    @app.post("/v1/statements")
    def submit(body: dict[str, Any], subject: Subject, token: Token) -> dict[str, Any]:
        sql, size = body.get("sql"), body.get("page_size", DEFAULT_PAGE_SIZE)
        if not isinstance(sql, str) or not sql.strip():
            raise GatewayError(400, "sql", "sql is required")
        if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= MAX_PAGE_SIZE:
            raise GatewayError(400, "sql", f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        return start(subject, token, sql, size)

    @app.get("/v1/statements/{statement_id}")
    def fetch(statement_id: str, subject: Subject, page_size: PageSize = DEFAULT_PAGE_SIZE) -> dict[str, Any]:
        try:
            return _body(statement_id, sessions.page(subject, statement_id, page_size), page_size)
        except QueryError as exc:
            raise _query_error(exc) from None

    @app.delete("/v1/statements/{statement_id}", status_code=204)
    def cancel(statement_id: str, subject: Subject) -> Response:
        try:
            sessions.cancel(subject, statement_id)
        except QueryError as exc:
            raise _query_error(exc) from None
        return Response(status_code=204)

    @app.get("/v1/schemas")
    def schemas(subject: Subject, token: Token, page_size: PageSize = DEFAULT_PAGE_SIZE) -> dict[str, Any]:
        sql = "SELECT schema_name FROM information_schema.schemata WHERE catalog_name = 'lake' ORDER BY 1"
        return start(subject, token, sql, page_size)

    @app.get("/v1/schemas/{schema}/tables")
    def tables(schema: str, subject: Subject, token: Token, page_size: PageSize = DEFAULT_PAGE_SIZE) -> dict[str, Any]:
        sql = (
            "SELECT table_name FROM information_schema.tables "
            f"WHERE table_catalog = 'lake' AND table_schema = {literal(schema)} ORDER BY 1"
        )
        return start(subject, token, sql, page_size)

    if close_sessions:
        app.router.on_shutdown.append(sessions.close)
    return app


def main() -> FastAPI:
    """`uvicorn --factory` entry point: settings from the environment, the key from its mounted file."""
    settings = Settings.from_env(os.environ)
    key = Path(settings.key_file).read_text().strip()
    claims = ClaimManager(settings.namespace, settings.pool, settings.idle_ttl, settings.max_age)
    connector = TlsConnector(settings.ca_file, settings.catalog_name, settings.catalog_url)
    validator = TokenValidator(settings.issuer_url, settings.audiences, settings.ca_file)
    return create_app(key, validator, claims, Sessions(claims, connector), close_sessions=True)
