"""The engine behind a person's SQL: what the query and discovery routes ask of it, and what both engines share.

A backend is built per request for one stage and one person (`query_engine.py`), and runs everything as that person
(ADR 0019, ADR 0021). It answers failures as the contract's HTTP statuses, so a route never sees an engine's own
exceptions. A query's continuation is a path the backend gave out; the signed ids and cursors in `queries.py` carry
it, and the backend alone knows where it leads. Trino is one backend (`query_backend_trino.py`), DuckDB the other
(`query_backend_duckdb.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from fastapi import HTTPException

DISCOVERY_TIMEOUT_SECONDS = 30.0
READ_ONLY_REFUSAL = (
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

    def open_pod(self) -> bool:
        """Ask for the person's pod; True once it is ready, False while it starts. 404 where the engine has none."""
        ...

    def cancel(self, path: str) -> None: ...

    def release_statement(self, path: str) -> None:
        """Before an export runs a statement again: end the one still open at `path`, where the engine would refuse
        a second beside it. One already gone is fine."""
        ...

    def run(self, sql: str, schema: str | None, max_rows: int) -> QueryRows:
        """Run an already-checked statement to its end, or to `max_rows` (then `truncated`)."""
        ...

    def list_schemas(self, q: str, after: str | None, limit: int) -> list[str]:
        """Up to `limit + 1` schema names, in order, past `after`."""
        ...

    def list_tables(self, schema: str, q: str, after: str | None, limit: int) -> list[tuple[str, str]]:
        """Up to `limit + 1` (name, type) pairs, in order, past `after`; type is Trino's `BASE TABLE` or `VIEW`."""
        ...


def auth_failure() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Trino refused the token",
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )
