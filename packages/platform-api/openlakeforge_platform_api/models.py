"""The JSON each route answers with, so the committed OpenAPI document (ADR 0021, decision 5) describes it.

Field order is the order the keys were written in before these models existed:
a client sees the same bytes, and a reordering here is a visible change.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from openlakeforge_platform_api.settings import ObjectStore


class Health(BaseModel):
    status: str


class WhoAmI(BaseModel):
    subject: str
    role: str | None
    email: str | None
    name: str | None
    audience: str


class Job(BaseModel):
    location: str
    repository: str
    name: str
    description: str
    # The domain and data product the job loads, from its definition tags: plain names, the same as
    # `/data-products` names, never a display name. Null for a job of no product, such as a maintenance job, and for a
    # tag that is not a plain name.
    domain: str | None
    product: str | None


class Jobs(BaseModel):
    jobs: list[Job]


class Run(BaseModel):
    run_id: str
    job_name: str
    status: str
    # Unix seconds as Dagster reports them. `int | float` keeps a whole-number time from becoming `1.0` on the wire.
    created_at: float
    started_at: int | float | None
    ended_at: int | float | None
    tags: dict[str, str]


class Runs(BaseModel):
    runs: list[Run]


class LaunchedRun(BaseModel):
    run_id: str
    job: str
    stage: str
    request_id: str


class LogLine(BaseModel):
    archived_at: str
    namespace: str
    pod: str
    container: str
    line: str | None
    error: str | None
    # v2 records only; `source` says which archive layout the line came from.
    stage: str | None = None
    component: str | None = None
    domain: str | None = None
    product: str | None = None
    run_id: str | None = None
    stream: str | None = None
    missing: list[str] | None = None
    source: str | None = None
    # When the line was written, as the source recorded it (v2's CRI time, the kubelet timestamp a v1 line starts
    # with); null when it recorded none. `level` is one of debug, info, warning, error, critical when the message
    # states it in a recognised shape (`openlakeforge_services.logs.level_of`), else null. Neither is ever guessed.
    timestamp: str | None = None
    level: Literal["debug", "info", "warning", "error", "critical"] | None = None


class Logs(BaseModel):
    lines: list[LogLine]
    truncated: bool


class RunLogs(BaseModel):
    lines: list[LogLine]
    # More lines may lie in the run's window than were answered: past `limit`, or past the days one read covers.
    truncated: bool
    # The window that was read, ISO 8601 UTC: the run's start to its end (now, for a run still going), narrowed by
    # the request's `since` and `until`, and cut after MAX_RUN_LOG_DAYS UTC days. Empty when `since` is not before
    # `until`, as for a `since` past the run's end.
    since: str
    until: str
    # Set exactly when `truncated` is: an opaque cursor to pass back as `after`, with the same filters, to read on
    # past the last line answered, lines that share its timestamp included.
    next: str | None = Field(default=None, description="Pass back as `after` to continue past the last line.")


class ImportedReports(BaseModel):
    dashboards: list[str]
    stage: str
    request_id: str


class QueryStageCapability(BaseModel):
    engine: str
    available: bool
    export_formats: list[str]


class QueryStage(BaseModel):
    stage: str
    query: QueryStageCapability


class QueryCapabilities(BaseModel):
    query_available: bool
    stages: list[QueryStage]


class Schemas(BaseModel):
    schemas: list[str]
    next_cursor: str | None


class Table(BaseModel):
    name: str
    type: Literal["table", "view"]


class Tables(BaseModel):
    tables: list[Table]
    next_cursor: str | None


class QueryColumn(BaseModel):
    name: str
    type: str


class QueryResult(BaseModel):
    id: str
    status: Literal["queued", "running", "succeeded", "cancelled"]
    columns: list[QueryColumn]
    rows: list[list[Any]]
    truncated: bool
    row_count: int
    elapsed_ms: int
    next_cursor: str | None


class QueryPod(BaseModel):
    state: Literal["ready", "starting"]


class Domain(BaseModel):
    name: str
    display_name: str


class Domains(BaseModel):
    domains: list[Domain]


class DataProduct(BaseModel):
    name: str
    display_name: str
    domains: list[str]


class DataProducts(BaseModel):
    data_products: list[DataProduct]


HealthStateName = Literal["healthy", "warning", "critical", "unknown", "disabled"]


IntegrationState = Literal["available", "disabled", "unavailable", "not_provided"]


class IntegrationStatus(BaseModel):
    """Whether one source of health is present. `status` is never a health state: an absent source is not green."""

    name: Literal["dagster", "services", "quality", "quality-sync", "metrics"]
    status: IntegrationState
    reason: str


class MonitoringCapability(BaseModel):
    """Whether a stage is configured with one observability source. Configuration only: `available` says the source is
    there, not that it answers; liveness is the health routes'."""

    name: Literal["dagster", "services", "quality", "quality-sync", "logs", "metrics", "alerts"]
    status: IntegrationState
    reason: str


