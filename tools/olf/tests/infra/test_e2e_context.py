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


def replies(expression: str = "SUM(CASE WHEN o.order_status = 'fulfilled' THEN o.net_amount END)") -> dict[str, Any]:
    declared = {"state": "ok", "reason": ""}
    table = {
        "name": _context.TABLE,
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
    _context._read_context(FakeApi(replies()), "dev")  # type: ignore[arg-type]


def test_an_escaped_expression_fails() -> None:
    with pytest.raises(E2EError, match="unescaped"):
        _context._read_context(FakeApi(replies("CASE WHEN s = &#x27;fulfilled&#x27;")), "dev")  # type: ignore[arg-type]


def test_a_section_that_is_not_ok_fails() -> None:
    body = replies()
    body["/api/v1/stages/dev/glossary/terms/sales.NetRevenue"]["published"] = {
        "state": "not_published",
        "reason": "glossary term sales.NetRevenue is not in OpenMetadata yet",
    }
    with pytest.raises(E2EError, match="not_published"):
        _context._read_context(FakeApi(body), "dev")  # type: ignore[arg-type]


def test_a_product_without_its_table_fails() -> None:
    body = replies()
    body["/api/v1/stages/dev/products/sales_core/context"]["published"]["tables"] = []
    with pytest.raises(E2EError, match="published.tables"):
        _context._read_context(FakeApi(body), "dev")  # type: ignore[arg-type]


def test_a_pod_that_is_not_ready_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    pod = {"metadata": {"name": "platform-api-1"}, "status": {"conditions": [{"type": "Ready", "status": "False"}]}}
    monkeypatch.setattr(_context, "kubectl", lambda *_a, **_k: json.dumps({"items": [pod]}))
    with pytest.raises(E2EError, match="not Ready"):
        _context._pod_ready(SimpleNamespace(platform_namespace="openlakeforge"))  # type: ignore[arg-type]
