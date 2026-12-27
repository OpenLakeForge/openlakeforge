"""The DuckDB backend: a person's SQL on their own pod through the stage's query gateway (ADR 0026).

Schemas and tables are listed from the stage's Polaris Iceberg REST catalog with the person's token.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import quote

import requests
from fastapi import HTTPException

from openlakeforge_platform_api.query_backend import (
    DISCOVERY_TIMEOUT_SECONDS,
    READ_ONLY_REFUSAL,
    QueryPage,
    QueryRows,
    auth_failure,
)
from openlakeforge_platform_api.query_identity import QueryIdentity
from openlakeforge_platform_api.settings import QueryGatewaySetting, Settings

log = logging.getLogger(__name__)

# A gateway submit may wait 30 s for the person's running statement and then 60 s for a cold pod (execution.py).
_GATEWAY_SUBMIT_TIMEOUT_SECONDS = 100.0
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
        raise HTTPException(status_code=403, detail=READ_ONLY_REFUSAL + "; quote identifiers that are SQL keywords")


class DuckDBBackend:
    """A person's SQL on their DuckDB pod through the stage's query gateway, and the catalog listed from Polaris."""

    engine = "duckdb"

    def __init__(
        self, stage: str, gateway: QueryGatewaySetting, key: str, identity: QueryIdentity, settings: Settings, send: Any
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
            return auth_failure()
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
        if code in ("sql", "time_limit"):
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

    def release_statement(self, path: str) -> None:
        # The gateway runs one statement per person: end the one this handle names, still open after its first page.
        try:
            self.cancel(path)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise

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
            timeout=DISCOVERY_TIMEOUT_SECONDS,
            params=params,
        )
        status = response.status_code
        if status == 401:
            raise auth_failure()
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
