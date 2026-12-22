"""The HTTP surface. Every route answers under /api, which the perimeter routes on the portal's host."""

from __future__ import annotations

import functools
import os
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import NoReturn, cast

import boto3
import requests
from botocore.config import Config
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from openlakeforge_services.logs import ObjectStore

from openlakeforge_platform_api import (
    alert_routes,
    context_reads,
    csrf,
    discovery,
    file_writes,
    files,
    health_routes,
    log_reads,
    metrics_routes,
    monitoring,
    quality_routes,
    queries,
    reads,
    report_routes,
    run_failure,
    run_logs,
    run_quality,
    run_usage,
    sla_routes,
    writes,
)
from openlakeforge_platform_api.audit import AuditLog, ObjectWriter
from openlakeforge_platform_api.audit import record as audit_record
from openlakeforge_platform_api.models import Health, QueryPod, WhoAmI
from openlakeforge_platform_api.permissions import ANONYMOUS, EVERY_STAGE, Permission, PermissionMatrix
from openlakeforge_platform_api.quality_health import QualityReader, s3_quality_reader
from openlakeforge_platform_api.service_probes import (
    PROBE_TIMEOUT,
    ListableStore,
    ReadableStore,
    ServiceProbes,
    StageProber,
    bounded_s3_config,
)
from openlakeforge_platform_api.service_tokens import ReviewUnavailable, ServiceTokenValidator
from openlakeforge_platform_api.settings import (
    QUERY_SIGNING_KEY_ENV,
    Settings,
    quality_key_envs,
    query_gateway_key_env,
)
from openlakeforge_platform_api.tokens import InvalidToken, IssuerUnavailable, Principal, TokenValidator

SETTINGS_ENV = "OPENLAKEFORGE_PLATFORM_API_SETTINGS"
DEFAULT_SETTINGS_PATH = "/config/settings.json"
# The write-only audit key, mounted from its own Secret under names boto3 does not read on its own.
AUDIT_ACCESS_KEY_ENV = "OPENLAKEFORGE_AUDIT_ACCESS_KEY_ID"
AUDIT_SECRET_KEY_ENV = "OPENLAKEFORGE_AUDIT_SECRET_ACCESS_KEY"
# The files explorer's key: read, list, write and delete on the stage buckets, and nothing else.
FILES_ACCESS_KEY_ENV = "OPENLAKEFORGE_FILES_ACCESS_KEY_ID"
FILES_SECRET_KEY_ENV = "OPENLAKEFORGE_FILES_SECRET_ACCESS_KEY"
# Read and List on the alert evaluator's `state/` only.
ALERTS_ACCESS_KEY_ENV = "OPENLAKEFORGE_ALERTS_ACCESS_KEY_ID"
ALERTS_SECRET_KEY_ENV = "OPENLAKEFORGE_ALERTS_SECRET_ACCESS_KEY"

_BINARY_ZIP: dict[str, object] = {
    "description": "A stage-neutral assets bundle.",
    "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
}

_UNAUTHORIZED = {"WWW-Authenticate": 'Bearer error="invalid_token"'}


def _bearer_token(request: Request) -> str | None:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _refuse(
    request: Request, permission: Permission | None, status: int, detail: str, headers: dict[str, str] | None = None
) -> NoReturn:
    """Answer `status`, auditing the refusal when the operation changes state.

    A refusal of an authenticated person is stored; one of a caller with no
    valid token is written to stdout only, so an anonymous caller cannot fill
    the audit bucket. Either way the refusal stands if the record cannot be
    stored: refusing is already the safe outcome.
    """
    if permission is not None and permission.changes_state:
        stage = request.path_params.get("stage")
        entry = audit_record(request, "refused", stage=stage, target={}, status=status, detail=detail)
        audit: AuditLog = request.app.state.audit
        if getattr(request.state, "principal", None) is None:
            audit.write(entry, durable=False)
        else:
            audit.write_best_effort(entry)
    raise HTTPException(status_code=status, detail=detail, headers=headers)


