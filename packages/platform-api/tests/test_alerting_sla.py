"""The `sla` condition in the alert evaluator: breached SLAs open `sla_breach`, unknown ones hold what is open.

The revision is the sample project's own (`sales_core`, and `order_revenue` which reads it) with each SLA cut to its
tier and maximumAge, the Dagster is the loopback one of the health tests, and the evaluator is `run_once` itself.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import yaml
from _alerting_fakes import BASE, A, FakeBucket, FakeNotifier, _settings, _told, everything
from _dagster_fakes import UNREACHABLE, ScheduledDagster, _age_only, _tags, product_run, product_schedule
from _declared_fakes import publish_project
from openlakeforge_core.alerts import SLA_UNJUDGED_THRESHOLD, AlertKind
from openlakeforge_services.dagster import DagsterClient

from openlakeforge_platform_api.alerting.run import run_once
from openlakeforge_platform_api.alerting.store import AlertStore

HOUR = 3600
ALERTS_ENTRY = "lakehouse_code/alerts.yml"


@pytest.fixture
def dagster() -> Iterator[ScheduledDagster]:
    fake = ScheduledDagster()
    fake.jobs = [
        {"name": f"{product}_pipeline", "description": "", "tags": _tags(product)}
        for product in ("sales_core", "order_revenue")
    ]
    fake.schedules = [product_schedule("sales_core"), product_schedule("order_revenue")]
    yield fake
    fake.close()


def _published(*, sla_rule: bool = True) -> FakeBucket:
    """The sample project with an alert policy that turns the product conditions on, `sla` among them or not."""
    policy = everything(("ops",))
    if not sla_rule:
        policy = policy.replace("      sla: {}\n", "")

    def edit(files: dict[str, dict[str, bytes]]) -> None:
        _age_only(files)
        files["descriptors"][ALERTS_ENTRY] = policy.encode()

    bucket = FakeBucket()
    publish_project(bucket, stage="dev", edit=edit)
    return bucket


def _evaluate(bucket: FakeBucket, url: str, notifier: FakeNotifier) -> Any:
    return run_once(
        settings=_settings(A),
        store=AlertStore(bucket, BASE),
        dagster={"dev": DagsterClient(url)},
        notifiers={"ops": notifier},
        now=datetime.now(UTC),
    )


def _ran(dagster: ScheduledDagster, *, sales_core: float, order_revenue: float) -> None:
    dagster.runs = [product_run("sales_core", sales_core), product_run("order_revenue", order_revenue)]


def _breaches(notifier: FakeNotifier) -> list[tuple[str, dict[str, Any]]]:
    """The `sla_breach` notifications sent; the fixture's missed runs and stopped schedules open other conditions."""
    return [(key, payload) for key, payload in notifier.sent if payload["condition"] == "sla_breach"]


def _open_kinds(bucket: FakeBucket) -> list[str]:
    state = AlertStore(bucket, BASE).read_state(datetime.now(UTC))
    return sorted(incident.kind.value for incident in state.firing())


def test_a_missed_upstream_run_opens_a_breach_for_it_and_for_the_product_that_reads_it(
    dagster: ScheduledDagster,
) -> None:
    bucket, notifier = _published(), FakeNotifier()
    _ran(dagster, sales_core=28, order_revenue=1)

    _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    breaches = _breaches(notifier)
    assert [(payload["event"], payload["severity"]) for _, payload in breaches] == [("opened", "critical")] * 2
    summaries = " | ".join(str(payload["summary"]) for _, payload in breaches)
    assert "max_age_exceeded" in summaries and "upstream:sales_core" in summaries
    assert _open_kinds(bucket).count(AlertKind.SLA_BREACH.value) == 2


def test_compliant_products_open_nothing_and_each_signal_is_logged(
    dagster: ScheduledDagster, caplog: pytest.LogCaptureFixture
) -> None:
    bucket, notifier = _published(), FakeNotifier()
    _ran(dagster, sales_core=10, order_revenue=9)

    with caplog.at_level(logging.INFO):
        _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    assert _breaches(notifier) == []
    lines = sorted(record.getMessage() for record in caplog.records if record.getMessage().startswith("sla signal"))
    assert lines == [
        "sla signal: stage=dev product=order_revenue state=healthy reason=within_bounds",
        "sla signal: stage=dev product=sales_core state=healthy reason=within_bounds",
    ]


