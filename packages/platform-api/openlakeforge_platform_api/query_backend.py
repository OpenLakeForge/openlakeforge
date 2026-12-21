"""The engine behind a person's SQL: what the query and discovery routes ask of it, and Trino as the one that answers.

A backend is built per request for one stage and one person, and runs everything as that person (ADR 0019, ADR 0021).
It answers failures as the contract's HTTP statuses, so a route never sees an engine's own exceptions. A query's
continuation is a path the backend gave out; the signed ids and cursors in `queries.py` carry it, and the backend
alone knows where it leads.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Protocol
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from openlakeforge_services.trino import (
    TrinoAuthError,
    TrinoCancelledError,
    TrinoError,
    TrinoForbiddenError,
    TrinoNotFoundError,
    TrinoPage,
    TrinoQueryError,
    TrinoResult,
    TrinoStatementClient,
    TrinoTimeoutError,
)

from openlakeforge_platform_api.query_identity import TrinoIdentity, polaris_credentials
from openlakeforge_platform_api.settings import QueryEndpointSetting, Settings

log = logging.getLogger(__name__)

SOURCE = "olf-platform-api"
_DISCOVERY_TIMEOUT_SECONDS = 30.0
_READ_ONLY_REFUSAL = (
    "only read queries (SELECT, WITH, VALUES, TABLE) are offered in the portal yet; writes and other statements are not"
)


class QueryCancelled(Exception):
    """The query was cancelled while a page was being fetched."""


@dataclass(frozen=True)
class QueryPage:
    columns: list[str]
    types: list[str]
    rows: list[list[Any]]
    # Where the next page is, as a path only; None once the engine has nothing more to send.
    next_path: str | None
    query_id: str | None = None
    state: str | None = None


@dataclass(frozen=True)
class QueryRows:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


class QueryBackend(Protocol):
    engine: str

    def submit(self, sql: str, schema: str | None) -> QueryPage:
        """Refuse anything but a read, then start `sql`; the first page."""
        ...

    def fetch(self, path: str, *, resume: bool = False) -> QueryPage:
        """The page at `path`. `resume` is a client coming back with a held handle: a query the engine no longer
        knows is then a 404, and one cancelled meanwhile raises `QueryCancelled`."""
        ...

    def cancel(self, path: str) -> None: ...

    def run(self, sql: str, schema: str | None, max_rows: int) -> QueryRows:
        """Run an already-checked statement to its end, or to `max_rows` (then `truncated`)."""
        ...

    def list_schemas(self, q: str, after: str | None, limit: int) -> list[str]:
        """Up to `limit + 1` schema names, in order, past `after`."""
        ...

    def list_tables(self, schema: str, q: str, after: str | None, limit: int) -> list[tuple[str, str]]:
        """Up to `limit + 1` (name, type) pairs, in order, past `after`; type is Trino's `BASE TABLE` or `VIEW`."""
        ...


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _contains(column: str, q: str) -> str:
    """A case-insensitive substring match; `\\`, `%` and `_` in `q` match themselves."""
    escaped = q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"lower({column}) LIKE {literal('%' + escaped + '%')} ESCAPE '\\'"


def _path(uri: str) -> str:
    parts = urlsplit(uri)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _auth_failure() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Trino refused the token",
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


