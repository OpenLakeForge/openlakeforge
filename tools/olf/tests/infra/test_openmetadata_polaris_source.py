"""The crawl's Polaris source, with Polaris faked and the `metadata` package (only in the crawl image) stubbed."""

from __future__ import annotations

import importlib
import io
import json
import sys
import types
import urllib.error
import urllib.parse
from types import SimpleNamespace
from typing import Any

import pytest

_STUBS = {
    "metadata.generated.schema.api.data.createDatabase": ["CreateDatabaseRequest"],
    "metadata.generated.schema.api.data.createDatabaseSchema": ["CreateDatabaseSchemaRequest"],
    "metadata.generated.schema.api.data.createTable": ["CreateTableRequest"],
    "metadata.generated.schema.entity.data.table": ["TableType"],
    "metadata.generated.schema.entity.services.ingestionPipelines.status": ["StackTraceError"],
    "metadata.generated.schema.metadataIngestion.workflow": ["Source"],
    "metadata.ingestion.api.models": ["Either"],
}
BASE = "http://polaris/api/catalog/v1/lakehouse_dev/namespaces"


class _Topology:
    def __init__(self) -> None:
        self.seen = SimpleNamespace(database_service="polaris", database_schema="sales_silver")
        self.context = SimpleNamespace(get=lambda: self.seen)

    def register_record(self, _request: Any) -> None: ...

    register_record_database_request = register_record_schema_request = register_record


@pytest.fixture
def module(monkeypatch: pytest.MonkeyPatch):
    for name, attributes in _STUBS.items():
        stub = types.ModuleType(name)
        for attribute in attributes:
            setattr(stub, attribute, type(attribute, (SimpleNamespace,), {}))
        monkeypatch.setitem(sys.modules, name, stub)
    sys.modules["metadata.generated.schema.entity.data.table"].TableType.Iceberg = "Iceberg"  # type: ignore[attr-defined]
    service = types.ModuleType("metadata.ingestion.source.database.database_service")
    service.DatabaseServiceSource = _Topology  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, service.__name__, service)
    name = "olf.infra.openmetadata.polaris_source"
    monkeypatch.delitem(sys.modules, name, raising=False)
    yield importlib.import_module(name)
    sys.modules.pop(name, None)


@pytest.fixture
def source(module, monkeypatch: pytest.MonkeyPatch):
    """A source whose Polaris answers from `source.responses`, keyed by URL without its query plus the page token."""
    options = {"uri": "http://polaris/api/catalog/", "catalog": "lakehouse_dev", "token": "tok"}
    connection = SimpleNamespace(connectionOptions=SimpleNamespace(root=options))
    made = module.PolarisSource(
        SimpleNamespace(
            sourceConfig=SimpleNamespace(config=None),
            serviceConnection=SimpleNamespace(root=SimpleNamespace(config=connection)),
        ),
        None,
    )
    made.responses = {}

    def urlopen(request, **_: Any):
        assert request.headers["Authorization"] == "Bearer tok"
        url, _, query = request.full_url.partition("?")
        page = urllib.parse.parse_qs(query).get("pageToken", [""])[0]
        answer = made.responses[(url.removeprefix(BASE), page)]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "no", None, None)  # type: ignore[arg-type]
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr(module.urllib.request, "urlopen", urlopen)
    return made


def _field(iceberg_type: Any, **extra: Any) -> dict[str, Any]:
    return {"id": 1, "name": "c", "required": False, "type": iceberg_type, **extra}


@pytest.mark.parametrize(
    ("iceberg_type", "expected"),
    [
        ("long", {"dataType": "BIGINT", "dataTypeDisplay": "bigint"}),
        ("timestamptz", {"dataType": "TIMESTAMPZ", "dataTypeDisplay": "timestamp with time zone"}),
        ("string", {"dataType": "VARCHAR", "dataTypeDisplay": "varchar", "dataLength": 1}),
        ("fixed[16]", {"dataType": "VARBINARY", "dataTypeDisplay": "varbinary", "dataLength": 1}),
        ("decimal(18, 2)", {"dataType": "DECIMAL", "dataTypeDisplay": "decimal(18,2)", "precision": 18, "scale": 2}),
        ("variant", {"dataType": "UNKNOWN", "dataTypeDisplay": "variant"}),
        (
            {"type": "map", "key": "string", "value": "decimal(9, 3)"},
            {"dataType": "MAP", "dataTypeDisplay": "map<varchar,decimal(9,3)>"},
        ),
        (
            {"type": "list", "element": "int"},
            {"dataType": "ARRAY", "arrayDataType": "INT", "dataTypeDisplay": "array<integer>"},
        ),
    ],
)
def test_iceberg_types_become_openmetadata_types(module, iceberg_type: Any, expected: dict[str, Any]) -> None:
    assert module.column(_field(iceberg_type)) == {"name": "c", "description": None, "constraint": "NULL", **expected}


def test_a_list_of_structs_keeps_the_nested_columns_and_their_comments(module) -> None:
    struct = {"type": "struct", "fields": [_field("date", name="day", doc="The day", required=True)]}

    column = module.column(_field({"type": "list", "element": struct}))

    assert (column["arrayDataType"], column["dataTypeDisplay"]) == ("STRUCT", "array<struct<day:date>>")
    assert column["children"] == [
        {
            "name": "day",
            "dataType": "DATE",
            "dataTypeDisplay": "date",
            "description": "The day",
            "constraint": "NOT_NULL",
        }
    ]


def test_every_page_of_namespaces_is_crawled(source) -> None:
    source.responses = {
        ("", ""): {"namespaces": [["sales_silver"]], "next-page-token": "p2"},
        ("", "p2"): {"namespaces": [["sales_core_gold"]], "next-page-token": None},
    }

    assert list(source.get_database_schema_names()) == ["sales_silver", "sales_core_gold"]


def test_a_table_is_published_from_its_current_schema(source) -> None:
    source.responses[("/sales_silver/tables/accounts", "")] = {
        "metadata": {
            "current-schema-id": 1,
            "schemas": [
                {"schema-id": 0, "fields": [_field("int", name="old")]},
                {"schema-id": 1, "fields": [_field("long", name="account_id", doc="The key")]},
            ],
            "properties": {"comment": "Customer accounts"},
        }
    }

    [result] = source.yield_table(("accounts", "Iceberg"))

    table = result.right
    assert (table.name, table.description, table.databaseSchema) == (
        "accounts",
        "Customer accounts",
        "polaris.lakehouse_dev.sales_silver",
    )
    assert [(column["name"], column["description"]) for column in table.columns] == [("account_id", "The key")]


def test_a_dropped_table_is_skipped_and_any_other_error_is_reported(source) -> None:
    source.responses = {("/sales_silver/tables/gone", ""): 404, ("/sales_silver/tables/denied", ""): 403}

    assert list(source.yield_table(("gone", "Iceberg"))) == []
    [denied] = source.yield_table(("denied", "Iceberg"))
    assert denied.left.name == "sales_silver.denied"
    assert "403" in denied.left.error


def test_a_namespace_with_a_dot_is_quoted_in_the_names_that_reference_it(source) -> None:
    source.context.get().database_schema = "sales.v2"
    source.responses[("/sales.v2/tables/t", "")] = {
        "metadata": {"current-schema-id": 0, "schemas": [{"schema-id": 0, "fields": [_field("long")]}]}
    }

    [result] = source.yield_table(("t", "Iceberg"))

    assert result.right.databaseSchema == 'polaris.lakehouse_dev."sales.v2"'
