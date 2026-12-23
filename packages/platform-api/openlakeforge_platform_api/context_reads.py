"""Read routes for governed business context: glossary terms, Ossie metrics and a product's semantic context.

Declared content comes from the stage's activated project revision (`declared_source`), so it is the same on Slim and
Full and never touches OpenMetadata. The stage in the path is what the permission matrix checks, so no filter can
reach a stage the caller may not read. `published` is read from OpenMetadata for one item (`published_reads`) and a
product's `observed` from OpenMetadata's profiles and the observed SLA (`observed_reads`); what is not read answers
`capability_unavailable` where OpenMetadata is not deployed and `unknown` where it is, instead of inventing a value.
Nothing here returns a row or a sample value.
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from fastapi import HTTPException, Query, Request
from openlakeforge_core.glossary import GlossaryTerm
from openlakeforge_core.governance import EntityRef
from openlakeforge_core.inventory import Product
from openlakeforge_core.semantic import AiContext as CoreAiContext
from openlakeforge_core.semantic import SemanticDataset, SemanticMetric, SemanticModel
from openlakeforge_services.semantic_publish import metric_terms, metric_type

from openlakeforge_platform_api import declared_source, published_reads
from openlakeforge_platform_api.context_models import (
    AiContext,
    ColumnContext,
    ColumnLink,
    DatasetContext,
    DeclaredSla,
    DependencyContext,
    GlossarySearch,
    GlossarySearchDeclared,
    GlossaryTermContext,
    GlossaryTermDeclared,
    JoinPath,
    MetricContext,
    MetricDeclared,
    MetricDetail,
    MetricList,
    MetricListDeclared,
    MetricSummary,
    OwnerRef,
    Page,
    ProductContext,
    ProductDeclared,
    PublishedMetric,
    PublishedProduct,
    PublishedTerm,
    Section,
    TermDetail,
    TermSummary,
)
from openlakeforge_platform_api.declared_source import DeclaredProject, DeclaredUnavailable

log = logging.getLogger(__name__)

MAX_PAGE = 100
MAX_QUERY = 200
# A product's context is one response, so it is bounded instead of paged: a wider model reads as truncated.
MAX_DATASETS = 60
MAX_COLUMNS = 300
_clip = published_reads.clip


def _owner(ref: EntityRef | None) -> OwnerRef | None:
    return None if ref is None else OwnerRef(type=ref.type, ref=ref.ref)


def _ai(context: CoreAiContext | None) -> AiContext | None:
    if context is None:
        return None
    return AiContext(
        instructions=_clip(context.instructions),
        synonyms=list(context.synonyms),
        examples=[_clip(example) for example in context.examples],
    )


def _project_path(path: Any) -> str:
    """`path` as the project names it. The revision is read into a scratch directory that is gone by now."""
    parts = PurePosixPath(str(path)).parts
    return "/".join(parts[parts.index("lakehouse_code") :]) if "lakehouse_code" in parts else str(path)


# --- sections ---------------------------------------------------------------------------------------------------


def _section_state(request: Request, what: str) -> Section:
    if not request.app.state.settings.openmetadata_url:
        return Section(state="capability_unavailable", reason="this deployment runs without OpenMetadata")
    return Section(state="unknown", reason=f"{what} is not read from OpenMetadata by this version of the platform API")


def _published(request: Request) -> Section:
    """The published section of a list, which makes no OpenMetadata call: one read per item is one call per row."""
    if not request.app.state.settings.openmetadata_url:
        return Section(state="capability_unavailable", reason="this deployment runs without OpenMetadata")
    return Section(state="unknown", reason="a list does not read OpenMetadata; read one item for its published state")


def _observed(request: Request) -> Section:
    return _section_state(request, "observed quality, freshness and profiles")


def _declared(request: Request, stage: str) -> tuple[DeclaredProject | None, dict[str, Any]]:
    """The stage's declared project and the section fields describing it, or why there is none."""
    settings = request.app.state.settings
    store, bucket = request.app.state.files_store, settings.ops_bucket
    if store is None or not bucket:
        return None, {
            "state": "unknown",
            "reason": "the platform API holds no object-store key for the activated project",
        }
    cache: dict[str, DeclaredProject] = request.app.state.declared_cache
    try:
        active = declared_source.active_activation(store, bucket, stage)
        if active is None:
            return None, {"state": "unknown", "reason": f"no project revision is active on stage {stage!r}"}
        activation, revision = active
        project = cache.get(stage)
        if project is None or project.activation_revision != activation:
            project = declared_source.load_declared(store, bucket, stage, activation, revision)
            cache[stage] = project
    except DeclaredUnavailable as exc:
        cache.pop(stage, None)
        return None, {"state": "unknown", "reason": str(exc)}
    return project, {
        "state": "ok",
        "project_revision": project.project_revision,
        "activation_revision": project.activation_revision,
    }