def _enforce(request: Request) -> None:
    """Applied to every route: validate the token, then check the route's row in the matrix.

    Identity comes from the bearer token alone. The perimeter's
    X-Auth-Request-* headers are never read: a header is not a signature.
    """
    # The API's own id for this request, for audit records and launch keys; never taken from the client.
    request.state.request_id = uuid.uuid4().hex
    request.state.principal = None
    route = request.scope.get("route")
    operation = route.name if isinstance(route, APIRoute) else ""
    matrix: PermissionMatrix = request.app.state.permissions
    permission = matrix.operations.get(operation)
    if permission is None:
        _refuse(request, None, 403, f"operation {operation!r} has no permission row")
    # Before any token is read, so a cross-site request learns nothing about whether its token would pass.
    reason = csrf.violation(request, operation, request.app.state.settings.public_origin)
    if reason is not None:
        _refuse(request, permission, 403, reason)
    stage = request.path_params.get("stage")
    if stage is not None and stage not in request.app.state.settings.stages:
        _refuse(request, permission, 404, f"stage {stage!r} is not enabled")
    if permission.role == ANONYMOUS:
        if not matrix.allows(operation, None, stage):
            _refuse(request, permission, 403, "operation not permitted")
        return
    token = _bearer_token(request)
    anonymous_role = request.app.state.settings.anonymous_role
    if token is None and anonymous_role is None:
        _refuse(request, permission, 401, "a bearer token is required", _UNAUTHORIZED)
    services: ServiceTokenValidator = request.app.state.service_validator
    if token is not None and services.is_service_token(token):
        try:
            principal = services.validate(token)
        except InvalidToken as exc:
            _refuse(request, permission, 401, f"token refused: {exc}", _UNAUTHORIZED)
        except ReviewUnavailable:
            # Fail closed: an API server that cannot say who the caller is admits nobody.
            _refuse(request, permission, 503, "the service token could not be reviewed")
        request.state.principal = principal
        if not matrix.allows(operation, None, stage, service=principal.service):
            _refuse(request, permission, 403, f"service {principal.service!r} may not perform {operation!r}")
        # No `request.state.token`: it is a Kubernetes credential, which no service the API forwards to may receive.
        return
    if anonymous_role is not None:
        if token is not None:
            _refuse(request, permission, 401, "authentication is off on this deployment: send no token", _UNAUTHORIZED)
        # ADR 0021, decision 8: with no issuer, every caller is the one anonymous principal.
        principal = Principal(subject=ANONYMOUS, role=anonymous_role, email=None, name=None, audience="")
    else:
        assert token is not None  # refused above when authentication is on
        validator: TokenValidator = request.app.state.validator
        try:
            principal = validator.validate(token)
        except InvalidToken as exc:
            _refuse(request, permission, 401, f"token refused: {exc}", _UNAUTHORIZED)
        except IssuerUnavailable:
            _refuse(request, permission, 503, "the identity issuer is unavailable")
    request.state.principal = principal
    if principal.role is None:
        # ADR 0014: authenticated with no recognised role is denied everywhere.
        _refuse(request, permission, 403, "no OpenLakeForge role assigned; ask a platform-admin")
    if not matrix.allows(operation, principal.role, stage):
        # The refusal names what would pass, so a client can tell the person which role to ask for.
        limit = permission.role_stages.get(principal.role)
        if limit is not None and stage is not None and (EVERY_STAGE in permission.stages or stage in permission.stages):
            detail = f"role {principal.role!r} may perform {operation!r} only on stages: {', '.join(limit)}"
        elif matrix.allows(operation, matrix.precedence[0], stage):
            detail = f"role {principal.role!r} may not perform {operation!r}; it needs {permission.role!r} or above"
        else:
            detail = f"{operation!r} does not apply to stage {stage!r}" if stage else f"{operation!r} needs a stage"
        _refuse(request, permission, 403, detail)
    # Kept for the routes that forward it to a service that authorizes the person (ADR 0021, decision 2); None for
    # the anonymous principal, whose deployment configures no such service.
    request.state.token = token


def _principal(request: Request) -> Principal:
    principal: Principal = request.state.principal
    return principal


def healthz() -> Health:
    # Liveness of this process only: the issuer is not called, so an issuer
    # outage does not restart the pod.
    return Health(status="ok")


