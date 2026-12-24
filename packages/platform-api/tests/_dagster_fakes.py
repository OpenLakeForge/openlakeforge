"""Loopback stand-ins for Dagster, with the runs, schedules and stage settings the tests give them."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import yaml
from conftest import ROLE_MAPPING, Mint, bearer

from openlakeforge_platform_api.pipeline_health import DOMAIN_TAG, PRODUCT_TAG
from openlakeforge_platform_api.settings import Settings

# Nothing listens on the discard port on loopback, so a connection is refused at once.
UNREACHABLE = "http://127.0.0.1:9"

RUN = {
    "runId": "6c1f3a5e-0000-4000-8000-000000000001",
    "jobName": "orders_job",
    "status": "SUCCESS",
    "creationTime": 1761800000.5,
    "startTime": 1761800001.0,
    "endTime": 1761800090.0,
    "tags": [{"key": "dagster/from_ui", "value": "true"}],
}


class _Server(ThreadingHTTPServer):
    def __init__(self, handler: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass

    def reply(self, status: int, body: object) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def html(self, page: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)


class FakeDagster(_Server):
    """Answers the Jobs, Runs and Run queries by operation name, as Dagster 1.13 shapes them."""

    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = [RUN]
        self.jobs: list[dict[str, Any]] = [
            {"name": "orders_job", "description": "Orders"},
            {"name": "__ASSET_JOB", "description": None},
        ]
        self.fail_status: int | None = None
        self.graphql_errors: list[dict[str, Any]] = []
        # A webserver still starting, or a proxy in front of it, answers 200 with an HTML page.
        self.restarting = False
        self.variables: list[dict[str, Any]] = []
        server = self

        class Handler(_Handler):
            def do_POST(self) -> None:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.variables.append(request["variables"])
                if server.fail_status:
                    return self.reply(server.fail_status, {"message": "down"})
                if server.restarting:
                    return self.html(b"<html><body>Dagster is starting</body></html>")
                if server.graphql_errors:
                    return self.reply(200, {"data": None, "errors": server.graphql_errors})
                self.reply(200, {"data": server.answer(request["query"], request["variables"])})

        super().__init__(Handler)

    def answer(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if "query Jobs" in query:
            repository = {"name": "__repository__", "location": {"name": "project-code"}, "jobs": self.jobs}
            return {"repositoriesOrError": {"__typename": "RepositoryConnection", "nodes": [repository]}}
        if "query Runs" in query:
            return {"runsOrError": self._runs(variables["filter"], variables["limit"])}
        if "query LatestRunsByJob" in query:
            limit = variables["limit"]
            return {alias: self._runs(of, limit) for alias, of in variables.items() if alias != "limit"}
        run = next((run for run in self.runs if run["runId"] == variables["runId"]), None)
        if run is None:
            return {"runOrError": {"__typename": "RunNotFoundError", "message": "not found"}}
        return {"runOrError": {"__typename": "Run", **run}}

    def _runs(self, run_filter: dict[str, Any], limit: int) -> dict[str, Any]:
        job = run_filter.get("pipelineName")
        runs = [run for run in self.runs if not job or run["jobName"] == job][:limit]
        return {"__typename": "Runs", "results": runs}


def _settings(settings: Settings, **services: Any) -> Settings:
    raw = {
        "issuer_url": settings.issuer_url,
        "audiences": list(settings.audiences),
        "role_claim": settings.role_claim,
        "role_mapping": {role: list(values) for role, values in settings.role_mapping.items()},
        "precedence": list(settings.precedence),
        "stages": list(settings.stages),
    }
    return Settings.from_mapping({**raw, **services})


def _as(mint: Mint, role: str) -> dict[str, str]:
    return bearer(mint(groups=list(ROLE_MAPPING[role])))


def job_tags(**tags: str) -> list[dict[str, str]]:
    """A job definition's tags as Dagster answers them: `domain` and `product` name the product job tags."""
    keys = {"domain": "openlakeforge/silver-domain", "product": "openlakeforge/product"}
    return [{"key": keys.get(name, name), "value": value} for name, value in tags.items()]


# A product job, a maintenance job, a product job deployed before the product tag, and one whose tags are no plain
# names. None of them has run.
MAPPED_JOBS: list[dict[str, Any]] = [
    {"name": "order_revenue_pipeline", "description": "", "tags": job_tags(domain="sales", product="order_revenue")},
    {"name": "gold_maintenance", "description": "", "tags": []},
    {"name": "invoices_pipeline", "description": "", "tags": job_tags(domain="finance")},
    {"name": "odd_pipeline", "description": "", "tags": job_tags(domain="../sales", product="a/b")},
]
MAPPED = {
    "order_revenue_pipeline": ("sales", "order_revenue"),
    "gold_maintenance": (None, None),
    "invoices_pipeline": ("finance", None),
    "odd_pipeline": (None, None),
}


NOW = time.time()
HOUR = 3600


def run_aged(run_id: str, status: str, age: float, job: str = "orders_job") -> dict[str, Any]:
    created = NOW - age
    return {
        "runId": run_id,
        "jobName": job,
        "status": status,
        "creationTime": created,
        "startTime": created + 1,
        "endTime": None if status == "STARTED" else created + 60,
        "tags": [{"key": "secret/tag", "value": "do-not-expose"}],
    }