def _failed(fields: Mapping[str, Any]) -> bool:
    return fields["state"] != "ok"


def _clean_query(q: str) -> str:
    if any(unicodedata.category(char) == "Cc" for char in q):
        raise HTTPException(status_code=422, detail="`q` must not contain control characters")
    return q.strip()


# --- glossary ---------------------------------------------------------------------------------------------------


def _term_summary(term: GlossaryTerm) -> TermSummary:
    return TermSummary(
        fqn=term.fqn,
        glossary=term.glossary,
        name=term.name,
        display_name=term.display_name,
        description=_clip(term.description),
        status=term.status,
    )


def _score(term: GlossaryTerm, needle: str) -> int | None:
    """0 to 3, lowest first, for how well `needle` names `term`; None when it does not match."""
    names = (term.name.lower(), term.display_name.lower(), term.fqn.lower())
    if needle in names:
        return 0
    if any(name.startswith(needle) for name in names):
        return 1
    if any(needle in name for name in names) or any(needle in synonym.lower() for synonym in term.synonyms):
        return 2
    return 3 if needle in term.description.lower() else None


def search_glossary(
    request: Request,
    stage: str,
    q: str = Query(default="", max_length=MAX_QUERY),
    limit: int = Query(default=20, ge=1, le=MAX_PAGE),
    offset: int = Query(default=0, ge=0),
) -> GlossarySearch:
    """The stage's glossary terms whose name, synonym or description contains `q`, best match first.

    An empty `q` lists every term by name. `total` counts the matches, so a client pages with `offset`.
    """
    needle = _clean_query(q).lower()
    project, fields = _declared(request, stage)
    declared = GlossarySearchDeclared(**fields)
    if project is not None:
        matches = sorted(
            (
                (score, term.fqn, term)
                for term in project.inventory.terms.values()
                if (score := 0 if not needle else _score(term, needle)) is not None
            ),
            key=lambda item: (item[0], item[1]),
        )
        declared.terms = [_term_summary(term) for _, _, term in matches[offset : offset + limit]]
        declared.page = Page(total=len(matches), limit=limit, offset=offset)
    return GlossarySearch(
        stage=stage, query=needle, declared=declared, published=_published(request), observed=_observed(request)
    )


def _metric_terms_by_metric(project: DeclaredProject) -> dict[tuple[str, str], tuple[tuple[str, ...], str]]:
    """`(model name, metric)` -> the glossary terms the publisher tags it with and why none, by the publisher's own rule."""
    inventory = project.inventory
    column_terms = {
        column: [term.fqn for term in terms]
        for product in inventory.products
        for column, terms in inventory.column_terms(product.id).items()
    }
    return {
        (model.name, metric.name): metric_terms(model, metric, column_terms)
        for model in project.semantic.models
        for metric in model.metrics
    }


def get_glossary_term(request: Request, stage: str, fqn: str) -> GlossaryTermContext:
    """One glossary term with where it is used: products, domains, dbt columns and metrics."""
    project, fields = _declared(request, stage)
    declared = GlossaryTermDeclared(**fields)
    if project is not None:
        term = project.inventory.terms.get(fqn)
        if term is None:
            raise HTTPException(status_code=404, detail=f"no glossary term {fqn!r}")
        glossary = next(g for g in project.inventory.glossaries if g.name == term.glossary)
        terms_of = _metric_terms_by_metric(project)
        declared.term = TermDetail(
            **_term_summary(term).model_dump(),
            synonyms=list(term.synonyms),
            related_terms=list(term.related_terms),
            parent=term.parent,
            owner=_owner(glossary.owner),
            products=sorted(p.id for p in project.inventory.products if fqn in p.glossary_terms),
            domains=sorted(d.name for d in project.inventory.domains if fqn in d.glossary_terms),
            columns=[
                ColumnLink(product=link.product, model=link.model, column=link.column, file=_project_path(link.path))
                for link in project.inventory.column_term_links
                if fqn in link.terms
            ],
            metrics=sorted(
                f"{model.product}.{metric.name}"
                for model in project.semantic.models
                for metric in model.metrics
                if fqn in terms_of[(model.name, metric.name)][0]
            ),
            file=_project_path(glossary.path),
        )
    published = (
        published_reads.term(request, project, fqn) if project else published_reads.undeclared(request, PublishedTerm)
    )
    return GlossaryTermContext(stage=stage, declared=declared, published=published, observed=_observed(request))


# --- metrics ----------------------------------------------------------------------------------------------------


