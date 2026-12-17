"""The OpenMetadata source that crawls one stage's catalog from Polaris (ADR 0007 D3).

OpenMetadata 1.13 removed its Iceberg connector and keeps `CustomDatabase` for a source like this one. The file
runs inside the pinned `ingestion-base` image, which has neither `olf` nor PyIceberg: the crawl pod writes it to
`/tmp`, so it imports the standard library and the image's own `metadata` package only. Polaris returns a table's
schema, comments and properties in its load-table response, so no data file and no storage credential is needed.
"""

from __future__ import annotations

import json
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any

from metadata.generated.schema.api.data.createDatabase import CreateDatabaseRequest
from metadata.generated.schema.api.data.createDatabaseSchema import CreateDatabaseSchemaRequest
from metadata.generated.schema.api.data.createTable import CreateTableRequest
from metadata.generated.schema.entity.data.table import TableType
from metadata.generated.schema.entity.services.ingestionPipelines.status import StackTraceError
from metadata.generated.schema.metadataIngestion.workflow import Source as WorkflowSource
from metadata.ingestion.api.models import Either
from metadata.ingestion.source.database.database_service import DatabaseServiceSource

Json = dict[str, Any]

# Iceberg's primitive types: the OpenMetadata type, and the name Trino shows for it.
_TYPES = {
    "boolean": ("BOOLEAN", "boolean"),
    "int": ("INT", "integer"),
    "long": ("BIGINT", "bigint"),
    "float": ("FLOAT", "real"),
    "double": ("DOUBLE", "double"),
    "decimal": ("DECIMAL", "decimal"),
    "date": ("DATE", "date"),
    "time": ("TIME", "time"),
    "timestamp": ("TIMESTAMP", "timestamp"),
    "timestamptz": ("TIMESTAMPZ", "timestamp with time zone"),
    "string": ("VARCHAR", "varchar"),
    "uuid": ("UUID", "uuid"),
    "fixed": ("VARBINARY", "varbinary"),
    "binary": ("VARBINARY", "varbinary"),
}
_NESTED = {"struct": "STRUCT", "list": "ARRAY", "map": "MAP"}


def _base(iceberg_type: str) -> str:
    """`decimal(18, 2)` and `fixed[16]` without their parameters."""
    return iceberg_type.split("(")[0].split("[")[0]


def _data_type(iceberg_type: str | Json) -> str:
    if isinstance(iceberg_type, dict):
        return _NESTED[iceberg_type["type"]]
    return _TYPES.get(_base(iceberg_type), ("UNKNOWN", ""))[0]


def _display(iceberg_type: str | Json) -> str:
    if isinstance(iceberg_type, str):
        base = _base(iceberg_type)
        if base == "decimal":
            return iceberg_type.replace(" ", "")
        return _TYPES.get(base, ("", iceberg_type))[1]
    if iceberg_type["type"] == "list":
        return f"array<{_display(iceberg_type['element'])}>"
    if iceberg_type["type"] == "map":
        return f"map<{_display(iceberg_type['key'])},{_display(iceberg_type['value'])}>"
    return "struct<" + ",".join(f"{f['name']}:{_display(f['type'])}" for f in iceberg_type["fields"]) + ">"


def _fqn(*names: str) -> str:
    """A fully qualified name as OpenMetadata writes it: a name with a dot, which Polaris allows, is quoted."""
    return ".".join(f'"{name}"' if "." in name else name for name in names)


def column(field: Json) -> Json:
    """An Iceberg schema field as an OpenMetadata column."""
    iceberg_type = field["type"]
    result: Json = {
        "name": field["name"],
        "dataType": _data_type(iceberg_type),
        "dataTypeDisplay": _display(iceberg_type),
        "description": field.get("doc") or None,
        "constraint": "NOT_NULL" if field["required"] else "NULL",
    }
    if result["dataType"] in ("VARCHAR", "VARBINARY"):
        result["dataLength"] = 1  # OpenMetadata refuses these without a length, and Iceberg has none
    elif result["dataType"] == "DECIMAL":
        precision, scale = iceberg_type[len("decimal(") : -1].split(",")
        result |= {"precision": int(precision), "scale": int(scale)}
    elif result["dataType"] == "ARRAY":
        result["arrayDataType"] = _data_type(iceberg_type["element"])
        iceberg_type = iceberg_type["element"]
    if isinstance(iceberg_type, dict) and iceberg_type["type"] == "struct":
        result["children"] = [column(child) for child in iceberg_type["fields"]]
    return result


