"""The e2e comparison of declared and shown owners, experts and reviewers."""

from __future__ import annotations

from typing import Any

from openlakeforge_services.openmetadata import OpenMetadataClient

from olf.infra.e2e._owners import declares_people, owner_problems


def _client(entities: dict[str, dict[str, Any]]) -> OpenMetadataClient:
    client = OpenMetadataClient("http://x")

    def request(method: str, path: str, **_kwargs: Any) -> dict[str, Any]:
        return entities.get(path.rsplit("/", 1)[-1], {})

    client.request = request  # type: ignore[method-assign]
    return client


def _ref(kind: str, name: str) -> dict[str, str]:
    return {"id": name, "type": kind, "name": name}


TEAM = {("team", "sales-analytics")}
EXPERT = {("user", "demo-analyst")}


def test_matching_people_report_no_problem_and_are_listed() -> None:
    client = _client(
        {
            "sales": {
                "id": "1",
                "owners": [_ref("team", "sales-analytics")],
                "experts": [_ref("user", "demo-analyst")],
            },
            "sales_core": {
                "id": "2",
                "owners": [_ref("team", "sales-analytics")],
                "experts": [_ref("user", "demo-analyst")],
                "reviewers": [_ref("user", "demo-analyst")],
            },
        }
    )

    problems, found = owner_problems(
        client, domains=[("sales", TEAM, EXPERT)], products=[("sales_core", TEAM, EXPERT, EXPERT)]
    )

    assert problems == []
    assert "domain sales: owners=['sales-analytics'] experts=['demo-analyst']" in found


def test_an_entity_showing_no_owner_is_a_problem() -> None:
    client = _client({"sales": {"id": "1"}})

    problems, _found = owner_problems(client, domains=[("sales", TEAM, EXPERT)], products=[])

    assert any("domain sales: owners are []" in p for p in problems)
    assert any("experts are []" in p for p in problems)


def test_a_field_the_descriptor_does_not_declare_keeps_whatever_a_person_set() -> None:
    client = _client(
        {
            "sales_core": {
                "id": "2",
                "owners": [_ref("team", "sales-analytics")],
                "reviewers": [_ref("user", "someone")],
            }
        }
    )

    problems, found = owner_problems(client, domains=[], products=[("sales_core", TEAM, set(), set())])

    assert problems == []
    assert "reviewers=['someone']" in found[0]


def test_a_product_owner_is_checked_even_when_no_domain_declares_one() -> None:
    client = _client({"sales_core": {"id": "2", "owners": [_ref("team", "someone-else")]}})

    problems, _found = owner_problems(client, domains=[], products=[("sales_core", TEAM, set(), set())])

    assert any("data product sales_core: owners are" in p for p in problems)


def test_experts_or_reviewers_alone_are_enough_to_run_the_check() -> None:
    assert declares_people([("sales", set(), EXPERT)], [])
    assert declares_people([("sales", set(), set())], [("p", set(), set(), EXPERT)])
    assert not declares_people([("sales", set(), set())], [("p", set(), set(), set())])