def _table(request: Request, stage: str, schema: str, table: str) -> str | None:
    """The name a person's query uses for the table in `stage`, or None when the stage offers no query."""
    settings = request.app.state.settings
    if settings.query_engine == "duckdb":
        # The query gateway attaches the stage's catalog as `lake` on every person's pod, whatever its Polaris name.
        return f"lake.{schema}.{table}" if stage in settings.query_gateways else None
    endpoint = settings.query_endpoints.get(stage)
    if endpoint is None:
        return None
    # A stage whose catalog shares schemas with other stages prefixes its own (AWS Glue); none locally.
    prefix = settings.superset_schema_prefixes.get(stage, "")
    return f"{endpoint.catalog}.{prefix}{schema}.{table}"


def _summary(project: DeclaredProject, model: SemanticModel, metric: SemanticMetric) -> MetricSummary:
    domain = next(d.name for d in project.inventory.domains if any(p.id == model.product for p in d.products))
    return MetricSummary(
        name=metric.name,
        product=model.product,
        domain=domain,
        description=_clip(metric.description),
        metric_type=metric_type(metric.expression),
        model=model.name,
    )


def _metrics(project: DeclaredProject, product: str | None) -> list[tuple[SemanticModel, SemanticMetric]]:
    return sorted(
        (
            (model, metric)
            for model in project.semantic.models
            if product is None or model.product == product
            for metric in model.metrics
        ),
        key=lambda item: (item[0].product, item[1].name),
    )


def list_metrics(
    request: Request,
    stage: str,
    product: str = Query(default="", max_length=MAX_QUERY),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    offset: int = Query(default=0, ge=0),
) -> MetricList:
    """The stage's Ossie metrics, by product then name; `product` keeps one product's."""
    project, fields = _declared(request, stage)
    declared = MetricListDeclared(**fields)
    if project is not None:
        found = _metrics(project, product or None)
        declared.metrics = [_summary(project, model, metric) for model, metric in found[offset : offset + limit]]
        declared.page = Page(total=len(found), limit=limit, offset=offset)
    return MetricList(stage=stage, declared=declared, published=_published(request), observed=_observed(request))


def get_metric(
    request: Request,
    stage: str,
    name: str,
    product: str = Query(default="", max_length=MAX_QUERY),
) -> MetricContext:
    """One metric: its expression, `ai_context`, the stage's source table, glossary terms and provenance.

    Two products may each declare a metric of one name; `product` picks one, and without it the request is refused
    as ambiguous rather than answered with a guess.
    """
    project, fields = _declared(request, stage)
    declared = MetricDeclared(**fields)
    if project is not None:
        found = [(model, metric) for model, metric in _metrics(project, product or None) if metric.name == name]
        if not found:
            raise HTTPException(status_code=404, detail=f"no metric {name!r}")
        if len(found) > 1:
            owners = ", ".join(sorted(model.product for model, _ in found))
            raise HTTPException(
                status_code=409, detail=f"metric {name!r} exists in several products ({owners}); pass `product`"
            )
        model, metric = found[0]
        declared.metric = _detail(request, stage, project, model, metric)
        published = published_reads.metric(request, stage, metric, model.content_hash)
    else:
        published = published_reads.undeclared(request, PublishedMetric)
    return MetricContext(stage=stage, declared=declared, published=published, observed=_observed(request))


def _detail(
    request: Request, stage: str, project: DeclaredProject, model: SemanticModel, metric: SemanticMetric
) -> MetricDetail:
    datasets = {dataset.name: dataset for dataset in model.datasets}
    read = list(dict.fromkeys(dataset for dataset, _ in metric.references))
    # One dataset names the metric's source; an expression across several has none, and `references` lists them all.
    source = datasets.get(read[0]) if len(read) == 1 else None
    terms, why = _metric_terms_by_metric(project)[(model.name, metric.name)]
    return MetricDetail(
        **_summary(project, model, metric).model_dump(),
        expression=metric.expression,
        ai_context=_ai(metric.ai_context),
        source_dataset=source.name if source else None,
        source_table=_table(request, stage, source.schema, source.table) if source else None,
        references=[f"{dataset}.{field}" for dataset, field in metric.references],
        glossary_terms=list(terms),
        glossary_terms_reason=why,
        ossie_version=model.version,
        file=model.file,
        content_hash=model.content_hash,
    )


# --- product context --------------------------------------------------------------------------------------------


def _find_product(project: DeclaredProject, product: str) -> Product:
    found = next((p for p in project.inventory.products if p.id == product), None)
    if found is None:
        raise HTTPException(status_code=404, detail=f"no product {product!r}")
    return found


