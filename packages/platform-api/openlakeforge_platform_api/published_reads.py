"""The `published` section of the governed-context reads: what OpenMetadata holds, as the signed-in person sees it.

Every call goes through `reads._read_openmetadata`, so it carries the caller's own token and OpenMetadata decides what
that person may read, as for `olf domain list`; the API holds no OpenMetadata credential and takes no path from a
request. Each outcome is a section state, never an HTTP error and never an empty list: an entity OpenMetadata does not
hold is `not_published`, a refused read is `permission_denied`, and an OpenMetadata that cannot answer is
`openmetadata_unavailable`.
"""

from __future__ import annotations

import html
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, TypeVar

from fastapi import HTTPException, Request
from openlakeforge_core.inventory import Product
from openlakeforge_core.semantic import SemanticMetric
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.glossary_publish import om_fqns
from openlakeforge_services.openmetadata import OpenMetadataClient, fqn_part
from openlakeforge_services.semantic_publish import metric_name

from openlakeforge_platform_api import reads
from openlakeforge_platform_api.context_models import (
    OwnerRef,
    PublishedColumn,
    PublishedConstraint,
    PublishedDataProduct,
    PublishedMetric,
    PublishedProduct,
    PublishedTable,
    PublishedTerm,
    Section,
)
from openlakeforge_platform_api.declared_source import DeclaredProject

MAX_TEXT = 2000
# A product's Gold schema holds a handful of tables; this bounds a schema that holds more.
MAX_TABLES = 60

S = TypeVar("S", bound=Section)


def clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


def _entity(client: OpenMetadataClient, collection: str, fqn: str, fields: str) -> Mapping[str, Any] | None:
    """The entity named `fqn`, or None when OpenMetadata holds none.

    A 404 that names an unknown user is not an absent entity: it is left to `_read_openmetadata`, which registers
    the person and reads again.
    """
    try:
        return client.request(
            "GET", f"/api/v1/{collection}/name/{urllib.parse.quote(fqn, safe='')}", params={"fields": fields}
        )
    except ServiceClientError as exc:
        if exc.status == 404 and "user instance for" not in str(exc):
            return None
        raise


def _section(request: Request, empty: Callable[..., S], what: str, read: Callable[[OpenMetadataClient], S | None]) -> S:
    """`read`'s section, or the `empty` one that says why there is none."""
    if not request.app.state.settings.openmetadata_url:
        return empty(state="capability_unavailable", reason="this deployment runs without OpenMetadata")
    try:
        found = reads._read_openmetadata(request, read)
    except HTTPException as exc:
        state = "permission_denied" if exc.status_code in (401, 403) else "openmetadata_unavailable"
        return empty(state=state, reason=str(exc.detail))
    return found if found is not None else empty(state="not_published", reason=f"{what} is not in OpenMetadata yet")


def undeclared(request: Request, empty: Callable[..., S]) -> S:
    """The section when the declared project could not be read, so the entity to look up cannot be named."""
    if not request.app.state.settings.openmetadata_url:
        return empty(state="capability_unavailable", reason="this deployment runs without OpenMetadata")
    return empty(state="unknown", reason="the declared project could not be read, so what to look up is not known")


def _when(*entities: Mapping[str, Any]) -> str | None:
    """The newest `updatedAt` (epoch milliseconds) of the entities, as UTC."""
    stamps = [e["updatedAt"] for e in entities if isinstance(e.get("updatedAt"), int | float)]
    return datetime.fromtimestamp(max(stamps) / 1000, UTC).isoformat(timespec="seconds") if stamps else None


def _owners(entity: Mapping[str, Any], field: str = "owners") -> list[OwnerRef]:
    return [
        OwnerRef(type=str(o.get("type") or ""), ref=str(o.get("name") or o.get("displayName") or ""))
        for o in entity.get(field) or []
    ]


def _fqn(reference: Mapping[str, Any]) -> str:
    return str(reference.get("fullyQualifiedName") or reference.get("name") or "")


def _names(entity: Mapping[str, Any], field: str) -> list[str]:
    return [_fqn(e) for e in entity.get(field) or []]


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def metric(request: Request, stage: str, declared: SemanticMetric, content_hash: str) -> PublishedMetric:
    name = metric_name(declared, stage)

    def read(client: OpenMetadataClient) -> PublishedMetric | None:
        entity = _entity(client, "metrics", fqn_part(name), "owners,tags,domains,dataProducts,extension")
        if entity is None:
            return None
        extension = entity.get("extension") or {}
        published_hash = _text(extension.get("olfContentHash"))
        return PublishedMetric(
            state="ok",
            as_of=_when(entity),
            fqn=_text(entity.get("fullyQualifiedName")) or name,
            metric_type=_text(entity.get("metricType")),
            # OpenMetadata returns the SQL with its quotes HTML-escaped (the publisher compares it unescaped too).
            expression=_text(html.unescape((entity.get("metricExpression") or {}).get("code") or "")),
            glossary_terms=[t["tagFQN"] for t in entity.get("tags") or [] if t.get("source") == "Glossary"],
            owners=_owners(entity),
            domains=_names(entity, "domains"),
            data_products=_names(entity, "dataProducts"),
            ossie_version=_text(extension.get("olfOssieVersion")),
            source_file=_text(extension.get("olfSourceFile")),
            content_hash=published_hash,
            in_sync=None if published_hash is None else published_hash == content_hash,
        )

    return _section(request, PublishedMetric, f"metric {name}", read)