class MonitoringStage(BaseModel):
    stage: str
    operations: list[str]
    capabilities: list[MonitoringCapability]
    # How many days the stage's log archive keeps a line, as the provider applies it; null when the stage has
    # no archive or the provider applies no retention, never a default.
    log_retention_days: int | None


class MonitoringCapabilities(BaseModel):
    stages: list[MonitoringStage]


class HealthSignal(BaseModel):
    kind: Literal["execution", "latest_success", "expected_run", "freshness", "quality", "service", "sla"]
    state: HealthStateName
    reason: str
    run: str | None
    observed_at: datetime | None
    expires_at: datetime | None
    # The occurrence the signal judged: set by the core signal on `expected_run` when a run was actually expected,
    # null on every other kind. Never `schedule.last_expected_at` or `observed_at` standing in for it.
    due: datetime | None


# One range vocabulary for the metrics routes and the health window (ADR 0024, decision 4): the keys of
# `openlakeforge_core.metrics.RANGES`, which a test holds this to.
MetricRangeName = Literal["1h", "6h", "24h", "7d"]


class HealthWindow(BaseModel):
    """The span the health routes' counts cover: runs created after `from`, up to `to`, the evaluation time.

    `covered_from` is set when the bounded Dagster reads stopped short of `from`: the counts cover runs created from
    then on only, and are never served as the whole window. A state and its signals are never windowed.
    """

    range: MetricRangeName
    from_: datetime = Field(serialization_alias="from")
    to: datetime
    covered_from: datetime | None


class HealthThresholds(BaseModel):
    """The `max_age` and `grace` values the signals were evaluated with, in seconds. Provisional.

    `run_max_age_seconds` bounds only a pipeline with no running schedule; a scheduled one has its own cadence.
    """

    run_max_age_seconds: int
    schedule_max_age_seconds: int
    schedule_grace_seconds: int
    # Runs read per pipeline for its signals, whatever the window.
    run_window: int


class StagePipelineState(BaseModel):
    job: str
    # As on `Job`.
    domain: str | None
    product: str | None
    state: HealthStateName
    # Failed runs created in the window; None when the read the count needed failed, never 0.
    failed_runs: int | None


# The services the probes belong to, so a client can group rows (worst state per `service`) without parsing ids.
# An enum in the committed OpenAPI document: adding one is a reviewed change (ADR 0021, decision 7).
ServiceName = Literal["dagster", "trino", "polaris", "object-store", "log-archive", "quality-sync", "platform-api"]


class ServiceHealth(BaseModel):
    """One service probe's answer (ADR 0021, decision 7); `component` is e.g. `dagster.workloads`.

    `component` is the stable machine key. `display_name` and `service_display_name` are for people and name no host,
    namespace or container; renaming one is a reviewed change, but a client keys on `component` and `service`.
    """

    component: str
    # What was asked, such as `kubernetes`, `dagster-graphql` or `s3`; never an address or a credential.
    source: str
    state: HealthStateName
    reason: str
    observed_at: datetime | None
    expires_at: datetime | None
    # How long the answer stays usable, `expires_at` minus `observed_at`. Probes run on request and are reused for a
    # few seconds, so this is a validity bound and not a polling interval.
    max_age_seconds: int | None
    display_name: str
    service: ServiceName
    service_display_name: str
    # When the component last did its job by its own evidence: the newest archive object's write time for
    # `log-archive.newest-object`, the last published result for `quality-sync.publication`. Null for every other
    # probe, and whenever the state is `unknown` or `disabled`; never the probe time and never a default.
    last_success_at: datetime | None


