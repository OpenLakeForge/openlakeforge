"""`olf glossary`, `olf metric` and `olf product context` against a fake platform API: the request each sends, the
output, and the exit code each state earns. The canned answers are checked against the API's committed OpenAPI
document, so a field the API renames fails here instead of in a person's terminal."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import test_reads
from test_reads import ANSWERS, FakeAPI, _olf

fake = test_reads.fake  # the fake platform API fixture

OPENAPI = json.loads((Path(__file__).parents[4] / "docs/schema/platform-api.openapi.json").read_text())
STAGE = "/api/v1/stages/dev"

OK = {"state": "ok", "reason": "", "as_of": None}
PUBLISHED = {"state": "capability_unavailable", "reason": "this deployment runs without OpenMetadata", "as_of": None}
OBSERVED = {"state": "capability_unavailable", "reason": "this deployment runs without OpenMetadata", "as_of": None}
REVISION = {"project_revision": "sha256:" + "a" * 64, "activation_revision": "sha256:" + "b" * 64}
PAGE = {"total": 3, "limit": 1, "offset": 0}
TERM = {
    "fqn": "sales.NetRevenue",
    "glossary": "sales",
    "name": "NetRevenue",
    "display_name": "Net revenue",
    "description": "Revenue after discounts.\nExcludes tax.",
    "status": "Approved",
}
METRIC = {
    "name": "net_revenue",
    "product": "sales_core",
    "domain": "sales",
    "description": "Net amount of fulfilled order lines.",
    "metric_type": "SUM",
    "model": "sales",
}
AI = {"instructions": "Fulfilled orders only.", "synonyms": ["net sales"], "examples": []}


def _section(extra: dict[str, Any]) -> dict[str, Any]:
    return {**OK, **REVISION, **extra}


ANSWERS_HERE: dict[str, tuple[str, dict[str, Any]]] = {
    f"{STAGE}/glossary": (
        "GlossarySearch",
        {
            "stage": "dev",
            "query": "net",
            "declared": _section({"terms": [TERM], "page": PAGE}),
            "published": PUBLISHED,
            "observed": OBSERVED,
        },
    ),
    f"{STAGE}/glossary/terms/sales.NetRevenue": (
        "GlossaryTermContext",
        {
            "stage": "dev",
            "declared": _section(
                {
                    "term": {
                        **TERM,
                        "synonyms": ["net sales"],
                        "related_terms": ["sales.GrossRevenue"],
                        "parent": None,
                        "owner": {"type": "team", "ref": "finance"},
                        "products": ["sales_core"],
                        "domains": ["sales"],
                        "columns": [
                            {
                                "product": "sales_core",
                                "model": "fct_order_lines",
                                "column": "net_amount",
                                "file": "lakehouse_code/gold/models/sales_core/schema.yml",
                            }
                        ],
                        "metrics": ["sales_core.net_revenue"],
                        "file": "lakehouse_code/glossaries/sales.yml",
                    }
                }
            ),
            "published": PUBLISHED,
            "observed": OBSERVED,
        },
    ),
    f"{STAGE}/semantic/metrics": (
        "MetricList",
        {
            "stage": "dev",
            "declared": _section({"metrics": [METRIC], "page": PAGE}),
            "published": PUBLISHED,
            "observed": OBSERVED,
        },
    ),
    f"{STAGE}/semantic/metrics/net_revenue": (
        "MetricContext",
        {
            "stage": "dev",
            "declared": _section(
                {
                    "metric": {
                        **METRIC,
                        "expression": "SUM(CASE WHEN fct_order_lines.order_status = 'fulfilled' THEN net_amount END)",
                        "ai_context": AI,
                        "source_dataset": "fct_order_lines",
                        "source_table": "lakehouse_dev.sales_core_gold.fct_order_lines",
                        "references": ["fct_order_lines.net_amount"],
                        "glossary_terms": ["sales.NetRevenue"],
                        "glossary_terms_reason": "",
                        "ossie_version": "0.1.1",
                        "file": "semantic/sales_core/sales.ossie.yaml",
                        "content_hash": "0123456789abcdef0123",
                    }
                }
            ),
            "published": PUBLISHED,
            "observed": OBSERVED,
        },
    ),
    f"{STAGE}/products/sales_core/context": (
        "ProductContext",
        {
            "stage": "dev",
            "declared": _section(
                {
                    "product": "sales_core",
                    "name": "sales_core",
                    "display_name": "Sales core",
                    "domain": "sales",
                    "description": "Order lines and their dimensions.",
                    "owner": None,
                    "experts": [],
                    "tier": "Tier1",
                    "classification": None,
                    "lifecycle": None,
                    "type": None,
                    "glossary_terms": [],
                    "consumes_from": [],
                    "sla": {
                        "tier": "GOLD",
                        "maximum_age": "PT27H",
                        "ready_by": "06:00",
                        "timezone": "Europe/Paris",
                        "schedule": None,
                        "grace_period": None,
                        "minimum_quality_score": None,
                    },
                    "datasets": [
                        {
                            "name": "fct_order_lines",
                            "role": "Fact",
                            "table": "lakehouse_dev.sales_core_gold.fct_order_lines",
                            "description": "One row per order line.",
                            "primary_key": ["line_id"],
                            "unique_keys": [["line_id"]],
                            "ai_context": None,
                            "columns": [
                                {
                                    "name": "net_amount",
                                    "description": "Amount after discounts.",
                                    "label": "",
                                    "is_time": False,
                                    "glossary_terms": ["sales.NetRevenue"],
                                    "unique": False,
                                    "not_null": True,
                                }
                            ],
                            "columns_truncated": False,
                        }
                    ],
                    "datasets_truncated": False,
                    "join_paths": [
                        {
                            "name": "order_lines_to_account",
                            "from_dataset": "fct_order_lines",
                            "from_columns": ["account_id"],
                            "to_dataset": "dim_account",
                            "to_columns": ["account_id"],
                            "cardinality": "many_to_one",
                            "backed_by": "dbt relationships test",
                            "ai_context": None,
                        }
                    ],
                    "metrics": [METRIC],
                    "semantic_diagnostics": [],
                }
            ),
            "published": PUBLISHED,
            "observed": OBSERVED,
        },
    ),
}


@pytest.fixture(autouse=True)
def answers(monkeypatch: pytest.MonkeyPatch) -> None:
    for path, (_, body) in ANSWERS_HERE.items():
        monkeypatch.setitem(ANSWERS, path, deepcopy(body))


def _rows(stdout: str) -> dict[str, str]:
    """The first two columns of every table row that has them, keyed by the first."""
    cells = [[part.strip() for part in line.split("|")] for line in stdout.splitlines() if "|" in line]
    return {row[0]: row[1] for row in cells if len(row) > 1}


def _unreadable(path: str, reason: str) -> dict[str, Any]:
    body = deepcopy(ANSWERS_HERE[path][1])
    declared = body["declared"]
    body["declared"] = {
        **{key: value for key, value in declared.items() if key in ("terms", "metrics", "term", "metric")},
        "state": "unknown",
        "reason": reason,
        "project_revision": None,
        "activation_revision": None,
        "as_of": None,
    }
    for key in ("terms", "metrics"):
        if key in body["declared"]:
            body["declared"][key] = []
    for key in ("term", "metric"):
        if key in body["declared"]:
            body["declared"][key] = None
    return body


@pytest.mark.parametrize("path", list(ANSWERS_HERE))
def test_the_canned_answers_are_what_the_api_documents(path: str) -> None:
    name, body = ANSWERS_HERE[path]
    schema = {"$ref": f"#/components/schemas/{name}", "components": OPENAPI["components"]}

    jsonschema.Draft202012Validator(schema).validate(body)


COMMANDS = [
    ("glossary", "search", "net"),
    ("glossary", "show", "sales.NetRevenue"),
    ("metric", "list"),
    ("metric", "show", "net_revenue"),
    ("product", "context", "sales_core"),
]


@pytest.mark.parametrize("command", COMMANDS)
def test_each_command_sends_the_session_token_and_nothing_else(fake: FakeAPI, command: tuple[str, ...]) -> None:
    result = _olf(*command)

    assert result.exit_code == 0, result.output
    assert [request["authorization"] for request in fake.requests] == [f"Bearer {fake.token}"]


@pytest.mark.parametrize("command", COMMANDS)
def test_json_prints_the_apis_answer_unchanged(fake: FakeAPI, command: tuple[str, ...]) -> None:
    result = _olf(*command, "--json")

    assert result.exit_code == 0, result.output
    path = fake.requests[0]["path"]
    assert json.loads(result.stdout) == ANSWERS_HERE[path][1]
    assert _olf(*command, "--json").stdout == result.stdout


def test_glossary_search_asks_for_the_stage_page_and_text(fake: FakeAPI) -> None:
    result = _olf("glossary", "search", "net sales", "--stage", "dev", "--limit", "1", "--offset", "2")

    assert result.exit_code == 0, result.output
    assert fake.requests[0]["path"] == f"{STAGE}/glossary"
    assert fake.requests[0]["query"] == {"q": ["net sales"], "limit": ["1"], "offset": ["2"]}
    assert "sales.NetRevenue | Approved | Revenue after discounts." in result.stdout
    assert "Excludes tax" not in result.stdout
    assert "Showing 1 of 3; read on with --offset 1." in result.stdout


def test_glossary_show_lists_where_a_term_is_used(fake: FakeAPI) -> None:
    result = _olf("glossary", "show", "sales.NetRevenue")

    assert result.exit_code == 0, result.output
    rows = _rows(result.stdout)
    assert rows["metrics"] == "sales_core.net_revenue"
    assert rows["columns"] == "sales_core.fct_order_lines.net_amount"
    assert rows["owner"] == "team:finance"
    assert rows["declared in"] == "lakehouse_code/glossaries/sales.yml"


def test_metric_show_prints_the_filter_the_source_table_and_the_states(fake: FakeAPI) -> None:
    result = _olf("metric", "show", "net_revenue", "--product", "sales_core")

    assert result.exit_code == 0, result.output
    assert fake.requests[0]["query"] == {"product": ["sales_core"]}
    assert "order_status = 'fulfilled'" in result.stdout
    assert "lakehouse_dev.sales_core_gold.fct_order_lines" in result.stdout
    assert "Fulfilled orders only." in result.stdout
    assert "published | capability_unavailable | this deployment runs without OpenMetadata" in result.stdout
    assert f"project revision sha256:{'a' * 64}" in result.stdout


def test_metric_list_filters_by_product(fake: FakeAPI) -> None:
    result = _olf("metric", "list", "--product", "sales_core", "--limit", "10")

    assert result.exit_code == 0, result.output
    assert fake.requests[0]["query"] == {"limit": ["10"], "offset": ["0"], "product": ["sales_core"]}
    assert "net_revenue | sales_core | SUM" in result.stdout


def test_product_context_shows_columns_keys_and_join_paths(fake: FakeAPI) -> None:
    result = _olf("product", "context", "sales_core")

    assert result.exit_code == 0, result.output
    out = result.stdout
    assert "fct_order_lines [Fact] lakehouse_dev.sales_core_gold.fct_order_lines" in out
    assert "primary key (line_id)" in out
    assert "net_amount | Amount after discounts. | sales.NetRevenue | not_null" in out
    assert "fct_order_lines.account_id | dim_account.account_id" in out
    assert "proved by a dbt relationships test" in out
    assert _rows(out)["sla (declared)"] == "tier GOLD, max age PT27H, ready by 06:00, timezone Europe/Paris"


def test_a_timezone_is_shown_even_when_the_sla_has_no_ready_by_time(fake: FakeAPI) -> None:
    path = f"{STAGE}/products/sales_core/context"
    ANSWERS[path] = deepcopy(ANSWERS_HERE[path][1])
    ANSWERS[path]["declared"]["sla"].update(
        {"ready_by": None, "timezone": "Europe/Paris", "schedule": "0 2 * * *", "grace_period": "PT1H"}
    )

    result = _olf("product", "context", "sales_core")

    assert _rows(result.stdout)["sla (declared)"] == (
        "tier GOLD, max age PT27H, timezone Europe/Paris, schedule 0 2 * * *, grace PT1H"
    )


@pytest.mark.parametrize("command", [c for c in COMMANDS if c[:2] != ("glossary", "search")])
def test_an_unreadable_declared_section_exits_1_and_says_why(fake: FakeAPI, command: tuple[str, ...]) -> None:
    path = {
        ("glossary", "show"): f"{STAGE}/glossary/terms/sales.NetRevenue",
        ("metric", "list"): f"{STAGE}/semantic/metrics",
        ("metric", "show"): f"{STAGE}/semantic/metrics/net_revenue",
        ("product", "context"): f"{STAGE}/products/sales_core/context",
    }[command[:2]]
    reason = "no project revision is active on stage 'dev'"
    ANSWERS[path] = _unreadable(path, reason)
    if command[:2] == ("product", "context"):
        ANSWERS[path]["declared"].update({"product": "sales_core"})

    result = _olf(*command)

    assert result.exit_code == 1
    assert result.stdout.count(reason) == 1
    assert _rows(result.stdout)["declared"] == "unknown"


def test_an_unreadable_declared_section_still_prints_its_json(fake: FakeAPI) -> None:
    path = f"{STAGE}/glossary"
    ANSWERS[path] = _unreadable(path, "the object store is unreachable")

    result = _olf("glossary", "search", "net", "--json")

    assert result.exit_code == 1
    assert json.loads(result.stdout)["declared"]["state"] == "unknown"


def test_a_permission_refusal_is_reported_not_an_empty_answer(fake: FakeAPI) -> None:
    fake.refuse(403, "role 'viewer' may perform 'get_metric' only on stages: dev")

    result = _olf("metric", "show", "net_revenue", "--stage", "prod")

    assert result.exit_code != 0
    assert "only on stages: dev" in result.output
