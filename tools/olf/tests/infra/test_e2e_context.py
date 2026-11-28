"""The governed-context e2e check refuses what a half-working deployment would return."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from olf.infra.e2e import _context
from olf.infra.e2e._shell import E2EError

PUBLISHED_OK: dict[str, Any] = {"state": "ok", "reason": "", "as_of": "2026-11-28T18:00:00+00:00"}


class FakeApi:
    def __init__(self, replies: dict[str, dict[str, Any]]) -> None:
        self.replies = replies

    def read(self, path: str, role: str | None = None) -> dict[str, Any]:
        return self.replies[path]


SQL = "SUM(CASE WHEN o.order_status = 'fulfilled' THEN o.net_amount END)"


def replies(expression: str = SQL) -> dict[str, Any]:
    declared = {"state": "ok", "reason": ""}
    table = {
        "name": "fct_order_lines",
        "fqn": "x.y.z",
        "constraints": [{"type": "PRIMARY_KEY", "columns": ["line_id"], "referred_columns": []}],
        "columns": [{"name": "line_id", "description": "Order line identifier."}],
    }
    return {
        "/api/v1/stages/dev/semantic/metrics/net_revenue": {
            "declared": declared,
            "published": {**PUBLISHED_OK, "expression": expression, "metric_type": "SUM", "in_sync": True},
        },
        "/api/v1/stages/dev/glossary/terms/sales.NetRevenue": {
            "declared": declared,
            "published": {**PUBLISHED_OK, "status": "Approved", "related_terms": []},
        },
        "/api/v1/stages/dev/products/sales_core/context": {
            "declared": declared,
            "published": {**PUBLISHED_OK, "tables": [table], "tables_reason": ""},
        },
    }


def test_a_published_metric_term_and_product_pass() -> None:
    _context._read_context(FakeApi(replies()), "dev", SQL, "fct_order_lines")  # type: ignore[arg-type]


def test_an_escaped_expression_fails() -> None:
    with pytest.raises(E2EError, match="declared SQL"):
        _context._read_context(FakeApi(replies("CASE WHEN s = &#x27;fulfilled&#x27;")), "dev", SQL, "fct_order_lines")  # type: ignore[arg-type]


def test_a_section_that_is_not_ok_fails() -> None:
    body = replies()
    body["/api/v1/stages/dev/glossary/terms/sales.NetRevenue"]["published"] = {
        "state": "not_published",
        "reason": "glossary term sales.NetRevenue is not in OpenMetadata yet",
    }
    with pytest.raises(E2EError, match="not_published"):
        _context._read_context(FakeApi(body), "dev", SQL, "fct_order_lines")  # type: ignore[arg-type]


def test_a_product_without_its_table_fails() -> None:
    body = replies()
    body["/api/v1/stages/dev/products/sales_core/context"]["published"]["tables"] = []
    with pytest.raises(E2EError, match="published.tables"):
        _context._read_context(FakeApi(body), "dev", SQL, "fct_order_lines")  # type: ignore[arg-type]


def test_a_pod_that_is_not_ready_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    pod = {"metadata": {"name": "platform-api-1"}, "status": {"conditions": [{"type": "Ready", "status": "False"}]}}
    monkeypatch.setattr(_context, "kubectl", lambda *_a, **_k: json.dumps({"items": [pod]}))
    with pytest.raises(E2EError, match="not Ready"):
        _context._pod_ready(SimpleNamespace(platform_namespace="openlakeforge"))  # type: ignore[arg-type]


def _cfg(products: list[str], metrics: list[str], terms: list[str]) -> Any:
    model = SimpleNamespace(metrics=[SimpleNamespace(name=n) for n in metrics])
    inventory = SimpleNamespace(
        products=[SimpleNamespace(id=p) for p in products],
        semantic_inventory=SimpleNamespace(models=[model]),
        glossaries=[SimpleNamespace(terms=[SimpleNamespace(fqn=t) for t in terms])],
    )
    return SimpleNamespace(inventory=inventory, platform_namespace="openlakeforge")


def test_a_project_that_declares_the_demo_entities_is_checked() -> None:
    assert _context._undeclared(_cfg(["sales_core"], ["net_revenue"], ["sales.NetRevenue"])) is None


@pytest.mark.parametrize(
    ("products", "metrics", "terms", "named"),
    [
        ([], ["net_revenue"], ["sales.NetRevenue"], "product sales_core"),
        (["sales_core"], [], ["sales.NetRevenue"], "metric net_revenue"),
        (["sales_core"], ["net_revenue"], [], "glossary term sales.NetRevenue"),
    ],
)
def test_a_project_without_the_demo_entities_skips_the_check(
    products: list[str], metrics: list[str], terms: list[str], named: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_context, "_pod_ready", lambda _cfg: pytest.fail("no pod is read for a skipped check"))
    assert _context._undeclared(_cfg(products, metrics, terms)) == named
    _context.check_context_reads(_cfg(products, metrics, terms))


def test_a_deployment_without_the_api_route_reads_no_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    @contextmanager
    def no_session(*_a: Any, **_k: Any) -> Any:
        yield None

    monkeypatch.setattr(_context, "api_session", no_session)
    monkeypatch.setattr(_context, "_pod_ready", lambda _cfg: pytest.fail("no API, so no pod to read"))
    _context.check_context_reads(_cfg(["sales_core"], ["net_revenue"], ["sales.NetRevenue"]))


def test_a_table_the_project_does_not_declare_is_not_demanded() -> None:
    body = replies()
    table = body["/api/v1/stages/dev/products/sales_core/context"]["published"]["tables"][0]
    table["name"] = "fct_bookings"
    _context._read_context(FakeApi(body), "dev", SQL, "fct_bookings")  # type: ignore[arg-type]


def _declared(datasets: list[Any], references: tuple[tuple[str, str], ...]) -> Any:
    metric = SimpleNamespace(name="net_revenue", expression="  SUM(x)  ", references=references)
    return SimpleNamespace(
        inventory=SimpleNamespace(
            products=[SimpleNamespace(id="sales_core", gold_namespace="sales_core")],
            semantic_inventory=SimpleNamespace(models=[SimpleNamespace(metrics=[metric], datasets=datasets)]),
        )
    )


def test_the_expected_sql_and_table_come_from_the_declared_metric() -> None:
    lines = SimpleNamespace(name="lines", table="fct_lines", schema="sales_core")
    cfg = _declared([lines], (("lines", "x"),))
    assert _context._expected(cfg) == ("SUM(x)", "fct_lines")  # type: ignore[arg-type]


def test_a_table_of_another_products_schema_is_not_demanded() -> None:
    other = SimpleNamespace(name="accounts", table="dim_account", schema="crm_core")
    lines = SimpleNamespace(name="lines", table="fct_lines", schema="sales_core")
    cfg = _declared([other, lines], (("accounts", "id"), ("lines", "x")))
    assert _context._expected(cfg) == ("SUM(x)", "fct_lines")  # type: ignore[arg-type]
    only_other = _declared([other], (("accounts", "id"),))
    assert _context._expected(only_other) == ("SUM(x)", "")  # type: ignore[arg-type]


def test_no_table_expected_demands_none() -> None:
    _context._read_context(FakeApi(replies()), "dev", SQL, "")  # type: ignore[arg-type]


def test_a_completed_job_pod_with_the_api_label_is_not_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    api = {
        "metadata": {"name": "platform-api-1", "ownerReferences": [{"kind": "ReplicaSet"}]},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }
    sync = {
        "metadata": {"name": "platform-api-superset-users-1", "ownerReferences": [{"kind": "Job"}]},
        "status": {"conditions": [{"type": "Ready", "status": "False"}]},
    }
    monkeypatch.setattr(_context, "kubectl", lambda *_a, **_k: json.dumps({"items": [sync, api]}))
    _context._pod_ready(SimpleNamespace(platform_namespace="openlakeforge"))  # type: ignore[arg-type]


def test_only_job_pods_means_no_api_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    sync = {"metadata": {"name": "s", "ownerReferences": [{"kind": "Job"}]}, "status": {}}
    monkeypatch.setattr(_context, "kubectl", lambda *_a, **_k: json.dumps({"items": [sync]}))
    with pytest.raises(E2EError, match="no platform API pod"):
        _context._pod_ready(SimpleNamespace(platform_namespace="openlakeforge"))  # type: ignore[arg-type]