def whoami(principal: Principal = Depends(_principal)) -> WhoAmI:  # noqa: B008 - FastAPI's dependency API
    return WhoAmI(
        subject=principal.subject,
        role=principal.role,
        email=principal.email,
        name=principal.name,
        audience=principal.audience,
    )


def _object_store(settings: Settings) -> ObjectStore | None:
    """An S3 client for the log archive, or None when there is no archive or no key to read it with.

    The key is passed explicitly from the environment (the mounted Secret):
    left to boto3's credential chain, a missing key falls through to the
    instance metadata endpoint, which NetworkPolicy drops, so every request
    would hang until that times out. Creating the client opens no connection,
    so the API starts without the store. Path-style addressing because
    SeaweedFS serves buckets under one host.
    """
    access_key = os.environ.get("AWS_ACCESS_KEY_ID")
    secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
    if not (settings.log_archives or settings.platform_log_archive) or not access_key or not secret_key:
        return None
    client: ObjectStore = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(s3={"addressing_style": "path"}, connect_timeout=5, read_timeout=30, retries={"max_attempts": 2}),
    )
    return client


def _audit_store(settings: Settings) -> ObjectWriter | None:
    """An S3 client with the write-only audit key, or None when there is no audit location or no key.

    Its own client, not the log reader's: the two keys are separate identities
    with separate grants, and neither can do what the other does.
    """
    access_key = os.environ.get(AUDIT_ACCESS_KEY_ENV)
    secret_key = os.environ.get(AUDIT_SECRET_KEY_ENV)
    if not settings.audit_base_uri or not access_key or not secret_key:
        return None
    client: ObjectWriter = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(s3={"addressing_style": "path"}, connect_timeout=5, read_timeout=10, retries={"max_attempts": 2}),
    )
    return client


def _quality_readers(settings: Settings) -> dict[str, QualityReader]:
    """One reader per stage that has a manifest prefix and its own read-only key; the others read as not provided.

    A client per stage, never the log reader's: each key is Read and List on its own stage's quality prefix only.
    """
    readers: dict[str, QualityReader] = {}
    for stage, base_uri in settings.quality_manifests.items():
        key_env, secret_env = quality_key_envs(stage)
        access_key, secret_key = os.environ.get(key_env), os.environ.get(secret_env)
        if not access_key or not secret_key:
            continue
        readers[stage] = s3_quality_reader(
            base_uri,
            endpoint_url=settings.s3_endpoint_url,
            region=settings.s3_region,
            access_key=access_key,
            secret_key=secret_key,
        )
    return readers


def _files_store(settings: Settings) -> files.FileStore | None:
    """An S3 client with the files key, or None when no buckets are configured or there is no key.

    Its own client, never the log reader's or the audit writer's: the identity is separate and so is its grant.
    """
    access_key = os.environ.get(FILES_ACCESS_KEY_ENV)
    secret_key = os.environ.get(FILES_SECRET_KEY_ENV)
    if not settings.file_buckets or not access_key or not secret_key:
        return None
    client = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(s3={"addressing_style": "path"}, connect_timeout=5, read_timeout=30, retries={"max_attempts": 2}),
    )
    # boto3-stubs types the client's calls with TypedDicts; the Protocol names only the calls and arguments used.
    return cast("files.FileStore", client)


def _alert_state_store(settings: Settings) -> alert_routes.StateStore | None:
    """An S3 client with the alert state reader's key, or None when there is no evaluator state or no key.

    Its own identity: the evaluator's key can write, and the files key reaches the whole ops bucket.
    """
    access_key = os.environ.get(ALERTS_ACCESS_KEY_ENV)
    secret_key = os.environ.get(ALERTS_SECRET_KEY_ENV)
    if not settings.alerts_state_base_uri or not access_key or not secret_key:
        return None
    return cast(
        alert_routes.StateStore,
        boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=Config(
                s3={"addressing_style": "path"}, connect_timeout=5, read_timeout=5, retries={"max_attempts": 1}
            ),
        ),
    )