def get_product_context(request: Request, stage: str, product: str) -> ProductContext:
    """A product's facts and dimensions with column descriptions and keys, its join paths, metrics and owners.

    Join paths are Ossie relationships a dbt `relationships` test proves, never lineage.
    """
    # Imported here: the observed reads build on `_declared` above through the SLA routes.
    from openlakeforge_platform_api import observed_reads

    project, fields = _declared(request, stage)
    if project is None:
        return ProductContext(
            stage=stage,
            declared=ProductDeclared(product=product, **fields),
            published=published_reads.undeclared(request, PublishedProduct),
            observed=observed_reads.undeclared(request),
        )
    found = _find_product(project, product)
    return ProductContext(
        stage=stage,
        declared=_product_declared(request, stage, project, found, fields),
        published=published_reads.product(request, stage, found),
        observed=observed_reads.product(request, stage, project, found),
    )


def _product_declared(
    request: Request, stage: str, project: DeclaredProject, product: Product, fields: Mapping[str, Any]
) -> ProductDeclared:
    inventory = project.inventory
    models = [model for model in project.semantic.models if model.product == product.id]
    ossie: dict[str, SemanticDataset] = {
        dataset.table: dataset
        for model in models
        for dataset in model.datasets
        if dataset.schema == product.gold_namespace
    }
    column_terms = inventory.column_terms(product.id)
    roles = project.roles.get(product.id, {})
    dbt = sorted((m for (owner, _), m in project.dbt.items() if owner == product.id), key=lambda m: m.name)
    datasets = [
        _dataset(request, stage, product, model, ossie.get(model.name), roles.get(model.name), column_terms)
        for model in dbt[:MAX_DATASETS]
    ]
    return ProductDeclared(
        product=product.id,
        name=product.name,
        display_name=product.display_name,
        domain=product.domain_name,
        description=_clip(product.description),
        owner=_owner(product.owner),
        experts=[OwnerRef(type=e.type, ref=e.ref) for e in product.experts],
        tier=product.tier,
        classification=product.classification,
        lifecycle=product.lifecycle,
        type=product.type,
        glossary_terms=list(product.glossary_terms),
        consumes_from=[
            DependencyContext(producer=d.producer, models=sorted(d.models))
            for d in sorted(project.dependencies.dependencies, key=lambda d: d.producer)
            if d.consumer == product.id
        ],
        sla=_sla(product),
        datasets=datasets,
        datasets_truncated=len(dbt) > MAX_DATASETS,
        join_paths=[path for model in models for path in _join_paths(model)],
        metrics=[_summary(project, model, metric) for model, metric in _metrics(project, product.id)],
        semantic_diagnostics=[str(d) for d in project.semantic.diagnostics if f"semantic/{product.id}/" in d.file],
        **fields,
    )


def _sla(product: Product) -> DeclaredSla | None:
    sla = product.sla
    if sla is None:
        return None
    return DeclaredSla(
        tier=sla.tier,
        maximum_age=sla.maximum_age,
        ready_by=sla.ready_by,
        timezone=sla.timezone,
        schedule=sla.schedule,
        grace_period=sla.grace_period,
        minimum_quality_score=sla.minimum_quality_score,
    )


def _join_paths(model: SemanticModel) -> list[JoinPath]:
    # A dataset name is unique within one model, not across a product's models, so each resolves against its own.
    tables = {dataset.name: dataset.table for dataset in model.datasets}
    return [
        JoinPath(
            name=relationship.name,
            from_dataset=tables[relationship.from_dataset],
            from_columns=list(relationship.from_columns),
            to_dataset=tables[relationship.to_dataset],
            to_columns=list(relationship.to_columns),
            cardinality="many_to_one",
            backed_by="dbt relationships test",
            ai_context=_ai(relationship.ai_context),
        )
        for relationship in model.relationships
    ]


def _dataset(
    request: Request,
    stage: str,
    product: Product,
    model: Any,
    dataset: SemanticDataset | None,
    role: str | None,
    column_terms: Mapping[tuple[str, str], Any],
) -> DatasetContext:
    fields = {field.name: field for field in dataset.fields} if dataset else {}
    columns = []
    for name, description in list(model.columns.items())[:MAX_COLUMNS]:
        field = fields.get(name)
        columns.append(
            ColumnContext(
                name=name,
                description=_clip(description or (field.description if field else "")),
                label=field.label if field else "",
                is_time=field.is_time if field else False,
                glossary_terms=[term.fqn for term in column_terms.get((model.name, name), ())],
                unique=(name,) in model.unique,
                not_null=name in model.not_null,
            )
        )
    return DatasetContext(
        name=model.name,
        role=role,
        table=_table(request, stage, product.gold_namespace, model.name),
        description=_clip(dataset.description) if dataset else "",
        primary_key=list(dataset.primary_key) if dataset else [],
        unique_keys=[list(key) for key in dataset.unique_keys]
        if dataset
        else [list(key) for key in sorted(model.unique)],
        ai_context=_ai(dataset.ai_context) if dataset else None,
        columns=columns,
        columns_truncated=len(model.columns) > MAX_COLUMNS,
    )
