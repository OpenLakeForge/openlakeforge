"""Response models of the governed-context reads: glossary terms, Ossie metrics and a product's context.

Every resource answers the same three sections. `declared` is what Git says, read from the stage's activated project
revision; `published` is what OpenMetadata holds; `observed` is what the runtime measured (quality, freshness,
profiles). Each carries its own state, so a section that cannot be read says why instead of being empty or invented.
No model here has a field for a row or a sample value.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

SectionState = Literal[
    "ok", "not_published", "capability_unavailable", "openmetadata_unavailable", "permission_denied", "unknown"
]


class Section(BaseModel):
    """The state of one source of a resource. `reason` is empty when `state` is `ok`."""

    state: SectionState
    reason: str = ""
    # When the source last had this content; None where the source keeps no time (Git content is addressed instead).
    as_of: str | None = None


class DeclaredSection(Section):
    # The content address of the project revision the stage runs, and the activation that bound it to the stage.
    project_revision: str | None = None
    activation_revision: str | None = None


class PublishedMetric(Section):
    """The `Metric` entity `<metric>_<stage>` in OpenMetadata, as a person with this user's roles sees it."""

    fqn: str | None = None
    metric_type: str | None = None
    expression: str | None = None
    # Glossary tags only, as OpenMetadata FQNs (the parent terms are part of them).
    glossary_terms: list[str] = []
    owners: list[OwnerRef] = []
    domains: list[str] = []
    data_products: list[str] = []
    ossie_version: str | None = None
    source_file: str | None = None
    content_hash: str | None = None
    # Whether the published content hash is the declared one: False means Git has moved since the last deploy.
    in_sync: bool | None = None


class PublishedTerm(Section):
    fqn: str | None = None
    display_name: str | None = None
    description: str | None = None
    synonyms: list[str] = []
    status: str | None = None
    owners: list[OwnerRef] = []
    reviewers: list[OwnerRef] = []
    related_terms: list[str] = []


class PublishedConstraint(BaseModel):
    type: str
    columns: list[str]
    # Column FQNs a FOREIGN_KEY refers to.
    referred_columns: list[str] = []
    relationship_type: str | None = None


class PublishedColumn(BaseModel):
    name: str
    description: str


class PublishedTable(BaseModel):
    name: str
    fqn: str
    constraints: list[PublishedConstraint]
    columns: list[PublishedColumn]


class PublishedDataProduct(BaseModel):
    name: str
    fqn: str
    domains: list[str]
    owners: list[OwnerRef]


class PublishedProduct(Section):
    """The product's data product and its Gold tables in OpenMetadata. The state is the data product's; the tables
    are read on their own, because the Trino crawl publishes them whether or not a deploy has run."""

    data_product: PublishedDataProduct | None = None
    tables: list[PublishedTable] = []
    # Why `tables` is empty or short: no database named for the stage, or a read OpenMetadata refused.
    tables_reason: str = ""


SlaStateName = Literal["compliant", "breached", "unknown", "not_applicable"]


class SlaStatus(BaseModel):
    state: SlaStateName
    # A stable cause (`max_age_exceeded`, `schedule_stopped`, ...) or `upstream:<product>` when another product's run
    # is the reason.
    cause: str
    evaluated_at: datetime
    # When the data the product serves was produced, counting the products it reads, and which of them limits it.
    data_as_of: datetime | None = None
    limited_by: str | None = None
    age_seconds: int | None = None
    maximum_age_seconds: int | None = None
    quality_score: float | None = None
    minimum_quality_score: float | None = None


class ObservedSla(Section):
    """The `observed` section of a product that declares an SLA: `state` says whether it could be read."""

    sla: SlaStatus | None = None


class ObservedColumn(BaseModel):
    """One column's statistics, as OpenMetadata's profiler stored them. A number the stored metric list withheld (a
    Confidential product keeps no min, max or mean) is None, never a stand-in."""

    name: str
    values_count: float | None = None
    null_count: float | None = None
    null_proportion: float | None = None
    distinct_count: float | None = None
    # A date or number as the profiler stored it; for a text column they are lengths, not values.
    minimum: float | str | None = None
    maximum: float | str | None = None
    mean: float | None = None
    # When this column's row was written; None for a column the profiler wrote no row for.
    profiled_at: str | None = None


class ObservedTable(BaseModel):
    name: str
    fqn: str
    row_count: float | None = None
    profiled_at: str | None = None
    # True when the table profile is absent or older than the daily refresh plus its slack, or any column row is: the
    # numbers are then old, and are to be reported as old.
    stale: bool
    columns: list[ObservedColumn]


class ObservedProfiles(Section):
    """The profile statistics of the product's Gold tables that its profiling policy covers."""

    tables: list[ObservedTable] = []
    # Why `tables` is empty or short: a table or column the caps left out, or a table OpenMetadata does not hold.
    tables_reason: str = ""


class ProductObserved(Section):
    """What the runtime measured of a product. The state rolls up the two parts: `ok` when either part could be read,
    otherwise the state they share, otherwise `unknown`. It says only that something could be read: a reader checks
    each part's own state and reason, never this one alone."""

    profiles: ObservedProfiles
    sla: ObservedSla


class Page(BaseModel):
    total: int
    limit: int
    offset: int


class OwnerRef(BaseModel):
    type: str
    ref: str


