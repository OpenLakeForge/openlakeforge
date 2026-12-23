"""Schema and table discovery for the Portal's SQL explorer, run through Trino as the signed-in person.

Every statement carries the person's own token (`trino_identity`), so Polaris decides which schemas and tables
come back; nothing is cached, and the API holds no metadata credential. The catalog is the stage's, from settings.
Discovery never sets `X-Trino-Schema` (only a query submit may, in queries.py): the explorer's Schema filter is the
UI's, and its SQL names `schema.table` itself.
"""

from __future__ import annotations

import base64

from fastapi import Depends, HTTPException, Query, Request

from openlakeforge_platform_api.models import (
    QueryCapabilities,
    QueryStage,
    QueryStageCapability,
    Schemas,
    Table,
    Tables,
)
from openlakeforge_platform_api.query_backend import query_backend
from openlakeforge_platform_api.query_identity import TrinoIdentity, trino_identity

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
EXPORT_FORMATS = ["csv", "json"]


def _decode(cursor: str) -> str:
    try:
        return base64.b64decode(cursor, altchars=b"-_", validate=True).decode()
    except ValueError as exc:  # binascii.Error and the unicode errors are all ValueErrors
        raise HTTPException(status_code=400, detail="the cursor is not one this API issued") from exc


def _encode(name: str) -> str:
    return base64.urlsafe_b64encode(name.encode()).decode()


def query_capabilities(request: Request) -> QueryCapabilities:
    settings = request.app.state.settings
    # Without the signing key every query route answers 503, so no stage is offered.
    ready = settings.person_query and request.app.state.query_signing_key is not None
    # With duckdb a stage is served by its gateway, and without that stage's key its routes answer 503.
    served = request.app.state.query_gateway_keys if settings.query_engine == "duckdb" else settings.query_endpoints
    stages = [stage for stage in settings.stages if stage in served] if ready else []
    return QueryCapabilities(
        query_available=bool(stages),
        stages=[
            QueryStage(
                stage=stage,
                query=QueryStageCapability(engine=settings.query_engine, available=True, export_formats=EXPORT_FORMATS),
            )
            for stage in stages
        ],
    )


def list_schemas(
    request: Request,
    stage: str,
    q: str = "",
    cursor: str | None = None,
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    identity: TrinoIdentity = Depends(trino_identity),  # noqa: B008
) -> Schemas:
    backend = query_backend(request, stage, identity)
    names = backend.list_schemas(q, _decode(cursor) if cursor else None, limit)
    return Schemas(schemas=names[:limit], next_cursor=_encode(names[limit - 1]) if len(names) > limit else None)


def list_tables(
    request: Request,
    stage: str,
    schema: str,
    q: str = "",
    cursor: str | None = None,
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    identity: TrinoIdentity = Depends(trino_identity),  # noqa: B008
) -> Tables:
    backend = query_backend(request, stage, identity)
    rows = backend.list_tables(schema, q, _decode(cursor) if cursor else None, limit)
    tables = [Table(name=name, type="view" if kind == "VIEW" else "table") for name, kind in rows[:limit]]
    return Tables(tables=tables, next_cursor=_encode(rows[limit - 1][0]) if len(rows) > limit else None)