class StageHealth(BaseModel):
    stage: str
    state: HealthStateName
    evaluated_at: datetime
    window: HealthWindow
    # Failed runs over every pipeline, created from `window.covered_from` when that is set and from `window.from`
    # otherwise; None when Dagster is not configured or cannot be read, or any pipeline's count is None, never 0.
    failed_runs: int | None
    pipelines: list[StagePipelineState]
    services: list[ServiceHealth]
    integrations: list[IntegrationStatus]


class StageServiceHealth(BaseModel):
    """The `services` of StageHealth alone, which needs no Dagster read; the alert evaluator's route (ADR 0023)."""

    stage: str
    services: list[ServiceHealth]


class PipelineSchedule(BaseModel):
    name: str | None
    status: Literal["running", "stopped", "absent"]
    last_expected_at: datetime | None


class PipelineFreshness(BaseModel):
    last_success_at: datetime | None
    age_seconds: int | None


class PipelineHealth(BaseModel):
    job: str
    # As on `Job`.
    domain: str | None
    product: str | None
    state: HealthStateName
    latest_run: Run | None
    last_success: Run | None
    # Failed runs created in the window; a missed run is the `expected_run` signal. None when the read the count
    # needed failed, never 0; the state and signals are read either way.
    failed_runs: int | None
    # Set when this job's bounded reads did not reach back to the window's `from`: `failed_runs` counts from here on.
    covered_from: datetime | None
    schedule: PipelineSchedule
    freshness: PipelineFreshness
    signals: list[HealthSignal]


class PipelinesHealth(BaseModel):
    stage: str
    evaluated_at: datetime
    window: HealthWindow
    # As on `StageHealth`.
    failed_runs: int | None
    thresholds: HealthThresholds
    integrations: list[IntegrationStatus]
    pipelines: list[PipelineHealth]


class QualityCounts(BaseModel):
    """Results of one quality manifest, or a sum of them, by `QualityOutcome`."""

    passed: int
    warn: int
    error: int
    not_run: int
    unknown: int
    # The `error` results that blocked the pipeline; already counted in `error`, never added to it.
    blocking: int


class PipelineQuality(BaseModel):
    """The manifest behind one product pipeline's quality signal: counts and a run id, no check, table or row."""

    job: str
    # As on `Job`.
    domain: str | None
    product: str | None
    # The run whose manifest decided `state`; None while no run has answered.
    run_id: str | None
    # When the manifest's newest result was observed.
    observed_at: datetime | None
    # Whether the run finished writing its manifest; None without a usable manifest.
    complete: bool | None
    # The pipeline's `quality` signal on /health/pipelines; `unknown` where that route carries none.
    state: HealthStateName
    # None when the manifest is absent, unreadable or describes another run: never zeros.
    counts: QualityCounts | None
    reason: str


class StageQualityHealth(BaseModel):
    stage: str
    evaluated_at: datetime
    integrations: list[IntegrationStatus]
    # The sum over pipelines whose counts are known; None when none is, Dagster is unreadable or no reader is set.
    totals: QualityCounts | None
    pipelines: list[PipelineQuality]


class FailedStep(BaseModel):
    """One failed step of a run: its Dagster step key and the innermost cause of its error."""

    step: str
    # The innermost cause's Python class name; None when Dagster reports none.
    error_class: str | None
    # The first line of the innermost cause's message, redacted, then cut to its bound.
    message: str
    # Whether `message` is less than the whole innermost message: a cut line or lines after the first.
    message_truncated: bool


class RunRows(BaseModel):
    """Rows Floe rejected and accepted in a run, summed over its tables from the run's quality manifest."""

    rejected: int
    accepted: int
    # The manifest's own flag: false when the run did not finish writing it, so the sums may be partial.
    complete: bool


class RunFailure(BaseModel):
    """What went wrong in one run, bounded and redacted; a run that did not fail has no steps and no message."""

    run_id: str
    job: str
    # The job's domain and data product as on `Job`, from its definition tags; null for a job of no product,
    # one no longer listed, and when Dagster's job list cannot be read within the route's deadline.
    domain: str | None
    product: str | None
    status: str
    # At most a few failed steps, in event order. None when the event log could not be read, never an empty list.
    steps: list[FailedStep] | None
    # The run's own failure when no step failed, such as a run pod killed for memory; bounded like a step's message.
    run_message: str | None
    steps_truncated: bool
    # None when the run has no quality manifest, it cannot be read, or no Floe result reports the counts: never zeros.
    rows: RunRows | None
    sources: list[IntegrationStatus]


