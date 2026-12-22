"""The engine behind a person's SQL: what the query and discovery routes ask of it, and Trino as the one that answers.

A backend is built per request for one stage and one person, and runs everything as that person (ADR 0019, ADR 0021).
It answers failures as the contract's HTTP statuses, so a route never sees an engine's own exceptions. A query's
continuation is a path the backend gave out; the signed ids and cursors in `queries.py` carry it, and the backend
alone knows where it leads.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

import requests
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
from openlakeforge_platform_api.settings import QueryEndpointSetting, QueryGatewaySetting, Settings

log = logging.getLogger(__name__)

SOURCE = "olf-platform-api"
_DISCOVERY_TIMEOUT_SECONDS = 30.0
# A gateway submit may wait 30 s for the person's running statement and then 60 s for a cold pod (execution.py).
_GATEWAY_SUBMIT_TIMEOUT_SECONDS = 100.0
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


_GATEWAY_KEY_HEADER = "X-OpenLakeForge-Gateway-Key"
_STATEMENTS = "/v1/statements/"
# What may stand at the head of a person's SQL once comments and quoted text are gone; DuckDB also writes FROM first.
_QUERY_STARTS = frozenset({"select", "with", "values", "table", "from"})
_QUOTED_OR_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"", re.DOTALL)
_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|merge|copy|create|drop|alter|attach|detach|install|load|pragma|set|call|export|import"
    r"|truncate|checkpoint|vacuum|use)\b",
    re.IGNORECASE,
)
_EXPORT_WAIT_SECONDS = 300.0
_MAX_CATALOG_PAGES = 100


def _require_read_query(sql: str) -> None:
    """Refuse anything but one query. DuckDB has no EXPLAIN-only parse to ask, so this reads the text itself: the
    first word must start a query and no `;` may follow a statement. It keeps the portal's read-only promise; the
    pod's own lock (ADR 0026, D6) is what contains the SQL."""
    code = _QUOTED_OR_COMMENT.sub(" ", sql)
    if ";" in code:
        raise HTTPException(status_code=400, detail="one statement at a time")
    head = re.match(r"[\s(]*(\w+)", code)
    # DuckDB takes a CTE before a write, so a write word anywhere refuses the statement.
    if head is None or head.group(1).lower() not in _QUERY_STARTS or _WRITE_WORDS.search(code):
        raise HTTPException(status_code=403, detail=_READ_ONLY_REFUSAL + "; quote identifiers that are SQL keywords")