def test_an_unreadable_dagster_holds_an_open_breach_and_opens_none(dagster: ScheduledDagster) -> None:
    bucket, notifier = _published(), FakeNotifier()
    _ran(dagster, sales_core=28, order_revenue=1)
    _evaluate(bucket, f"{dagster.url}/graphql", notifier)
    told = _breaches(notifier)

    _evaluate(bucket, UNREACHABLE, notifier)

    # Unknown resolves nothing: both breaches are still open, and nobody was told anything new about them.
    assert _open_kinds(bucket).count(AlertKind.SLA_BREACH.value) == 2
    assert _breaches(notifier) == told


def test_a_stage_that_was_never_run_is_unknown_and_opens_no_incident(dagster: ScheduledDagster) -> None:
    bucket, notifier = _published(), FakeNotifier()
    dagster.runs = []

    _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    assert [item for item in _told(notifier) if item[1] == "sla_breach"] == []


def test_a_dagster_that_stays_unreadable_warns_for_the_stage_and_not_per_product(dagster: ScheduledDagster) -> None:
    bucket, notifier = _published(), FakeNotifier()

    for _ in range(SLA_UNJUDGED_THRESHOLD + 1):
        _evaluate(bucket, UNREACHABLE, notifier)

    assert _open_kinds(bucket) == [AlertKind.STAGE_UNREADABLE.value]


def test_a_recovered_product_resolves_its_breach_with_a_notification(dagster: ScheduledDagster) -> None:
    bucket, notifier = _published(), FakeNotifier()
    _ran(dagster, sales_core=28, order_revenue=1)
    _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    _ran(dagster, sales_core=2, order_revenue=1)
    _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    assert AlertKind.SLA_BREACH.value not in _open_kinds(bucket)
    assert [payload["event"] for _, payload in _breaches(notifier)].count("resolved") == 2


def test_a_stopped_schedule_closes_an_open_breach_without_a_notification(dagster: ScheduledDagster) -> None:
    bucket, notifier = _published(), FakeNotifier()
    _ran(dagster, sales_core=28, order_revenue=1)
    _evaluate(bucket, f"{dagster.url}/graphql", notifier)
    told = _breaches(notifier)

    dagster.schedules = [product_schedule("sales_core", status="STOPPED"), product_schedule("order_revenue")]
    _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    # sales_core's deadline is suspended, so its breach closes silently. order_revenue still reads the old data
    # of its stopped upstream, so its own stays open, already told.
    assert _breaches(notifier) == told
    assert _open_kinds(bucket).count(AlertKind.SLA_BREACH.value) == 1


def test_a_policy_without_the_sla_condition_opens_no_breach(dagster: ScheduledDagster) -> None:
    bucket, notifier = _published(sla_rule=False), FakeNotifier()
    _ran(dagster, sales_core=28, order_revenue=1)

    _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    assert [item for item in _told(notifier) if item[1] == "sla_breach"] == []


def test_a_stage_whose_declarations_cannot_be_read_still_evaluates_the_rest(
    dagster: ScheduledDagster, caplog: pytest.LogCaptureFixture
) -> None:
    bucket, notifier = _published(), FakeNotifier()
    _ran(dagster, sales_core=28, order_revenue=1)
    # The revision's Gold models are part of what the declarations are read from; without them they cannot be read.
    bucket.objects = {key: body for key, body in bucket.objects.items() if "/dbt/" not in key}

    with caplog.at_level(logging.WARNING):
        _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    assert any("declared SLAs could not be read" in record.getMessage() for record in caplog.records)
    assert [item for item in _told(notifier) if item[1] == "sla_breach"] == []


def test_removing_a_products_sla_closes_its_open_breach_without_a_notification(dagster: ScheduledDagster) -> None:
    bucket, notifier = _published(), FakeNotifier()
    _ran(dagster, sales_core=28, order_revenue=1)
    _evaluate(bucket, f"{dagster.url}/graphql", notifier)
    told = _breaches(notifier)
    assert _open_kinds(bucket).count(AlertKind.SLA_BREACH.value) == 2

    def without_slas(files: dict[str, dict[str, bytes]]) -> None:
        _age_only(files)
        files["descriptors"][ALERTS_ENTRY] = everything(("ops",)).encode()
        path = next(key for key in files["descriptors"] if key.endswith("governance.yml"))
        document = yaml.safe_load(files["descriptors"][path])
        for domain in document["domains"]:
            for product in domain["products"]:
                product.pop("sla", None)
        files["descriptors"][path] = yaml.safe_dump(document).encode()

    publish_project(bucket, stage="dev", edit=without_slas, seed="b")
    _evaluate(bucket, f"{dagster.url}/graphql", notifier)

    # The revision was read and declares nothing: the breaches close, and nobody is told.
    assert AlertKind.SLA_BREACH.value not in _open_kinds(bucket)
    assert _breaches(notifier) == told