class QualityCheck(BaseModel):
    """One check result of a run's quality manifest (ADR 0023), as the engine adapter recorded it."""

    # `floe` or `dbt`: the adapter's engine name, verbatim.
    engine: str
    check_id: str
    # Null where the adapter could not name it, such as a dbt test read from the baked dbt manifest.
    table: str | None
    column: str | None
    # The engine's own severity or policy (`reject`, `warn`, `error`...), never normalized.
    engine_severity: str
    outcome: Literal["passed", "warn", "error", "not_run", "unknown"]
    # What a failed check did to the pipeline: an ERROR that quarantined rows is not one that blocked the run.
    pipeline_outcome: Literal["continued", "quarantined", "blocked", "unknown"]
    observed_at: datetime
    # Aggregates from the manifest's metrics, each null where the engine reports none: Floe gives rows, accepted,
    # rejected and violations per table, dbt `failures` per test. Never zeros in place of a missing count.
    rows: int | None
    accepted_rows: int | None
    rejected_rows: int | None
    violations: int | None
    failures: int | None
    # The `id` of the entry in `reports` holding this check's evidence; null when the manifest names none.
    report_id: str | None


class QualityReport(BaseModel):
    """A report a run retained as evidence: a Floe entity's run report, or the dbt build's run results."""

    id: str
    engine: str
    # The Floe entity the report covers; null for dbt, whose one report covers every test of the run.
    table: str | None
    # The platform API route that streams it, for this caller. Null when the caller's role may not download it on
    # this stage or the API holds no key to read it. Never an object-store URL.
    href: str | None


class RunQuality(BaseModel):
    """Every quality check of one run, from its quality manifest; nothing is re-run or re-evaluated."""

    run_id: str
    job: str
    status: str
    # The manifest's own flag; null without a usable manifest.
    complete: bool | None
    # As on `PipelineQuality`: null without a usable manifest, never zeros.
    counts: QualityCounts | None
    # Ordered by engine, table, column and check id. Null when there is no usable manifest, never an empty list.
    checks: list[QualityCheck] | None
    reports: list[QualityReport]
    # The alert runbook's section for the run's condition: `#quality` with an error check, else `#run_failed` for a
    # failed run. Null for a run that passed or only warned, and where the deployment configures no runbook page.
    runbook: str | None
    sources: list[IntegrationStatus]


class AlertStateStatus(BaseModel):
    """Whether the evaluator's state could be read. `stale` is None unless it was, and an old state is never current."""

    status: Literal["available", "unavailable", "not_provided"]
    reason: str
    evaluated_at: datetime | None
    stale: bool | None


class AlertDeliveryTarget(BaseModel):
    """One receiver of the notification, by its profile name; never a webhook URL or header.

    `url` is where it landed when the receiver has a page for it (a GitHub discussion), null for a webhook.
    """

    receiver: str
    status: Literal["delivered", "rejected", "retrying", "expired"]
    attempts: int
    url: str | None


class AlertDelivery(BaseModel):
    """The incident's latest notification: queued (`pending`) or how it left the outbox.

    `unknown` is a notification settled by an evaluator that did not keep outcomes yet; its counts are None. `targets`
    is None where the state predates per-receiver outcomes.
    """

    status: Literal["pending", "delivered", "undeliverable", "unrouted", "unknown"]
    event: Literal["opened", "escalated", "resolved"] | None
    attempts: int | None
    receivers: int | None
    delivered: int | None
    targets: list[AlertDeliveryTarget] | None = None