class PolarisSource(DatabaseServiceSource):
    """Subclassed for its topology, which is what honours `overrideMetadata` and keeps people's tags."""

    def __init__(self, config: Any, metadata: Any) -> None:
        super().__init__()
        self.config = config
        self.metadata = metadata
        self.source_config = config.sourceConfig.config
        self.service_connection = config.serviceConnection.root.config
        options = self.service_connection.connectionOptions.root
        self.catalog = options["catalog"]
        self._token = options["token"]
        self._url = f"{options['uri'].rstrip('/')}/v1/{urllib.parse.quote(self.catalog, safe='')}/namespaces"

    @classmethod
    def create(cls, config_dict: Json, metadata: Any, pipeline_name: str | None = None) -> PolarisSource:
        return cls(WorkflowSource.model_validate(config_dict), metadata)

    def _get(self, *path: str, **query: str) -> Json:
        url = "/".join([self._url, *(urllib.parse.quote(part, safe="") for part in path)])
        request = urllib.request.Request(
            f"{url}?{urllib.parse.urlencode(query)}", headers={"Authorization": f"Bearer {self._token}"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def _list(self, key: str, *path: str) -> Iterator[Any]:
        token: str | None = ""
        while token is not None:
            page = self._get(*path, pageToken=token)
            yield from page[key]
            token = page.get("next-page-token") or None

    def prepare(self) -> None: ...

    def test_connection(self) -> None: ...

    def close(self) -> None: ...

    def get_database_names(self) -> Iterator[str]:
        yield self.catalog

    def yield_database(self, database_name: str) -> Iterator[Either]:
        request = CreateDatabaseRequest(name=database_name, service=self.context.get().database_service)
        yield Either(right=request)
        self.register_record_database_request(request)

    def get_database_schema_names(self) -> Iterator[str]:
        for namespace in self._list("namespaces"):
            yield namespace[0]  # only top-level namespaces are listed; OpenLakeForge nests none

    def yield_database_schema(self, schema_name: str) -> Iterator[Either]:
        request = CreateDatabaseSchemaRequest(
            name=schema_name, database=_fqn(self.context.get().database_service, self.catalog)
        )
        yield Either(right=request)
        self.register_record_schema_request(request)

    def get_tables_name_and_type(self) -> Iterator[tuple[str, Any]]:
        for table in self._list("identifiers", self.context.get().database_schema, "tables"):
            yield table["name"], TableType.Iceberg

    def yield_table(self, table_name_and_type: tuple[str, Any]) -> Iterator[Either]:
        name, table_type = table_name_and_type
        context = self.context.get()
        try:
            table = self._get(context.database_schema, "tables", name)["metadata"]
            schema = next(s for s in table["schemas"] if s["schema-id"] == table["current-schema-id"])
            request = CreateTableRequest(
                name=name,
                tableType=table_type,
                description=table.get("properties", {}).get("comment") or None,
                columns=[column(field) for field in schema["fields"]],
                databaseSchema=_fqn(context.database_service, self.catalog, context.database_schema),
            )
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                return  # dropped since it was listed
            # Reported, so the Job fails (the workflow's successThreshold is 100), but the other tables are still
            # crawled.
            yield Either(
                left=StackTraceError(
                    name=f"{context.database_schema}.{name}", error=str(exc), stackTrace=traceback.format_exc()
                )
            )
            return
        yield Either(right=request)
        self.register_record(request)

    def yield_tag(self, schema_name: str) -> Iterator[Any]:
        yield from ()

    def get_stored_procedures(self) -> Iterator[Any]:
        yield from ()

    def yield_stored_procedure(self, stored_procedure: Any) -> Iterator[Any]:
        yield from ()
