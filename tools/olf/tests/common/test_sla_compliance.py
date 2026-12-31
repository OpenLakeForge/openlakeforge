"""Observed SLA compliance: the states, the causes, and how a product's state carries to the products reading it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from openlakeforge_core import ProductSla, parse_sla
from openlakeforge_core.health import ScheduleState
from openlakeforge_core.sla_compliance import ProductEvidence, SlaState, SuccessfulRun, evaluate_compliance

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _sla(**fields: Any) -> ProductSla:
    return parse_sla({"tier": "GOLD", **fields}, where="p")


def _hours(*, ago: float) -> datetime:
    return NOW - timedelta(hours=ago)


def _fresh(ago: float = 2, **more: Any) -> ProductEvidence:
    return ProductEvidence(ScheduleState.RUNNING, last_success_at=_hours(ago=ago), **more)


def _evaluate(
    slas: dict[str, ProductSla],
    evidence: dict[str, ProductEvidence],
    producers: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, Any]:
    return evaluate_compliance("dev", slas, evidence, producers or {}, now=NOW)


AGE_26H = {"freshness": {"maximumAge": "PT26H"}}


def test_a_product_within_its_bounds_is_compliant_and_says_when_and_where_it_was_judged() -> None:
    result = _evaluate({"sales_core": _sla(**AGE_26H)}, {"sales_core": _fresh(ago=3)})["sales_core"]

    assert (result.state, result.cause) == (SlaState.COMPLIANT, "within_bounds")
    assert (result.stage, result.evaluated_at) == ("dev", NOW)
    assert (result.age, result.maximum_age) == (timedelta(hours=3), timedelta(hours=26))
    assert (result.data_as_of, result.limited_by) == (_hours(ago=3), "sales_core")


def test_a_product_older_than_its_maximum_age_is_breached() -> None:
    result = _evaluate({"sales_core": _sla(**AGE_26H)}, {"sales_core": _fresh(ago=27)})["sales_core"]

    assert (result.state, result.cause) == (SlaState.BREACHED, "max_age_exceeded")


def test_a_missed_availability_run_is_breached_even_when_the_age_is_within_bounds() -> None:
    sla = _sla(**AGE_26H, availability={"schedule": "0 2 * * *", "gracePeriod": "PT1H"})
    evidence = _fresh(ago=10, owed_due=_hours(ago=9))

    assert _evaluate({"p": sla}, {"p": evidence})["p"].cause == "run_missed"


def test_a_product_not_ready_by_its_deadline_is_breached() -> None:
    sla = _sla(freshness={"maximumAge": "PT48H", "readyBy": "06:00", "timezone": "UTC"})
    evidence = _fresh(ago=30, ready_floor=_hours(ago=24))

    result = _evaluate({"p": sla}, {"p": evidence})["p"]

    assert (result.state, result.cause) == (SlaState.BREACHED, "ready_by_missed")


def test_a_product_below_its_minimum_quality_score_is_breached() -> None:
    sla = _sla(**AGE_26H, minimumQualityScore=95)

    result = _evaluate({"p": sla}, {"p": _fresh(quality_score=80)})["p"]

    assert (result.state, result.cause) == (SlaState.BREACHED, "quality_below_minimum")
    assert (result.quality_score, result.minimum_quality_score) == (80, 95)


def test_a_quality_minimum_with_no_quality_evidence_is_unknown_never_compliant() -> None:
    result = _evaluate({"p": _sla(**AGE_26H, minimumQualityScore=95)}, {"p": _fresh()})["p"]

    assert (result.state, result.cause) == (SlaState.UNKNOWN, "no_quality_evidence")


@pytest.mark.parametrize(
    ("evidence", "cause"),
    [
        (ProductEvidence(ScheduleState.RUNNING), "no_successful_run"),
        (
            ProductEvidence(ScheduleState.RUNNING, last_success_at=_hours(ago=1), problem="Dagster could not be read"),
            "evidence_unavailable",
        ),
        (None, "evidence_unavailable"),
    ],
)
def test_missing_evidence_is_unknown_never_compliant(evidence: ProductEvidence | None, cause: str) -> None:
    result = _evaluate({"p": _sla(**AGE_26H)}, {} if evidence is None else {"p": evidence})["p"]

    assert (result.state, result.cause) == (SlaState.UNKNOWN, cause)


def test_a_due_run_with_no_success_on_record_is_unknown_not_breached() -> None:
    sla = _sla(**AGE_26H, availability={"schedule": "0 2 * * *"})
    evidence = ProductEvidence(ScheduleState.RUNNING, owed_due=_hours(ago=9))

    assert _evaluate({"p": sla}, {"p": evidence})["p"].state is SlaState.UNKNOWN


def test_a_stopped_schedule_suspends_the_deadline_instead_of_breaching() -> None:
    evidence = ProductEvidence(ScheduleState.STOPPED, last_success_at=_hours(ago=500))

    result = _evaluate({"p": _sla(**AGE_26H)}, {"p": evidence})["p"]

    assert (result.state, result.cause) == (SlaState.NOT_APPLICABLE, "schedule_stopped")


def test_a_product_run_by_hand_is_judged_by_its_declared_bounds() -> None:
    fresh = ProductEvidence(ScheduleState.ABSENT, last_success_at=_hours(ago=3))
    stale = ProductEvidence(ScheduleState.ABSENT, last_success_at=_hours(ago=30))

    assert _evaluate({"p": _sla(**AGE_26H)}, {"p": fresh})["p"].state is SlaState.COMPLIANT
    assert _evaluate({"p": _sla(**AGE_26H)}, {"p": stale})["p"].cause == "max_age_exceeded"


SALES = {"order_revenue": ("sales_core",)}
BOTH = {"sales_core": _sla(**AGE_26H), "order_revenue": _sla(freshness={"maximumAge": "PT27H"})}


def test_a_breached_upstream_breaches_its_consumer_though_the_consumer_s_own_run_succeeded() -> None:
    evidence = {"sales_core": _fresh(ago=28), "order_revenue": _fresh(ago=1)}

    results = _evaluate(BOTH, evidence, SALES)

    assert results["sales_core"].state is SlaState.BREACHED
    downstream = results["order_revenue"]
    assert (downstream.state, downstream.cause) == (SlaState.BREACHED, "upstream:sales_core")


def test_an_unknown_upstream_makes_its_consumer_unknown_with_the_upstream_cause() -> None:
    evidence = {"sales_core": ProductEvidence(ScheduleState.RUNNING), "order_revenue": _fresh(ago=1)}

    result = _evaluate(BOTH, evidence, SALES)["order_revenue"]

    assert (result.state, result.cause) == (SlaState.UNKNOWN, "upstream:sales_core")


def test_a_consumer_cannot_be_fresher_than_the_data_it_read() -> None:
    slas = {"order_revenue": _sla(freshness={"maximumAge": "PT4H"})}
    evidence = {"sales_core": _fresh(ago=6), "order_revenue": _fresh(ago=1)}

    result = _evaluate(slas, evidence, SALES)["order_revenue"]

    assert (result.state, result.cause) == (SlaState.BREACHED, "upstream:sales_core")
    assert (result.data_as_of, result.limited_by, result.age) == (_hours(ago=6), "sales_core", timedelta(hours=6))


def test_a_stopped_upstream_is_not_breached_but_its_old_data_still_limits_the_consumer() -> None:
    slas = {"order_revenue": _sla(freshness={"maximumAge": "PT27H"})}
    evidence = {
        "sales_core": ProductEvidence(ScheduleState.STOPPED, last_success_at=_hours(ago=40)),
        "order_revenue": _fresh(ago=1),
    }

    result = _evaluate(slas, evidence, SALES)["order_revenue"]

    assert (result.state, result.cause) == (SlaState.BREACHED, "upstream:sales_core")


def test_a_stopped_consumer_stays_not_applicable_whatever_its_upstream_does() -> None:
    evidence = {"sales_core": _fresh(ago=28), "order_revenue": ProductEvidence(ScheduleState.STOPPED, _hours(ago=1))}

    assert _evaluate(BOTH, evidence, SALES)["order_revenue"].state is SlaState.NOT_APPLICABLE


def test_a_state_passes_through_a_product_that_declares_no_sla() -> None:
    slas = {"a": _sla(**AGE_26H), "c": _sla(freshness={"maximumAge": "PT27H"})}
    evidence = {"a": _fresh(ago=28), "b": _fresh(ago=1), "c": _fresh(ago=1)}

    results = _evaluate(slas, evidence, {"b": ("a",), "c": ("b",)})

    assert set(results) == {"a", "c"}
    assert (results["c"].state, results["c"].cause) == (SlaState.BREACHED, "upstream:a")


def test_healthy_producer_and_consumer_are_both_compliant() -> None:
    evidence = {"sales_core": _fresh(ago=3), "order_revenue": _fresh(ago=2)}

    assert {p: r.state for p, r in _evaluate(BOTH, evidence, SALES).items()} == {
        "sales_core": SlaState.COMPLIANT,
        "order_revenue": SlaState.COMPLIANT,
    }


def test_a_dependency_cycle_ends_in_unknown_instead_of_looping() -> None:
    slas = {"a": _sla(**AGE_26H), "b": _sla(**AGE_26H)}
    evidence = {"a": _fresh(), "b": _fresh()}

    results = _evaluate(slas, evidence, {"a": ("b",), "b": ("a",)})

    assert {r.state for r in results.values()} <= {SlaState.UNKNOWN, SlaState.COMPLIANT}


def test_a_naive_clock_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        evaluate_compliance("dev", {}, {}, {}, now=datetime(2026, 1, 1))


def test_an_availability_run_nothing_shows_was_owed_is_unknown_not_a_breach() -> None:
    sla = _sla(**AGE_26H, availability={"schedule": "0 2 * * *"})
    evidence = _fresh(ago=10, availability_unobserved=True)

    result = _evaluate({"p": sla}, {"p": evidence})["p"]

    assert (result.state, result.cause) == (SlaState.UNKNOWN, "schedule_unobserved")


def test_a_breach_still_wins_over_an_availability_that_cannot_be_judged() -> None:
    sla = _sla(**AGE_26H, availability={"schedule": "0 2 * * *"})

    result = _evaluate({"p": sla}, {"p": _fresh(ago=30, availability_unobserved=True)})["p"]

    assert result.cause == "max_age_exceeded"


def _ran(began: float, ended: float) -> SuccessfulRun:
    return SuccessfulRun(_hours(ago=began), _hours(ago=ended))


def _history(*runs: SuccessfulRun) -> ProductEvidence:
    return ProductEvidence(ScheduleState.RUNNING, successes=runs, last_success_at=max(run.ended_at for run in runs))


FOUR_HOURS = {"order_revenue": _sla(freshness={"maximumAge": "PT4H"})}


def test_a_consumer_is_as_old_as_the_upstream_data_its_run_read_not_the_upstream_s_later_refresh() -> None:
    # order_revenue last ran 3 hours ago on sales_core's 28 hour old data; sales_core refreshed an hour ago since.
    evidence = {
        "sales_core": _history(_ran(29, 28), _ran(1.1, 1)),
        "order_revenue": _history(_ran(3.1, 3)),
    }

    result = _evaluate(FOUR_HOURS, evidence, SALES)["order_revenue"]

    assert (result.state, result.cause) == (SlaState.BREACHED, "upstream:sales_core")
    assert (result.data_as_of, result.age) == (_hours(ago=28), timedelta(hours=28))


def test_a_consumer_that_ran_after_the_upstream_refreshed_is_as_old_as_that_refresh() -> None:
    evidence = {"sales_core": _history(_ran(29, 28), _ran(1.6, 1.5)), "order_revenue": _history(_ran(1.0, 0.9))}

    result = _evaluate(FOUR_HOURS, evidence, SALES)["order_revenue"]

    assert (result.state, result.data_as_of, result.limited_by) == (SlaState.COMPLIANT, _hours(ago=1.5), "sales_core")


def test_a_consumer_that_began_before_any_upstream_run_on_record_is_unknown_not_compliant() -> None:
    evidence = {"sales_core": _history(_ran(1.1, 1)), "order_revenue": _history(_ran(3.1, 3))}

    result = _evaluate(FOUR_HOURS, evidence, SALES)["order_revenue"]

    assert (result.state, result.cause) == (SlaState.UNKNOWN, "upstream:sales_core")


def test_a_dependency_lattice_is_read_once_per_product_and_moment() -> None:
    # Each product reads both of the level below: without memoisation the walk doubles at every level.
    levels = 40
    names = [f"{side}{level}" for level in range(levels) for side in ("a", "b")]
    producers = {f"{side}{level}": (f"a{level - 1}", f"b{level - 1}") for level in range(1, levels) for side in "ab"}

    results = _evaluate({name: _sla(**AGE_26H) for name in names}, {name: _fresh() for name in names}, producers)

    assert {result.state for result in results.values()} == {SlaState.COMPLIANT}


def test_a_cycle_reads_the_same_whichever_product_is_judged_first() -> None:
    producers = {"a": ("b",), "b": ("a",)}
    evidence = {"a": _fresh(), "b": _fresh()}

    forward = _evaluate({"a": _sla(**AGE_26H), "b": _sla(**AGE_26H)}, evidence, producers)
    backward = _evaluate({"b": _sla(**AGE_26H), "a": _sla(**AGE_26H)}, evidence, producers)

    assert forward == backward