class AiContext(BaseModel):
    instructions: str = ""
    synonyms: list[str] = []
    examples: list[str] = []


class ColumnLink(BaseModel):
    product: str
    model: str
    column: str
    file: str


# --- glossary -------------------------------------------------------------------------------------------------


class TermSummary(BaseModel):
    fqn: str
    glossary: str
    name: str
    display_name: str
    description: str
    status: str | None


class TermDetail(TermSummary):
    synonyms: list[str]
    related_terms: list[str]
    parent: str | None
    owner: OwnerRef | None
    # Where each of these is declared: products and domains by their `glossaryTerms`, columns by their dbt
    # `meta.openlakeforge.glossaryTerms`, metrics by the columns they read (the rule the publisher uses).
    products: list[str]
    domains: list[str]
    columns: list[ColumnLink]
    metrics: list[str]
    file: str


class GlossarySearchDeclared(DeclaredSection):
    terms: list[TermSummary] = []
    page: Page | None = None


class GlossarySearch(BaseModel):
    stage: str
    query: str
    declared: GlossarySearchDeclared
    published: Section
    observed: Section


class GlossaryTermDeclared(DeclaredSection):
    term: TermDetail | None = None


class GlossaryTermContext(BaseModel):
    stage: str
    declared: GlossaryTermDeclared
    published: PublishedTerm
    observed: Section


# --- metrics --------------------------------------------------------------------------------------------------


class MetricSummary(BaseModel):
    name: str
    product: str
    domain: str
    description: str
    metric_type: str
    model: str


class MetricDetail(MetricSummary):
    expression: str
    ai_context: AiContext | None
    # The dataset the expression reads and the table behind it as the stage's query engine names it,
    # `<catalog>.<schema>.<table>`; None when the stage offers no query.
    source_dataset: str | None
    source_table: str | None
    # The columns the expression reads, as `<dataset>.<field>`.
    references: list[str]
    glossary_terms: list[str]
    # Why `glossary_terms` is empty, when the column rule found none or found them ambiguous.
    glossary_terms_reason: str
    ossie_version: str
    file: str
    content_hash: str


class MetricListDeclared(DeclaredSection):
    metrics: list[MetricSummary] = []
    page: Page | None = None


class MetricList(BaseModel):
    stage: str
    declared: MetricListDeclared
    published: Section
    observed: Section


class MetricDeclared(DeclaredSection):
    metric: MetricDetail | None = None


class MetricContext(BaseModel):
    stage: str
    declared: MetricDeclared
    published: PublishedMetric
    observed: Section


# --- product context -----------------------------------------------------------------------------------------


class ColumnContext(BaseModel):
    name: str
    description: str
    label: str
    is_time: bool
    glossary_terms: list[str]
    # dbt tests that hold for every row: `unique` and `not_null`.
    unique: bool
    not_null: bool


class DatasetContext(BaseModel):
    # The dbt model (Gold table) name.
    name: str
    # Fact, Dimension or Mart; None when the model declares no role and has no `fct_`, `dim_` or `mart_` prefix.
    role: str | None
    # `<catalog>.<schema>.<table>` as this stage's query engine names it, or None when the stage offers no query.
    table: str | None
    description: str
    primary_key: list[str]
    unique_keys: list[list[str]]
    ai_context: AiContext | None
    columns: list[ColumnContext]
    columns_truncated: bool


class JoinPath(BaseModel):
    """`from_dataset.from_columns` references `to_dataset.to_columns`, many rows to one."""

    name: str
    from_dataset: str
    from_columns: list[str]
    to_dataset: str
    to_columns: list[str]
    cardinality: Literal["many_to_one"]
    # Ossie only keeps a relationship a dbt `relationships` test proves; lineage is never the source.
    backed_by: Literal["dbt relationships test"]
    ai_context: AiContext | None


class DependencyContext(BaseModel):
    producer: str
    models: list[str]


class DeclaredSla(BaseModel):
    """What the owner promises in `governance.yml` (#1483). Declaring it never implies it is met: nothing here is
    measured, and the observed section is where compliance will be reported."""

    tier: str
    # ISO 8601 duration: the oldest the product's data may be.
    maximum_age: str | None = None
    ready_by: str | None = None
    timezone: str | None = None
    schedule: str | None = None
    grace_period: str | None = None
    minimum_quality_score: float | None = None


class ProductDeclared(DeclaredSection):
    product: str
    name: str = ""
    display_name: str = ""
    domain: str = ""
    description: str = ""
    owner: OwnerRef | None = None
    experts: list[OwnerRef] = []
    tier: str | None = None
    classification: str | None = None
    lifecycle: str | None = None
    type: str | None = None
    glossary_terms: list[str] = []
    consumes_from: list[DependencyContext] = []
    # None when the product declares no SLA.
    sla: DeclaredSla | None = None
    datasets: list[DatasetContext] = []
    datasets_truncated: bool = False
    join_paths: list[JoinPath] = []
    metrics: list[MetricSummary] = []
    # Why the Ossie model is absent or was dropped: the diagnostics for this product, `file:line: [rule] message`.
    semantic_diagnostics: list[str] = []


class ProductContext(BaseModel):
    stage: str
    declared: ProductDeclared
    published: PublishedProduct
    observed: ProductObserved