def _probe_store(settings: Settings) -> ListableStore | None:
    """The S3 client the object-store probe lists with, or None when there is no key or no bucket to list.

    The files key, because it may list each stage's buckets: the log reader's key is scoped to the archive prefixes
    and could not list a bucket's root. The probes only ever call list_objects_v2 with it, and get_object on a governed
    stage's quality-sync summary. The client is built with `bounded_s3_config` so a hung store cannot hold a probe
    thread longer than the probe timeout.
    """
    access_key = os.environ.get(FILES_ACCESS_KEY_ENV)
    secret_key = os.environ.get(FILES_SECRET_KEY_ENV)
    if not settings.file_buckets or not access_key or not secret_key:
        return None
    # boto3's stubs type list_objects_v2 by keyword, which the probe's one-method Protocol cannot express.
    return cast(
        ListableStore,
        boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=bounded_s3_config(PROBE_TIMEOUT).merge(Config(s3={"addressing_style": "path"})),
        ),
    )


def _archive_probe_store(settings: Settings) -> ListableStore | None:
    """The S3 client the newest-object probe lists with: the log reader's key, which the archive grant already gives.

    The same identity as `_object_store` (List on each stage's `logs/v2/`), with the probe's bounded timeouts. The
    collector's own key is write-only and cannot list, so it is not an option; no identity is added for this.
    """
    access_key = os.environ.get("AWS_ACCESS_KEY_ID")
    secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
    if not settings.log_archives or not access_key or not secret_key:
        return None
    return cast(
        ListableStore,
        boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=bounded_s3_config(PROBE_TIMEOUT).merge(Config(s3={"addressing_style": "path"})),
        ),
    )


