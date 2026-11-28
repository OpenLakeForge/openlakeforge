"""What the e2e's SLA check accepts of the route's answer."""

from __future__ import annotations

from typing import Any

from olf.infra.e2e._sla import _admits, sla_problems


def _entry(product: str, state: str = "compliant", cause: str = "within_bounds") -> dict[str, Any]:
    sla = {"state": state, "cause": cause, "age_seconds": 600, "maximum_age_seconds": 93600, "quality_score": 100.0}
    return {"product": product, "state": "ok", "reason": "", "sla": sla}


def _body(*entries: dict[str, Any], state: str = "ok") -> dict[str, Any]:
    return {"observed": {"state": state, "reason": "why"}, "products": list(entries)}


def test_every_declared_product_compliant_is_accepted() -> None:
    assert sla_problems(_body(_entry("sales_core"), _entry("order_revenue")), ["sales_core", "order_revenue"]) == []


def test_a_product_that_is_not_compliant_is_named_with_its_cause_and_numbers() -> None:
    body = _body(_entry("sales_core"), _entry("order_revenue", "unknown", "no_quality_evidence"))

    (problem,) = sla_problems(body, ["sales_core", "order_revenue"])

    assert problem.startswith("order_revenue: unknown (no_quality_evidence)")


def test_a_declared_product_the_route_does_not_list_is_a_problem() -> None:
    (problem,) = sla_problems(_body(_entry("sales_core")), ["sales_core", "order_revenue"])

    assert "order_revenue" in problem


def test_a_stage_that_could_not_be_observed_is_a_problem_whatever_the_products_say() -> None:
    (problem,) = sla_problems(_body(_entry("sales_core"), state="unknown"), ["sales_core"])

    assert "could not be observed" in problem


def test_a_viewer_is_admitted_on_dev_only() -> None:
    precedence = ["platform-admin", "data-engineer", "analyst", "viewer"]

    assert _admits("dev")(precedence)("viewer")
    assert not _admits("prod")(precedence)("viewer")
    assert _admits("prod")(precedence)("analyst")