def term(request: Request, project: DeclaredProject, fqn: str) -> PublishedTerm:
    om_fqn = om_fqns(project.inventory.glossaries)[fqn]

    def read(client: OpenMetadataClient) -> PublishedTerm | None:
        entity = _entity(client, "glossaryTerms", om_fqn, "owners,reviewers,relatedTerms")
        if entity is None:
            return None
        return PublishedTerm(
            state="ok",
            as_of=_when(entity),
            fqn=_text(entity.get("fullyQualifiedName")) or om_fqn,
            display_name=_text(entity.get("displayName")),
            description=clip(entity.get("description") or ""),
            synonyms=[str(s) for s in entity.get("synonyms") or []],
            status=_text(entity.get("entityStatus")),
            owners=_owners(entity),
            reviewers=_owners(entity, "reviewers"),
            # On 1.13.6 a relation is `{term: <reference>, relationType}`, not a bare reference.
            related_terms=[_fqn(relation.get("term") or {}) for relation in entity.get("relatedTerms") or []],
        )

    return _section(request, PublishedTerm, f"glossary term {om_fqn}", read)


def _table(entity: Mapping[str, Any]) -> PublishedTable:
    return PublishedTable(
        name=str(entity.get("name") or ""),
        fqn=str(entity.get("fullyQualifiedName") or ""),
        constraints=[
            PublishedConstraint(
                type=str(c.get("constraintType") or ""),
                columns=[str(column) for column in c.get("columns") or []],
                referred_columns=[str(column) for column in c.get("referredColumns") or []],
                relationship_type=_text(c.get("relationshipType")),
            )
            for c in entity.get("tableConstraints") or []
        ],
        columns=[
            PublishedColumn(name=str(c.get("name") or ""), description=clip(c.get("description") or ""))
            for c in entity.get("columns") or []
        ],
    )


def _tables(client: OpenMetadataClient, schema_fqn: str) -> tuple[list[Mapping[str, Any]], str]:
    """The tables of one schema (a single bounded page) and why they could not be read, when they could not."""
    try:
        page = client.request(
            "GET",
            "/api/v1/tables",
            params={"databaseSchema": schema_fqn, "fields": "tableConstraints,columns", "limit": MAX_TABLES},
        )
    except ServiceClientError as exc:
        if exc.status == 403:
            return [], "OpenMetadata denied reading the tables to this user"
        return [], "OpenMetadata could not list the tables"
    return list(page.get("data") or []), ""


def gold_schema_fqn(request: Request, stage: str, product_: Product) -> str | None:
    """The OpenMetadata FQN of the product's Gold schema in this stage, or None when no database is named for it."""
    settings = request.app.state.settings
    database = settings.openmetadata_databases.get(stage)
    prefix = settings.superset_schema_prefixes.get(stage, "")
    return f"{database}.{prefix}{product_.gold_namespace}" if database else None


def product(request: Request, stage: str, product_: Product) -> PublishedProduct:
    schema_fqn = gold_schema_fqn(request, stage, product_)

    def read(client: OpenMetadataClient) -> PublishedProduct | None:
        entity = _entity(client, "dataProducts", product_.name, "domains,owners")
        # The data product is read first: it is the call that registers a person OpenMetadata has not seen.
        tables: Sequence[Mapping[str, Any]] = []
        why = "the stage has no OpenMetadata database named, so its tables are not looked up"
        if schema_fqn:
            tables, why = _tables(client, schema_fqn)
        shown = [_table(t) for t in tables]
        when = _when(*([entity] if entity else []), *tables)
        if entity is None:
            return PublishedProduct(
                state="not_published",
                reason=f"data product {product_.name} is not in OpenMetadata yet",
                as_of=when,
                tables=shown,
                tables_reason=why,
            )
        return PublishedProduct(
            state="ok",
            as_of=when,
            data_product=PublishedDataProduct(
                name=str(entity.get("name") or product_.name),
                fqn=str(entity.get("fullyQualifiedName") or product_.name),
                domains=_names(entity, "domains"),
                owners=_owners(entity),
            ),
            tables=shown,
            tables_reason=why,
        )

    return _section(request, PublishedProduct, f"data product {product_.name}", read)