class TrinoBackend:
    engine = "trino"

    def __init__(
        self, stage: str, endpoint: QueryEndpointSetting, identity: TrinoIdentity, settings: Settings, send: Any
    ) -> None:
        self.stage = stage
        self.identity = identity
        parts = urlsplit(endpoint.statement_url)
        self._base = f"{parts.scheme}://{parts.netloc}"
        self._catalog = endpoint.catalog
        self._client = TrinoStatementClient(
            endpoint.statement_url, endpoint.catalog, identity.user, SOURCE, settings.query_timeout_seconds, send=send
        )
        self._discovery_client = replace(self._client, timeout=_DISCOVERY_TIMEOUT_SECONDS)

    def _page(self, page: TrinoPage) -> QueryPage:
        next_path = _path(page.next_uri) if page.next_uri else None
        return QueryPage(page.columns, page.types, page.rows, next_path, page.query_id, page.state)

    def submit(self, sql: str, schema: str | None) -> QueryPage:
        client = replace(self._client, schema=schema)
        with self._errors():
            self._require_read_only(client, sql)
            return self._page(client.submit(sql, self.identity.token, polaris_credentials(self.identity.token)))

    def fetch(self, path: str, *, resume: bool = False) -> QueryPage:
        with self._errors(gone=resume):
            try:
                return self._page(self._client.follow(self._base + path, self.identity.token))
            except TrinoCancelledError as exc:
                if not resume:
                    raise
                raise QueryCancelled from exc

    def cancel(self, path: str) -> None:
        with self._errors():
            self._client.cancel(self._base + path, self.identity.token)

    def run(self, sql: str, schema: str | None, max_rows: int) -> QueryRows:
        client = replace(self._client, schema=schema)
        token = self.identity.token
        with self._errors():
            result = client.run(sql, bearer=lambda: token, extra_credentials=polaris_credentials, max_rows=max_rows)
        return QueryRows(result.columns, result.rows, result.truncated)

    def _require_read_only(self, client: TrinoStatementClient, sql: str) -> None:
        token = self.identity.token

        def validate(statement: str) -> None:
            client.run(
                f"EXPLAIN (TYPE VALIDATE) {statement}",
                bearer=lambda: token,
                extra_credentials=polaris_credentials,
                max_rows=1,
            )

        try:
            # The newline ends a trailing `--` comment, which would otherwise swallow the closing parenthesis.
            validate(f"SELECT * FROM (\n{sql}\n)")
            return
        except TrinoQueryError as exc:
            if exc.denied:
                raise
        # Not a query. Valid as a statement, it is a write or another statement kind; invalid, it is the person's
        # typo, and this raises Trino's own message about the text they sent.
        validate(sql)
        raise HTTPException(status_code=403, detail=_READ_ONLY_REFUSAL)

    @contextmanager
    def _errors(self, *, gone: bool = False) -> Iterator[None]:
        """Answer Trino's failures as the contract's statuses. Logs name the failure, never the SQL or a token."""
        stage = self.stage
        try:
            yield
        except TrinoAuthError as exc:
            raise _auth_failure() from exc
        except TrinoForbiddenError as exc:
            raise HTTPException(status_code=403, detail="access to this stage's data was refused") from exc
        except TrinoNotFoundError as exc:
            if not gone:
                raise HTTPException(status_code=502, detail=f"Trino for stage {stage!r} is unreachable") from exc
            raise HTTPException(status_code=404, detail="no such query") from exc
        except TrinoQueryError as exc:
            # The message is about the person's own SQL or grants, which is the feedback they ran the query for.
            if exc.denied:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            if exc.error.get("errorType") == "USER_ERROR":
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            log.warning("Trino failed a query in stage %s: %s", stage, exc.error.get("errorName"))
            raise HTTPException(status_code=502, detail=f"Trino for stage {stage!r} answered with an error") from exc
        except TrinoTimeoutError as exc:
            raise HTTPException(status_code=504, detail=f"Trino for stage {stage!r} timed out") from exc
        except TrinoError as exc:
            log.warning("Trino for stage %s failed: %s", stage, type(exc).__name__)
            raise HTTPException(status_code=502, detail=f"Trino for stage {stage!r} is unreachable") from exc

    def _discover(
        self, column: str, source: str, where: list[str], q: str, after: str | None, limit: int
    ) -> list[list[Any]]:
        stage = self.stage
        conditions = list(where)
        if q:
            conditions.append(_contains(column, q))
        if after:
            conditions.append(f"{column} > {literal(after)}")
        sql = (
            f"SELECT {column}{', table_type' if column == 'table_name' else ''} "
            f"FROM {identifier(self._catalog)}.information_schema.{source}"
            + (f" WHERE {' AND '.join(conditions)}" if conditions else "")
            + f" ORDER BY {column} LIMIT {limit + 1}"
        )
        token = self.identity.token
        try:
            result: TrinoResult = self._discovery_client.run(
                sql, bearer=lambda: token, extra_credentials=polaris_credentials, max_rows=limit + 1
            )
        except TrinoAuthError as exc:
            raise _auth_failure() from exc
        except TrinoForbiddenError as exc:
            raise HTTPException(status_code=403, detail="access to this stage's data was refused") from exc
        except TrinoQueryError as exc:
            if exc.denied:
                raise HTTPException(status_code=403, detail="access to this stage's data was refused") from exc
            log.warning("Trino discovery failed in stage %s: %s", stage, exc)
            raise HTTPException(status_code=502, detail=f"Trino for stage {stage!r} answered with an error") from exc
        except TrinoError as exc:
            # The message names a host and no token, but a caller has no use for it.
            log.warning("Trino for stage %s is unreachable: %s", stage, exc)
            raise HTTPException(status_code=502, detail=f"Trino for stage {stage!r} is unreachable") from exc
        return result.rows

    def list_schemas(self, q: str, after: str | None, limit: int) -> list[str]:
        return [row[0] for row in self._discover("schema_name", "schemata", [], q, after, limit)]

    def list_tables(self, schema: str, q: str, after: str | None, limit: int) -> list[tuple[str, str]]:
        where = [f"table_schema = {literal(schema)}"]
        return [(row[0], row[1]) for row in self._discover("table_name", "tables", where, q, after, limit)]


def query_backend(request: Request, stage: str, identity: TrinoIdentity) -> QueryBackend:
    """The stage's backend for this person, or 404 where the stage offers no query."""
    settings: Settings = request.app.state.settings
    endpoint = settings.query_endpoints.get(stage)
    if endpoint is None:
        raise HTTPException(status_code=404, detail=f"stage {stage!r} offers no query")
    return TrinoBackend(stage, endpoint, identity, settings, request.app.state.trino_send)
