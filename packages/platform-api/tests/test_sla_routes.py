"""`GET /stages/{stage}/sla`: the observed SLA of each product the activated revision declares one for.

The revision is the sample project's own (`sales_core` and `order_revenue`, which reads it), the Dagster is the
loopback one of the health tests, and the answer must carry a state and numbers, never a run or job name.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import yaml
from _alerting_fakes import FakeBucket
from _declared_fakes import publish_project
from conftest import Mint
from fastapi.testclient import TestClient
from openlakeforge_core.sla_compliance import SlaCompliance, SlaState
from test_health import ScheduledDagster
from test_reads import UNREACHABLE, _as, _settings

from openlakeforge_platform_api.app import create_app
from openlakeforge_platform_api.models import IntegrationStatus
from openlakeforge_platform_api.pipeline_health import DOMAIN_TAG, PRODUCT_TAG
from openlakeforge_platform_api.settings import Settings
from openlakeforge_platform_api.sla_compliance import StageCompliance
from openlakeforge_platform_api.sla_routes import observed_sla

OPS = "olf-ops"
SLA = "/api/v1/stages/dev/sla"
NOW = time.time()
HOUR = 3600


def _tags(product: str) -> list[dict[str, str]]:
    return [{"key": DOMAIN_TAG, "value": "sales"}, {"key": PRODUCT_TAG, "value": product}]


def _run(product: str, hours_ago: float) -> dict[str, Any]:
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


def _schedule(product: str, *, status: str = "RUNNING") -> dict[str, Any]:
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


@pytest.fixture
def dagster() -> Iterator[ScheduledDagster]:
    fake = ScheduledDagster()
    fake.jobs = [
        {"name": f"{product}_pipeline", "description": "", "tags": _tags(product)}
        for product in ("sales_core", "order_revenue")
    ]
    fake.schedules = [_schedule("sales_core"), _schedule("order_revenue")]
    yield fake
    fake.close()


def _ran(dagster: ScheduledDagster, *, sales_core: float, order_revenue: float) -> None:
    dagster.runs = [_run("sales_core", sales_core), _run("order_revenue", order_revenue)]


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


def _api(
    settings: Settings, dagster_url: str | None, *, bucket: FakeBucket | None = None, whole_sla: bool = False
) -> TestClient:
    bucket = bucket or FakeBucket()
    if bucket.objects == {}:
        publish_project(bucket, stage="dev", edit=None if whole_sla else _age_only)
    urls = {} if dagster_url is None else {"dev": dagster_url}
    configured = _settings(settings, dagster_graphql_urls=urls)
    return TestClient(create_app(replace(configured, stages=("dev", "prod"), ops_bucket=OPS), files_store=bucket))  # type: ignore[arg-type]


@pytest.fixture
def api(settings: Settings, dagster: ScheduledDagster) -> TestClient:
    return _api(settings, f"{dagster.url}/graphql")


def _states(api: TestClient, mint: Mint, role: str = "viewer") -> dict[str, tuple[str, str]]:
    response = api.get(SLA, headers=_as(mint, role))
    assert response.status_code == 200, response.text
    return {
        entry["product"]: (entry["sla"]["state"], entry["sla"]["cause"])
        for entry in response.json()["products"]
        if entry["sla"]
    }


def test_both_products_are_compliant_after_recent_runs_and_the_answer_names_no_run_or_job(
    api: TestClient, dagster: ScheduledDagster, mint: Mint
) -> None:
    _ran(dagster, sales_core=10, order_revenue=9)

    response = api.get(SLA, headers=_as(mint, "viewer"))

    assert response.status_code == 200
    body = response.json()
    assert body["observed"]["state"] == "ok"
    assert {entry["product"]: entry["sla"]["state"] for entry in body["products"]} == {
        "order_revenue": "compliant",
        "sales_core": "compliant",
    }
    assert "run-id" not in response.text and "_pipeline" not in response.text
    sales_core = next(entry for entry in body["products"] if entry["product"] == "sales_core")["sla"]
    assert sales_core["maximum_age_seconds"] == 26 * HOUR
    assert 9.9 * HOUR < sales_core["age_seconds"] < 10.1 * HOUR


def test_a_missed_upstream_run_breaches_the_product_that_reads_it(
    api: TestClient, dagster: ScheduledDagster, mint: Mint
) -> None:
    _ran(dagster, sales_core=28, order_revenue=1)

    assert _states(api, mint) == {
        "sales_core": ("breached", "max_age_exceeded"),
        "order_revenue": ("breached", "upstream:sales_core"),
    }


def test_a_stopped_schedule_is_not_applicable_instead_of_a_breach(
    settings: Settings, dagster: ScheduledDagster, mint: Mint
) -> None:
    dagster.schedules = [_schedule("sales_core", status="STOPPED"), _schedule("order_revenue")]
    dagster.runs = [_run("sales_core", 200), _run("order_revenue", 1)]

    states = _states(_api(settings, f"{dagster.url}/graphql"), mint)

    assert states["sales_core"] == ("not_applicable", "schedule_stopped")


def _hours_since_a_settled_two_am_utc() -> float:
    """The sample project's `order_revenue` runs at 02:00 UTC with a 06:00 Paris `readyBy`, so a run placed a fixed
    number of hours ago misses one of them for part of every day; runs after the last 02:00 UTC meet both.

    Within the hour after 02:00 the previous day's tick is used instead: the runs need room to finish one after the
    other, and that day's 02:00 run is still inside its grace period.
    """
    now = datetime.fromtimestamp(NOW, UTC)
    tick = now.replace(hour=2, minute=0, second=0, microsecond=0)
    while now - tick < timedelta(hours=1):
        tick -= timedelta(days=1)
    return (now - tick).total_seconds() / HOUR


def test_a_declared_quality_minimum_with_no_quality_reader_is_unknown_never_compliant(
    settings: Settings, dagster: ScheduledDagster, mint: Mint
) -> None:
    since = _hours_since_a_settled_two_am_utc()
    _ran(dagster, sales_core=since * 2 / 3, order_revenue=since / 3)

    states = _states(_api(settings, f"{dagster.url}/graphql", whole_sla=True), mint)

    assert states["order_revenue"] == ("unknown", "no_quality_evidence")


def test_an_unreadable_dagster_leaves_the_products_unknown_and_says_why(settings: Settings, mint: Mint) -> None:
    api = _api(settings, UNREACHABLE)

    body = api.get(SLA, headers=_as(mint, "viewer")).json()

    assert body["observed"]["state"] == "unknown"
    assert body["observed"]["reason"]
    assert {entry["sla"]["state"] for entry in body["products"]} == {"unknown"}
    assert {entry["state"] for entry in body["products"]} == {"unknown"}


def test_a_stage_with_no_dagster_says_the_capability_is_unavailable(settings: Settings, mint: Mint) -> None:
    body = _api(settings, None).get(SLA, headers=_as(mint, "viewer")).json()

    assert body["observed"]["state"] == "capability_unavailable"
    assert body["products"] == []


def test_a_stage_with_no_activation_says_so_instead_of_answering_empty(settings: Settings, mint: Mint) -> None:
    empty = FakeBucket()
    empty.objects["placeholder"] = b""  # a bucket in use, with no project activated on the stage

    body = _api(settings, UNREACHABLE, bucket=empty).get(SLA, headers=_as(mint, "viewer")).json()

    assert body["observed"]["state"] == "unknown"
    assert "active" in body["observed"]["reason"]


def test_a_viewer_reads_dev_only_while_a_data_engineer_reads_every_stage(
    api: TestClient, dagster: ScheduledDagster, mint: Mint
) -> None:
    _ran(dagster, sales_core=10, order_revenue=9)

    assert api.get("/api/v1/stages/prod/sla", headers=_as(mint, "viewer")).status_code == 403
    assert api.get(SLA, headers=_as(mint, "viewer")).status_code == 200
    assert api.get("/api/v1/stages/prod/sla", headers=_as(mint, "data-engineer")).status_code in (200, 404)


def test_no_token_is_refused(api: TestClient) -> None:
    assert api.get(SLA).status_code == 401


def _stage(dagster: IntegrationStatus, *entries: SlaCompliance) -> StageCompliance:
    return StageCompliance("dev", datetime(2026, 11, 28, tzinfo=UTC), dagster, entries)


def _entry(product: str, state: SlaState = SlaState.COMPLIANT) -> SlaCompliance:
    return SlaCompliance(product, "dev", state, "within_bounds", datetime(2026, 11, 28, tzinfo=UTC))


AVAILABLE = IntegrationStatus(name="dagster", status="available", reason="read from Dagster")


def test_a_context_read_places_the_observed_section_of_a_product_as_it_is() -> None:
    section = observed_sla(_stage(AVAILABLE, _entry("sales_core", SlaState.BREACHED)), "sales_core")

    assert (section.state, section.reason) == ("ok", "")
    assert section.sla is not None
    assert section.sla.state == "breached"


def test_a_product_that_declares_no_sla_has_nothing_to_observe_and_is_not_unknown() -> None:
    section = observed_sla(_stage(AVAILABLE, _entry("sales_core")), "customer_health")

    assert (section.state, section.sla) == ("ok", None)
    assert "no sla" in section.reason


def test_an_unreadable_dagster_makes_the_section_unknown_and_keeps_the_products_unknown_answer() -> None:
    down = IntegrationStatus(name="dagster", status="unavailable", reason="Dagster could not be read")

    section = observed_sla(_stage(down, _entry("sales_core", SlaState.UNKNOWN)), "sales_core")

    assert (section.state, section.reason) == ("unknown", "Dagster could not be read")
    assert section.sla is not None
    assert section.sla.state == "unknown"


def test_a_stage_without_dagster_is_capability_unavailable() -> None:
    absent = IntegrationStatus(name="dagster", status="disabled", reason="no Dagster is configured for this stage")

    assert observed_sla(_stage(absent), "sales_core").state == "capability_unavailable"


def test_the_quality_score_is_rounded_to_show_it_and_never_to_judge_it() -> None:
    entry = replace(_entry("sales_core", SlaState.BREACHED), quality_score=200 / 3, minimum_quality_score=66.67)

    assert observed_sla(_stage(AVAILABLE, entry), "sales_core").sla.quality_score == 66.67  # type: ignore[union-attr]