def create_app(
    settings: Settings,
    *,
    permissions: PermissionMatrix | None = None,
    validator: TokenValidator | None = None,
    service_validator: ServiceTokenValidator | None = None,
    object_store: ObjectStore | None = None,
    audit: AuditLog | None = None,
    files_store: files.FileStore | None = None,
    trino_send: Callable[..., requests.Response] | None = None,
    service_probes: StageProber | None = None,
    quality_readers: dict[str, QualityReader] | None = None,
    alert_state_store: alert_routes.StateStore | None = None,
) -> FastAPI:
    # No interactive docs or OpenAPI route: each would be a route outside the
    # matrix. ADR 0021 decision 5 commits the OpenAPI document under docs/schema.
    # Built once, here: it owns the probes' thread pool. Only where a stage namespace is configured, which is where
    # the Roles and the ServiceAccount token exist; elsewhere no probe could succeed and none is made.
    owned_probes: ServiceProbes | None = None
    if service_probes is None and settings.stage_namespaces:
        # The files key also reads each governed stage's quality-sync summary: it already holds Read on the whole ops
        # bucket, so the publication signal needs no identity of its own.
        probe_store = _probe_store(settings)
        owned_probes = ServiceProbes.in_cluster(
            probe_store,
            _archive_probe_store(settings),
            cast("ReadableStore | None", probe_store),
            timeout=PROBE_TIMEOUT,
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if owned_probes is not None:
            owned_probes.close()

    app = FastAPI(
        lifespan=lifespan,
        title="OpenLakeForge platform API",
        version="v1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(_enforce)],
    )
    app.state.settings = settings
    app.state.service_probes = service_probes or owned_probes
    app.state.permissions = permissions or PermissionMatrix.packaged(settings.precedence)
    app.state.validator = validator or TokenValidator(settings)
    app.state.service_validator = service_validator or ServiceTokenValidator(settings)
    app.state.object_store = object_store or _object_store(settings)
    app.state.files_store = files_store or _files_store(settings)
    # Each stage's parsed declared project, replaced when its activation changes (context_reads).
    app.state.declared_cache = {}
    app.state.quality_readers = _quality_readers(settings) if quality_readers is None else quality_readers
    app.state.alert_state_store = alert_state_store or _alert_state_store(settings)
    app.state.audit = audit or AuditLog(_audit_store(settings), settings.audit_base_uri)
    # The HTTP transport for the Trino client; tests inject a fake, and a private CA is the only thing production adds.
    app.state.trino_send = trino_send or functools.partial(requests.request, verify=settings.ca_file or True)
    # Mounted from a Secret; unset or short, query execution answers 503 rather than sign ids with a guessable key.
    signing_key = os.environ.get(QUERY_SIGNING_KEY_ENV, "")
    app.state.query_signing_key = signing_key.encode() if len(signing_key) >= 32 else None
    # Each duckdb stage's gateway key, mounted from a Secret; a stage whose key is unset or short answers 503.
    app.state.query_gateway_keys = {
        stage: key
        for stage in settings.query_gateways
        if len(key := os.environ.get(query_gateway_key_env(stage), "")) >= 32
    }
    app.add_api_route("/api/healthz", healthz, methods=["GET"], name="healthz")
    app.add_api_route("/api/v1/whoami", whoami, methods=["GET"], name="whoami")
    app.add_api_route("/api/v1/stages/{stage}/jobs", reads.list_jobs, methods=["GET"], name="list_jobs")
    app.add_api_route("/api/v1/stages/{stage}/runs", reads.list_runs, methods=["GET"], name="list_runs")
    app.add_api_route(
        "/api/v1/stages/{stage}/runs", writes.launch_run, methods=["POST"], status_code=202, name="launch_run"
    )
    app.add_api_route("/api/v1/stages/{stage}/runs/{run_id}", reads.get_run, methods=["GET"], name="get_run")
    app.add_api_route(
        "/api/v1/stages/{stage}/runs/{run_id}/failure",
        run_failure.get_run_failure,
        methods=["GET"],
        name="get_run_failure",
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/runs/{run_id}/logs",
        run_logs.list_run_logs,
        methods=["GET"],
        name="list_run_logs",
        responses=log_reads.OVERLOADED,
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/runs/{run_id}/quality",
        run_quality.get_run_quality,
        methods=["GET"],
        name="get_run_quality",
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/runs/{run_id}/quality/reports/{report_id}",
        run_quality.get_run_quality_report,
        methods=["GET"],
        name="get_run_quality_report",
        response_class=StreamingResponse,
        responses={
            200: {
                "description": "The report the run's quality manifest names, as an attachment.",
                "content": {"application/json": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/runs/{run_id}/usage", run_usage.get_run_usage, methods=["GET"], name="get_run_usage"
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/health", health_routes.get_stage_health, methods=["GET"], name="get_stage_health"
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/health/services",
        health_routes.get_stage_service_health,
        methods=["GET"],
        name="get_stage_service_health",
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/health/pipelines",
        health_routes.list_pipeline_health,
        methods=["GET"],
        name="list_pipeline_health",
    )
    app.add_api_route("/api/v1/stages/{stage}/sla", sla_routes.get_stage_sla, methods=["GET"], name="get_stage_sla")
    app.add_api_route(
        "/api/v1/stages/{stage}/health/quality",
        quality_routes.get_stage_quality_health,
        methods=["GET"],
        name="get_stage_quality_health",
    )
    app.add_api_route(
        "/api/v1/monitoring-capabilities",
        monitoring.monitoring_capabilities,
        methods=["GET"],
        name="monitoring_capabilities",
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/alerts/incidents",
        alert_routes.list_alert_incidents,
        methods=["GET"],
        name="list_alert_incidents",
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/logs",
        reads.list_logs,
        methods=["GET"],
        name="list_logs",
        responses=log_reads.OVERLOADED,
    )
    app.add_api_route(
        "/api/v1/platform/logs",
        reads.list_platform_logs,
        methods=["GET"],
        name="list_platform_logs",
        responses=log_reads.OVERLOADED,
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/metrics", metrics_routes.list_stage_metrics, methods=["GET"], name="list_stage_metrics"
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/metrics/{series}",
        metrics_routes.get_stage_metric,
        methods=["GET"],
        name="get_stage_metric",
    )
    app.add_api_route(
        "/api/v1/platform/metrics/{series}",
        metrics_routes.get_platform_metric,
        methods=["GET"],
        name="get_platform_metric",
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/reports",
        report_routes.import_report,
        methods=["POST"],
        name="import_report",
        # The handler reads the raw body, so FastAPI cannot infer it.
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    app.add_api_route(
        "/api/v1/stages/{stage}/reports/{dashboard}/export",
        report_routes.export_report,
        methods=["GET"],
        name="export_report",
        response_class=Response,
        responses={200: _BINARY_ZIP},
    )
    context_path = "/api/v1/stages/{stage}"
    app.add_api_route(
        context_path + "/glossary", context_reads.search_glossary, methods=["GET"], name="search_glossary"
    )
    app.add_api_route(
        context_path + "/glossary/terms/{fqn}",
        context_reads.get_glossary_term,
        methods=["GET"],
        name="get_glossary_term",
    )
    app.add_api_route(
        context_path + "/semantic/metrics", context_reads.list_metrics, methods=["GET"], name="list_metrics"
    )
    app.add_api_route(
        context_path + "/semantic/metrics/{name}", context_reads.get_metric, methods=["GET"], name="get_metric"
    )
    app.add_api_route(
        context_path + "/products/{product}/context",
        context_reads.get_product_context,
        methods=["GET"],
        name="get_product_context",
    )
    app.add_api_route(
        "/api/v1/query-capabilities", discovery.query_capabilities, methods=["GET"], name="query_capabilities"
    )
    app.add_api_route("/api/v1/stages/{stage}/schemas", discovery.list_schemas, methods=["GET"], name="list_schemas")
    app.add_api_route(
        "/api/v1/stages/{stage}/schemas/{schema}/tables", discovery.list_tables, methods=["GET"], name="list_tables"
    )
    queries_path = "/api/v1/stages/{stage}/queries"
    app.add_api_route(queries_path, queries.submit_query, methods=["POST"], name="submit_query")
    app.add_api_route(
        queries_path + "/pod",
        queries.open_query_pod,
        methods=["POST"],
        name="open_query_pod",
        responses={202: {"description": "The pod is starting.", "model": QueryPod}},
    )
    app.add_api_route(queries_path + "/{query_id}", queries.get_query, methods=["GET"], name="get_query")
    app.add_api_route(queries_path + "/{query_id}", queries.cancel_query, methods=["DELETE"], name="cancel_query")
    app.add_api_route(
        queries_path + "/{query_id}/export",
        queries.export_query,
        methods=["GET"],
        name="export_query",
        response_class=StreamingResponse,
        responses={
            200: {
                "description": "The result, as the requested format.",
                "content": {
                    "text/csv": {"schema": {"type": "string"}},
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "columns": {"type": "array", "items": {"type": "string"}},
                                "rows": {"type": "array", "items": {"type": "array", "items": {}}},
                            },
                            "required": ["columns", "rows"],
                        }
                    },
                },
            }
        },
    )
    app.add_api_route("/api/v1/file-capabilities", files.file_capabilities, methods=["GET"], name="file_capabilities")
    app.add_api_route("/api/v1/stages/{stage}/buckets", files.list_buckets, methods=["GET"], name="list_buckets")
    objects_path = "/api/v1/stages/{stage}/buckets/{bucket}/objects"
    app.add_api_route(objects_path, files.list_objects, methods=["GET"], name="list_objects")
    app.add_api_route(
        objects_path + "/content",
        files.download_object,
        methods=["GET"],
        name="download_object",
        response_class=StreamingResponse,
        responses={
            200: {
                "description": "The object's bytes, as an attachment.",
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    app.add_api_route(
        objects_path + "/content",
        file_writes.upload_object,
        methods=["PUT"],
        status_code=201,
        name="upload_object",
        # The handler reads the raw body, so FastAPI cannot infer it.
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    buckets_path = "/api/v1/stages/{stage}/buckets/{bucket}"
    app.add_api_route(
        buckets_path + "/folders", file_writes.create_folder, methods=["POST"], status_code=201, name="create_folder"
    )
    app.add_api_route(objects_path + "/rename", file_writes.rename_object, methods=["POST"], name="rename_object")
    app.add_api_route(objects_path + "/delete", file_writes.delete_objects, methods=["POST"], name="delete_objects")
    app.add_api_route("/api/v1/domains", reads.list_domains, methods=["GET"], name="list_domains")
    app.add_api_route("/api/v1/data-products", reads.list_data_products, methods=["GET"], name="list_data_products")
    return app


def main() -> FastAPI:
    """uvicorn's factory: `uvicorn --factory openlakeforge_platform_api.app:main`."""
    return create_app(Settings.from_file(os.environ.get(SETTINGS_ENV, DEFAULT_SETTINGS_PATH)))
