"""The one place that asks which engine the deployment runs (`settings.query_engine`): the backend factory, and what
differs between the engines where no backend exists, having no person or no query to run."""

from __future__ import annotations

from collections.abc import Container

from fastapi import HTTPException, Request

from openlakeforge_platform_api.query_backend import QueryBackend
from openlakeforge_platform_api.query_backend_duckdb import DuckDBBackend
from openlakeforge_platform_api.query_backend_trino import TrinoBackend
from openlakeforge_platform_api.query_identity import QueryIdentity
from openlakeforge_platform_api.settings import Settings


def query_backend(request: Request, stage: str, identity: QueryIdentity) -> QueryBackend:
    """The stage's backend for this person, or 404 where the stage offers no query."""
    settings: Settings = request.app.state.settings
    if settings.query_engine == "duckdb":
        gateway = settings.query_gateways.get(stage)
        if gateway is None:
            raise HTTPException(status_code=404, detail=f"stage {stage!r} offers no query")
        key: str | None = request.app.state.query_gateway_keys.get(stage)
        if key is None:
            raise HTTPException(status_code=503, detail="query execution is unavailable: no gateway key is configured")
        return DuckDBBackend(stage, gateway, key, identity, settings, request.app.state.query_send)
    endpoint = settings.query_endpoints.get(stage)
    if endpoint is None:
        raise HTTPException(status_code=404, detail=f"stage {stage!r} offers no query")
    return TrinoBackend(stage, endpoint, identity, settings, request.app.state.query_send)


def served_stages(request: Request) -> Container[str]:
    """The stages the selected engine can serve."""
    settings: Settings = request.app.state.settings
    # With duckdb a stage is served by its gateway, and without that stage's key its routes answer 503.
    return request.app.state.query_gateway_keys if settings.query_engine == "duckdb" else settings.query_endpoints


def table_prefix(settings: Settings, stage: str) -> str | None:
    """What a person's query writes before `<schema>.<table>` in `stage`, or None when the stage offers no query."""
    if settings.query_engine == "duckdb":
        # The query gateway attaches the stage's catalog as `lake` on every person's pod, whatever its Polaris name.
        return "lake." if stage in settings.query_gateways else None
    endpoint = settings.query_endpoints.get(stage)
    if endpoint is None:
        return None
    # A stage whose catalog shares schemas with other stages prefixes its own (AWS Glue); none locally.
    prefix = settings.superset_schema_prefixes.get(stage, "")
    return f"{endpoint.catalog}.{prefix}"
