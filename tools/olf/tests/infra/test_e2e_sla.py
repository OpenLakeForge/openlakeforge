"""What the e2e's SLA check accepts of the route's answer."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import e2e_cfg

from olf.infra.e2e import _sla
from olf.infra.e2e._sla import _admits, describe, pods_not_ready, sla_problems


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


def _pod(name: str, phase: str = "Running", *ready: bool) -> dict[str, Any]:
    return {"metadata": {"name": name}, "status": {"phase": phase, "containerStatuses": [{"ready": r} for r in ready]}}


def test_ready_platform_api_pods_are_accepted() -> None:
    assert pods_not_ready({"items": [_pod("api-1", "Running", True), _pod("api-2", "Running", True, True)]}) == []


def test_a_pod_that_is_pending_or_has_an_unready_container_is_named() -> None:
    problems = pods_not_ready({"items": [_pod("api-1", "Running", True, False), _pod("api-2", "Pending")]})

    assert [problem.split(":")[0] for problem in problems] == ["api-1", "api-2"]


def test_no_platform_api_pod_is_a_problem_not_a_pass() -> None:
    assert pods_not_ready({"items": []}) == ["no platform API pod exists"]


def test_each_product_is_described_with_its_cause_and_the_data_it_rests_on() -> None:
    entry = _entry("order_revenue", "breached", "upstream:sales_core")
    entry["sla"].update({"data_as_of": "2026-11-27T01:00:00Z", "limited_by": "sales_core"})

    (line,) = describe(_body(entry))

    assert "order_revenue: breached (upstream:sales_core)" in line
    assert "data as of 2026-11-27T01:00:00Z limited by sales_core" in line


def test_a_finished_job_pod_the_label_also_selects_is_not_the_platform_api() -> None:
    """The failure of the first live run: `platform-api-superset-users-*` is a Succeeded Job pod, not an API pod."""
    job = _pod("platform-api-superset-users-c8bhh", "Succeeded", False)
    job["metadata"]["ownerReferences"] = [{"kind": "Job", "name": "platform-api-superset-users"}]

    assert pods_not_ready({"items": [_pod("api-1", "Running", True), job]}) == []
    assert pods_not_ready({"items": [job]}) == ["no platform API pod exists"]


def test_a_deployment_with_no_platform_api_is_skipped_before_its_pods_are_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stack without access has no platform API pod: `api_session` skips it, and readiness must not fail first."""
    cfg = e2e_cfg(tmp_path)
    product = SimpleNamespace(id="sales_core", sla=object())
    cfg = replace(cfg, inventory=SimpleNamespace(products=[product]))  # type: ignore[type-var]
    monkeypatch.setattr(_sla, "cfg_environ", lambda _cfg: {})

    @contextmanager
    def no_api(*_args: Any, **_kwargs: Any) -> Iterator[None]:
        yield None

    def not_called(_cfg: Any) -> None:
        raise AssertionError("readiness was required of a deployment with no platform API")

    monkeypatch.setattr(_sla, "api_session", no_api)
    monkeypatch.setattr(_sla, "check_platform_api_ready", not_called)

    _sla.check_sla_compliance(cfg)