class AlertIncident(BaseModel):
    """An open incident, from the fields of the ADR 0023 notification payload only, and its job's domain and product."""

    id: str
    condition: str
    severity: Literal["warning", "critical"]
    # The Dagster job the incident is scoped to, which the payload names `product` (ADR 0023); null for a service one.
    job: str | None
    # The job's domain and data product as on `Job`, read from Dagster's job definitions when the route answers; null
    # when the job is of no product, no longer listed, or Dagster could not be read.
    domain: str | None
    product: str | None
    table: str | None
    component: str | None
    opened_at: datetime
    last_seen_at: datetime
    summary: str
    run_ids: list[str]
    delivery: AlertDelivery
    # The alert runbook's section for the condition, the notification's `links.runbook`. Null where the deployment
    # configures no runbook page.
    runbook: str | None


class StageAlertIncidents(BaseModel):
    stage: str
    state: AlertStateStatus
    # None whenever the state is not `available`: an unreadable state is not an empty one.
    incidents: list[AlertIncident] | None


# The IntegrationStatus vocabulary: a metric's state is never a health state, and an absent series is not a zero one.
MetricState = Literal["available", "disabled", "unavailable", "not_provided"]


class MetricSeriesInfo(BaseModel):
    """One catalog entry (ADR 0024, decision 4) and whether its source answers now."""

    name: str
    unit: str
    source: Literal["prometheus", "dagster"]
    labels: list[str]
    # The ranges this deployment serves for the series; one past the metrics retention is left out.
    ranges: list[MetricRangeName]
    state: MetricState
    reason: str


class MetricCatalog(BaseModel):
    stage: str
    observed_at: datetime
    series: list[MetricSeriesInfo]


class MetricLine(BaseModel):
    labels: dict[str, str]
    # One [time, value] pair per step, oldest first; a step without a sample is null, never 0.
    points: list[tuple[datetime, float | None]]


class MetricSeriesData(BaseModel):
    series: str
    # None for a platform series: nodes and olf-system components serve every stage.
    stage: str | None
    source: Literal["prometheus", "dagster"]
    state: MetricState
    reason: str
    range: MetricRangeName
    step_seconds: int
    unit: str
    observed_at: datetime
    # False only for a Dagster series whose read reached its run cap: every step before `covered_from` is null.
    complete: bool
    covered_from: datetime | None
    lines: list[MetricLine]


class FileStageCapability(BaseModel):
    stage: str
    operations: list[str]


class FileCapabilities(BaseModel):
    stages: list[FileStageCapability]
    max_upload_bytes: int
    # None: the deployment does not name its store.
    object_store: ObjectStore | None


class Bucket(BaseModel):
    name: str
    created_at: str | None


class Buckets(BaseModel):
    buckets: list[Bucket]


class Folder(BaseModel):
    prefix: str


class FileObject(BaseModel):
    key: str
    size: int
    last_modified: str


class Objects(BaseModel):
    prefix: str
    folders: list[Folder]
    files: list[FileObject]
    next_cursor: str | None


class UploadedObject(BaseModel):
    key: str
    size: int


class CreateFolderRequest(BaseModel):
    prefix: str


class CreatedFolder(BaseModel):
    prefix: str


class RenameRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    # `from` is a Python keyword; the wire name is the contract.
    source: str = Field(alias="from")
    target: str = Field(alias="to")


class Renamed(BaseModel):
    moved: int


class DeleteRequest(BaseModel):
    keys: list[str] = Field(min_length=1, max_length=1000)


class DeleteError(BaseModel):
    key: str
    detail: str


class Deleted(BaseModel):
    deleted: list[str]
    errors: list[DeleteError]


class RunPartUsage(BaseModel):
    """One part of a run: its largest container peak against that container's request and limit.

    A value the backend does not hold is null, never 0. Peaks come from samples every 30 s, so a short spike can be
    missed.
    """

    memory_peak_bytes: float | None
    memory_request_bytes: float | None
    memory_limit_bytes: float | None
    cpu_peak_cores: float | None
    cpu_request_cores: float | None
    cpu_limit_cores: float | None


class RunUsage(BaseModel):
    """ADR 0024's one run-usage read: peak values per part, never a series."""

    stage: str
    run_id: str
    job: str
    state: MetricState
    reason: str
    observed_at: datetime
    # `floe` (the Floe Job pods), `dbt` (the dbt Gold step) and `run` (the run pod and every other step pod): only the
    # parts the run had. A part with several pods reports the largest peak of one pod.
    parts: dict[Literal["run", "floe", "dbt"], RunPartUsage]
