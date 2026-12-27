"""The gateway's HTTP service: the one door the platform API uses to run a person's SQL on their DuckDB pod."""

# No `from __future__ import annotations`: FastAPI resolves the dependency aliases in create_app from real objects.

import hmac
import os
import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Protocol

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, Response
from openlakeforge_core.oidc import InvalidToken, IssuerUnavailable, TokenValidator

from .claims import ClaimError, ClaimManager, Pod
from .execution import (
    BusyError,
    CatalogDeniedError,
    KilledError,
    NotFoundError,
    Page,
    QueryError,
    Sessions,
    TimeLimitError,
    UnavailableError,
)
from .tls import TlsConnector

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
    time_limit: timedelta = timedelta(minutes=15)  # of one statement
    # Where to read the issuer keys when the public issuer_url is not reachable from the pod; discovery is skipped.
    jwks_url: str | None = None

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
            time_limit=timedelta(seconds=int(get("TIME_LIMIT_SECONDS", "900"))),
            jwks_url=environ.get(ENV + "JWKS_URL") or None,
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
    if isinstance(exc, TimeLimitError):
        return GatewayError(410, "time_limit", str(exc))
    if isinstance(exc, KilledError):
        return GatewayError(410, "killed", str(exc))
    if isinstance(exc, UnavailableError):
        return GatewayError(503, "unavailable", str(exc))
    return GatewayError(400, "sql", str(exc))


@dataclass
class _Delivered:
    """The statement a person has open, and the last page the gateway handed back for it (number -1: none yet)."""

    id: str
    number: int = -1
    body: dict[str, Any] | None = None


class Pager:
    """Numbers the pages of each person's one live statement. A page whose response was lost can be asked for again
    and is answered with the same rows; skipping a page is refused, so rows are never silently dropped."""

    def __init__(self, new_sessions: Callable[[Callable[[str, str], None]], Sessions]) -> None:
        self._delivered: dict[str, _Delivered] = {}  # one entry per person, replaced by their next statement
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()  # for the two dicts only; never held across a call into Sessions
        self.sessions = new_sessions(self.release)

    def release(self, subject: str, statement_id: str) -> None:
        """Sessions dropped a statement (idle, cancelled, replaced, closed): forget its cached page."""
        with self._guard:
            delivered = self._delivered.get(subject)
            if delivered is not None and delivered.id == statement_id:
                del self._delivered[subject]

    def start(self, subject: str, token: str, sql: str, size: int) -> dict[str, Any]:
        statement_id = self.sessions.submit(subject, token, sql)  # not under the lock: it may wait for a cancel
        delivered = _Delivered(statement_id)
        with self._lock(subject):
            # A newer statement may have replaced this one while it waited for the lock; it keeps its entry.
            if self.sessions.current(subject) != statement_id:
                raise NotFoundError("statement not found")
            with self._guard:
                self._delivered[subject] = delivered
            return self._serve(subject, delivered, 0, size)

    def fetch(self, subject: str, statement_id: str, number: int, size: int) -> dict[str, Any]:
        with self._lock(subject):
            with self._guard:
                delivered = self._delivered.get(subject)
            if delivered is None or not secrets.compare_digest(
                delivered.id.encode(), statement_id.encode(errors="replace")
            ):
                raise NotFoundError("statement not found")
            if delivered.body is not None and number == delivered.number:
                return delivered.body
            if number != delivered.number + 1:
                raise GatewayError(
                    409, "page_out_of_order", f"ask for page {delivered.number + 1} or repeat page {delivered.number}"
                )
            return self._serve(subject, delivered, number, size)

    def cancel(self, subject: str, statement_id: str) -> None:
        self.sessions.cancel(subject, statement_id)  # not under the lock: it waits for the statement to stop

    def _serve(self, subject: str, delivered: _Delivered, number: int, size: int) -> dict[str, Any]:
        page = self.sessions.page(subject, delivered.id, size)
        body = _body(delivered.id, page, number, size)
        if not page.pending:  # a pending answer carries no rows, so the same page is asked for again
            delivered.number, delivered.body = number, body
        return body

    def _lock(self, subject: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(subject, threading.Lock())


def _body(statement_id: str, page: Page, number: int, size: int) -> dict[str, Any]:
    following = number if page.pending else number + 1
    return {
        "id": statement_id,
        "state": "running" if page.pending else ("more" if page.more else "finished"),
        "columns": [{"name": name, "type": kind} for name, kind in page.columns],
        "rows": page.rows,
        "next": f"/v1/statements/{statement_id}?page={following}&page_size={size}"
        if page.more or page.pending
        else None,
    }


def create_app(
    key: str,
    validator: TokenValidator,
    claims: Claims,
    new_sessions: Callable[[Callable[[str, str], None]], Sessions],
    close_sessions: bool = False,
) -> FastAPI:
    if len(key) < MIN_KEY_LENGTH:
        raise RuntimeError(f"the gateway key must be at least {MIN_KEY_LENGTH} characters")
    app = FastAPI(title="OpenLakeForge query gateway", docs_url=None, redoc_url=None, openapi_url=None)
    pager = Pager(new_sessions)  # the sessions report each statement they drop, so the pager forgets its page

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
            return str(validator.claims(token)["sub"])
        except InvalidToken:
            raise GatewayError(401, "unauthorized", "the token is not valid") from None
        except IssuerUnavailable:
            raise GatewayError(503, "unavailable", "the token issuer is unavailable") from None

    def bearer(authorization: Annotated[str | None, Header()] = None) -> str:
        return (authorization or "").partition(" ")[2]  # caller() has already required it

    Subject = Annotated[str, Depends(caller)]
    Token = Annotated[str, Depends(bearer)]
    PageSize = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]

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
        try:
            return pager.start(subject, token, sql, size)
        except QueryError as exc:
            raise _query_error(exc) from None

    @app.get("/v1/statements/{statement_id}")
    def fetch(
        statement_id: str, subject: Subject, page: Annotated[int, Query(ge=0)], page_size: PageSize = DEFAULT_PAGE_SIZE
    ) -> dict[str, Any]:
        try:
            return pager.fetch(subject, statement_id, page, page_size)
        except QueryError as exc:
            raise _query_error(exc) from None

    @app.delete("/v1/statements/{statement_id}", status_code=204)
    def cancel(statement_id: str, subject: Subject) -> Response:
        try:
            pager.cancel(subject, statement_id)
        except QueryError as exc:
            raise _query_error(exc) from None
        return Response(status_code=204)

    if close_sessions:
        app.router.on_shutdown.append(pager.sessions.close)
    return app


def main() -> FastAPI:
    """`uvicorn --factory` entry point: settings from the environment, the key from its mounted file."""
    settings = Settings.from_env(os.environ)
    key = Path(settings.key_file).read_text().strip()
    claims = ClaimManager(settings.namespace, settings.pool, settings.idle_ttl, settings.max_age)
    connector = TlsConnector(settings.ca_file, settings.catalog_name, settings.catalog_url)
    validator = TokenValidator(settings.issuer_url, settings.audiences, settings.ca_file, settings.jwks_url)

    def new_sessions(release: Callable[[str, str], None]) -> Sessions:
        return Sessions(claims, connector, release=release, time_limit=settings.time_limit.total_seconds())

    return create_app(key, validator, claims, new_sessions, close_sessions=True)