class ScheduledDagster(FakeDagster):
    def __init__(self) -> None:
        super().__init__()
        self.schedules: list[dict[str, Any]] = []
        self.fail_runs_created_after = False

    def answer(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if "query Schedules" in query:
            repository = {"schedules": self.schedules}
            return {"repositoriesOrError": {"__typename": "RepositoryConnection", "nodes": [repository]}}
        created_after = variables.get("filter", {}).get("createdAfter")
        if "query Runs" in query and created_after is not None and self.fail_runs_created_after:
            return {"runsOrError": {"__typename": "PythonError", "message": "Traceback: the run storage is down"}}
        if "query Runs" in query and created_after is not None:
            runs = [run for run in self.runs if run["creationTime"] > created_after][: variables["limit"]]
            return {"runsOrError": {"__typename": "Runs", "results": runs}}
        return super().answer(query, variables)


def due_schedule(
    status: str,
    due_age: float,
    *,
    tick_age: float | None = None,
    started_age: float | None = None,
    declared: str = "STOPPED",
) -> dict[str, Any]:
    """A daily schedule whose latest due time was `due_age` seconds ago, whatever its ticks say."""
    due = datetime.fromtimestamp(NOW - due_age, UTC)
    ticks = [] if tick_age is None else [{"timestamp": NOW - tick_age}]
    started = None if started_age is None else NOW - started_age
    return {
        "name": "orders_daily",
        "pipelineName": "orders_job",
        "cronSchedule": f"{due.minute} {due.hour} * * *",
        "executionTimezone": "UTC",
        "defaultStatus": declared,
        "scheduleState": {
            "status": status,
            "typeSpecificData": {"__typename": "ScheduleData", "startTimestamp": started},
            "ticks": ticks,
        },
    }


STAGE = "/api/v1/stages/dev/health"
PIPELINES = "/api/v1/stages/dev/health/pipelines"


def _tags(product: str) -> list[dict[str, str]]:
    return [{"key": DOMAIN_TAG, "value": "sales"}, {"key": PRODUCT_TAG, "value": product}]


def product_run(product: str, hours_ago: float) -> dict[str, Any]:
    ended = NOW - hours_ago * HOUR
    return {
        "runId": f"{product}-{hours_ago}-run-id",
        "jobName": f"{product}_pipeline",
        "status": "SUCCESS",
        "creationTime": ended - 120,
        "startTime": ended - 119,
        "endTime": ended,
        "tags": [],
    }


def product_schedule(product: str, *, status: str = "RUNNING") -> dict[str, Any]:
    return {
        "name": f"{product}_daily",
        "pipelineName": f"{product}_pipeline",
        "cronSchedule": "30 1 * * *",
        "executionTimezone": "UTC",
        "defaultStatus": "RUNNING",
        "scheduleState": {
            "status": status,
            "typeSpecificData": {"__typename": "ScheduleData", "startTimestamp": NOW - 400 * 24 * HOUR},
            "ticks": [{"timestamp": NOW - HOUR}],
        },
    }


def _age_only(files: dict[str, dict[str, bytes]]) -> None:
    """The sample project with each SLA cut to its tier and maximumAge: the other bounds depend on the time of day."""
    path = next(key for key in files["descriptors"] if key.endswith("governance.yml"))
    document = yaml.safe_load(files["descriptors"][path])
    for domain in document["domains"]:
        for product in domain["products"]:
            if "sla" in product:
                sla = product["sla"]
                product["sla"] = {"tier": sla["tier"], "freshness": {"maximumAge": sla["freshness"]["maximumAge"]}}
    files["descriptors"][path] = yaml.safe_dump(document).encode()


RUN_ID = "run-1"
FAILED = {
    **RUN,
    "runId": RUN_ID,
    "jobName": "orders_pipeline",
    "status": "FAILURE",
    "tags": [{"key": DOMAIN_TAG, "value": "sales"}],
}


class Dagster(FakeDagster):
    """Also answers the event-log read, and keeps every query it was sent."""

    def __init__(self) -> None:
        super().__init__()
        self.runs = [FAILED]
        # The product job's definition tags name its domain and product.
        self.jobs = [
            {
                "name": "orders_pipeline",
                "description": "Orders",
                "tags": [{"key": DOMAIN_TAG, "value": "sales"}, {"key": PRODUCT_TAG, "value": "orders"}],
            },
            {"name": "gold_maintenance", "description": None},
        ]
        self.events: list[dict[str, Any]] = []
        self.event_log: dict[str, Any] | None = None
        self.event_log_delay = 0.0
        self.jobs_error: str | None = None
        self.queries: list[str] = []

    def answer(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.queries.append(query)
        if "logsForRun" in query:
            time.sleep(self.event_log_delay)
            return {"logsForRun": self.event_log or {"__typename": "EventConnection", "events": self.events}}
        if "query Jobs" in query and self.jobs_error:
            return {"repositoriesOrError": {"__typename": "PythonError", "message": self.jobs_error}}
        return super().answer(query, variables)