class DuckDBBackend:
    """A person's SQL on their DuckDB pod through the stage's query gateway, and the catalog listed from Polaris."""

    engine = "duckdb"

    def __init__(
        self, stage: str, gateway: QueryGatewaySetting, key: str, identity: TrinoIdentity, settings: Settings, send: Any
    ) -> None:
        self.stage = stage
        self.identity = identity
        self._gateway = gateway
        self._key = key
        self._settings = settings
        self._send = send

    def _call(self, method: str, url: str, *, headers: dict[str, str], timeout: float, **kwargs: Any) -> Any:
        """One HTTP call; a transport failure is the contract's 504 or 502, never the exception itself."""
        try:
            return self._send(method, url, headers=headers, timeout=timeout, allow_redirects=False, **kwargs)
        except requests.Timeout as exc:
            raise HTTPException(
                status_code=504, detail=f"the query gateway for stage {self.stage!r} timed out"
            ) from exc
        except requests.RequestException as exc:
            log.warning("the query gateway for stage %s failed: %s", self.stage, type(exc).__name__)
            raise HTTPException(
                status_code=502, detail=f"the query gateway for stage {self.stage!r} is unreachable"
            ) from exc

    def _gateway_call(self, method: str, path: str, *, timeout: float | None = None, **kwargs: Any) -> Any:
        headers = {_GATEWAY_KEY_HEADER: self._key, "Authorization": f"Bearer {self.identity.token}"}
        response = self._call(
            method,
            self._gateway.url.rstrip("/") + path,
            headers=headers,
            timeout=timeout or self._settings.query_timeout_seconds,
            **kwargs,
        )
        if response.status_code < 300:
            return response
        raise self._failure(response)

    def _failure(self, response: Any) -> HTTPException:
        """The gateway's `{"error": {"code", "message"}}` as the contract's status. Its message is shown only where
        it is about the person's own SQL or grants."""
        try:
            error = response.json()["error"]
            code, message = str(error["code"]), str(error["message"])
        except (ValueError, KeyError, TypeError):
            code, message = "", ""
        stage = self.stage
        if code == "unauthorized":
            return _auth_failure()
        if code == "busy":
            return HTTPException(status_code=409, detail="a query is still running; cancel it or wait")
        if code == "page_out_of_order":
            return HTTPException(status_code=409, detail="the query's pages were asked for out of order")
        if code == "killed":
            return HTTPException(
                status_code=400, detail="the query was stopped: it exceeded its pod's memory or time limit"
            )
        if code == "not_found":
            return HTTPException(status_code=404, detail="no such query")
        if code == "sql":
            return HTTPException(status_code=400, detail=message)
        if code == "catalog_denied":
            return HTTPException(status_code=403, detail=message)
        if code == "unavailable":
            return HTTPException(status_code=503, detail=f"the query engine for stage {stage!r} is unavailable")
        log.warning("the query gateway for stage %s answered %s %s", stage, response.status_code, code)
        return HTTPException(status_code=502, detail=f"the query gateway for stage {stage!r} answered with an error")

    def _page(self, response: Any) -> QueryPage:
        body = response.json()
        columns = body.get("columns") or []
        return QueryPage(
            [c["name"] for c in columns],
            [c["type"] for c in columns],
            body.get("rows") or [],
            body.get("next"),
            body["id"],
        )

    def open_pod(self) -> bool:
        """Ask for the person's pod; True once it is ready, False while it starts."""
        return bool(self._gateway_call("POST", "/v1/pod").status_code == 200)

    def submit(self, sql: str, schema: str | None) -> QueryPage:
        # The gateway has no default schema: a name the person left unqualified is theirs to qualify.
        _require_read_query(sql)
        body = {"sql": sql, "page_size": self._settings.query_page_rows}
        response = self._gateway_call("POST", "/v1/statements", json=body, timeout=_GATEWAY_SUBMIT_TIMEOUT_SECONDS)
        return self._page(response)

    def fetch(self, path: str, *, resume: bool = False) -> QueryPage:
        if not path.startswith(_STATEMENTS):
            raise HTTPException(status_code=404, detail="no such query")
        return self._page(self._gateway_call("GET", path))

    def cancel(self, path: str) -> None:
        if not path.startswith(_STATEMENTS):
            raise HTTPException(status_code=404, detail="no such query")
        self._gateway_call("DELETE", path.partition("?")[0])

    def run(self, sql: str, schema: str | None, max_rows: int) -> QueryRows:
        page = self.submit(sql, schema)
        columns, rows = page.columns, list(page.rows)
        deadline = time.monotonic() + _EXPORT_WAIT_SECONDS
        while len(rows) <= max_rows and page.next_path:
            if time.monotonic() >= deadline:
                self.cancel(page.next_path)
                raise HTTPException(status_code=504, detail=f"the query gateway for stage {self.stage!r} timed out")
            if not page.rows:
                time.sleep(0.2)  # a statement still running answers the same page again
            page = self.fetch(page.next_path)
            columns = columns or page.columns
            rows.extend(page.rows)
        if len(rows) > max_rows:
            if page.next_path:
                self.cancel(page.next_path)
            return QueryRows(columns, rows[:max_rows], True)
        return QueryRows(columns, rows, False)

    def _catalog_get(self, path: str, **params: str) -> Any:
        response = self._call(
            "GET",
            self._gateway.catalog_url.rstrip("/") + path,
            headers={"Authorization": f"Bearer {self.identity.token}", "Accept": "application/json"},
            timeout=_DISCOVERY_TIMEOUT_SECONDS,
            params=params,
        )
        status = response.status_code
        if status == 401:
            raise _auth_failure()
        if status == 403:
            raise HTTPException(status_code=403, detail="access to this stage's data was refused")
        if status == 404:
            raise HTTPException(status_code=404, detail="no such schema")
        if status >= 300:
            log.warning("the catalog for stage %s answered %s", self.stage, status)
            raise HTTPException(status_code=502, detail=f"the catalog for stage {self.stage!r} is unreachable")
        try:
            return response.json()
        except ValueError as exc:
            raise HTTPException(status_code=502, detail=f"the catalog for stage {self.stage!r} is unreachable") from exc

    def _catalog_list(self, path: str, key: str) -> list[Any]:
        """Every item of an Iceberg REST list, following `next-page-token`."""
        prefix = self._catalog_prefix()
        items: list[Any] = []
        params: dict[str, str] = {}
        for _ in range(_MAX_CATALOG_PAGES):
            body = self._catalog_get(f"/v1/{prefix}{path}", **params)
            items.extend(body.get(key) or [])
            token = body.get("next-page-token")
            if not token:
                return items
            params = {"pageToken": str(token)}
        raise HTTPException(status_code=502, detail=f"the catalog for stage {self.stage!r} is unreachable")

    def _catalog_prefix(self) -> str:
        warehouse = self._gateway.catalog
        config = self._catalog_get("/v1/config", warehouse=warehouse)
        return quote(str((config.get("overrides") or {}).get("prefix") or warehouse), safe="")

    @staticmethod
    def _chosen(names: list[str], q: str, after: str | None, limit: int) -> list[str]:
        needle = q.lower()
        return sorted(n for n in names if needle in n.lower() and (after is None or n > after))[: limit + 1]

    def list_schemas(self, q: str, after: str | None, limit: int) -> list[str]:
        namespaces = self._catalog_list("/namespaces", "namespaces")
        return self._chosen([".".join(parts) for parts in namespaces], q, after, limit)

    def list_tables(self, schema: str, q: str, after: str | None, limit: int) -> list[tuple[str, str]]:
        namespace = "%1F".join(quote(part, safe="") for part in schema.split("."))
        identifiers = self._catalog_list(f"/namespaces/{namespace}/tables", "identifiers")
        return [(name, "BASE TABLE") for name in self._chosen([i["name"] for i in identifiers], q, after, limit)]


def query_backend(request: Request, stage: str, identity: TrinoIdentity) -> QueryBackend:
    """The stage's backend for this person, or 404 where the stage offers no query."""
    settings: Settings = request.app.state.settings
    if settings.query_engine == "duckdb":
        gateway = settings.query_gateways.get(stage)
        if gateway is None:
            raise HTTPException(status_code=404, detail=f"stage {stage!r} offers no query")
        key: str | None = request.app.state.query_gateway_keys.get(stage)
        if key is None:
            raise HTTPException(status_code=503, detail="query execution is unavailable: no gateway key is configured")
        return DuckDBBackend(stage, gateway, key, identity, settings, request.app.state.trino_send)
    endpoint = settings.query_endpoints.get(stage)
    if endpoint is None:
        raise HTTPException(status_code=404, detail=f"stage {stage!r} offers no query")
    return TrinoBackend(stage, endpoint, identity, settings, request.app.state.trino_send)
