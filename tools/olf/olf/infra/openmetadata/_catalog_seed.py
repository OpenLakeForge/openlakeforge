"""The catalog half of the OpenMetadata bootstrap: OpenLineage, the lakehouse service, stage databases.

Every call is a PUT upsert, so a rerun converges.
"""

from __future__ import annotations

from dataclasses import dataclass

from openlakeforge_services.openmetadata import OpenMetadataClient

_UPSERT = (200, 201)
# dbt-duckdb's namespace is its database file, and the duckdb compute engine keeps none (ADR 0007 D7).
DUCKDB_NAMESPACE = "duckdb://:memory:"


@dataclass(frozen=True)
class CatalogSeed:
    """What the catalog steps write: one service, and a database (with the same schemas) per governed stage."""

    service: str
    display_name: str
    # Every `trino://host:port` a governed stage's dbt-trino can name datasets by (each stage's coordinator, on its
    # plain HTTP port, the only listener, ADR 0016 D1): all map to the one service or Gold lineage splits. The first
    # is the service's connection address.
    trino_namespaces: tuple[str, ...]
    pipeline_service: str  # OpenLineage's default pipeline service for the canonical stage
    databases: tuple[str, ...] = ()
    schemas: tuple[str, ...] = ()
    # The catalog's REST address, by which dbt-polars names datasets. Unmapped, OpenMetadata drops most Gold edges.
    catalog_uri: str = ""


def enable_openlineage(client: OpenMetadataClient, seed: CatalogSeed) -> None:
    """Native OpenLineage ingestion for dbt and Floe, all mapped onto the catalog service."""
    namespaces = (*seed.trino_namespaces, seed.catalog_uri, DUCKDB_NAMESPACE, seed.service)
    mapping = {namespace: seed.service for namespace in namespaces if namespace}
    client.request(
        "PUT",
        "/api/v1/system/settings",
        ok_statuses=_UPSERT,
        json_body={
            "config_type": "openLineageSettings",
            "config_value": {
                "enabled": True,
                "autoCreateEntities": True,
                "eventTypeFilter": ["COMPLETE"],
                "defaultPipelineService": seed.pipeline_service,
                "namespaceToServiceMapping": mapping,
            },
        },
    )


def ensure_lakehouse_service(client: OpenMetadataClient, seed: CatalogSeed) -> None:
    """The service the crawl fills. Its type and connection stay Trino: the profiler queries through it, and
    OpenMetadata refuses to change a service's type in place (ADR 0007 D3)."""
    host_port = seed.trino_namespaces[0].removeprefix("trino://")
    client.request(
        "PUT",
        "/api/v1/services/databaseServices",
        ok_statuses=_UPSERT,
        json_body={
            "name": seed.service,
            "displayName": seed.display_name,
            "serviceType": "Trino",
            "connection": {"config": {"type": "Trino", "hostPort": host_port, "username": "openmetadata"}},
        },
    )


def ensure_stage_databases(client: OpenMetadataClient, seed: CatalogSeed) -> None:
    """A `<service>.<database>` entity per governed stage, with its schemas.

    `deploy-metadata` seeds a stage's tables under that root and OpenMetadata rejects a
    schema whose database does not resolve.
    """
    for database in seed.databases:
        client.request(
            "PUT",
            "/api/v1/databases",
            ok_statuses=_UPSERT,
            json_body={"name": database, "service": seed.service},
        )
        for schema in seed.schemas:
            client.request(
                "PUT",
                "/api/v1/databaseSchemas",
                ok_statuses=_UPSERT,
                json_body={"name": schema, "database": f"{seed.service}.{database}"},
            )


def bootstrap_catalog(client: OpenMetadataClient, seed: CatalogSeed) -> None:
    enable_openlineage(client, seed)
    ensure_lakehouse_service(client, seed)
    ensure_stage_databases(client, seed)
