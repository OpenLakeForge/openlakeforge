"""What the v0.7.5 exit-chain assertions accept, and the scratch project the stale drill is built from."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from conftest import E2E_INVENTORY, E2E_REPO_ROOT, e2e_cfg
from openlakeforge_core import load_lakehouse_inventory
from openlakeforge_services.drift import CHANGED, STALE, DriftItem

from olf.infra.e2e import _exit_chain
from olf.infra.e2e._exit_chain import (
    ScheduleControl,
    StageEvidence,
    chain_problems,
    drop_metric_and_rename_term,
    isolation_problems,
    not_applicable_problem,
    stale_problems,
    stop_mutation,
    survived_problems,
)
from olf.infra.e2e._shell import E2EError

EXPRESSION = "SUM(CASE WHEN fct_order_lines.order_status = 'fulfilled' THEN fct_order_lines.net_amount END)"


def _bodies(stage: str = "dev", **override: Any) -> tuple[dict, dict, dict, dict]:
    consumer = {"declared": {"consumes_from": [{"producer": "sales_core", "models": ["fct_order_lines"]}]}}
    term = {
        "declared": {
            "term": {
                "products": ["order_revenue"],
                "columns": [{"product": "sales_core", "model": "fct_order_lines", "column": "net_amount"}],
                "metrics": ["sales_core.net_revenue"],
            }
        }
    }
    metric = {
        "declared": {"metric": {"product": "sales_core", "source_dataset": "fct_order_lines"}},
        "published": {
            "fqn": f"net_revenue_{stage}",
            "expression": EXPRESSION,
            "glossary_terms": ["sales.NetRevenue"],
            "data_products": ["sales_core"],
            "ossie_version": "0.1.1",
            "source_file": "semantic/sales_core/sales.ossie.yaml",
            "content_hash": "abc",
            "in_sync": True,
        },
    }
    producer = {
        "declared": {
            "join_paths": [
                {
                    "from_dataset": "fct_order_lines",
                    "to_dataset": "dim_account",
                    "from_columns": ["account_id"],
                    "to_columns": ["account_id"],
                    "cardinality": "many_to_one",
                }
            ]
        },
        "published": {
            "tables": [
                {
                    "name": "fct_order_lines",
                    "constraints": [
                        {
                            "type": "FOREIGN_KEY",
                            "columns": ["account_id"],
                            "referred_columns": [f"polaris.lakehouse_{stage}.sales_core_gold.dim_account.account_id"],
                        }
                    ],
                }
            ]
        },
    }
    bodies = {"consumer": consumer, "term": term, "metric": metric, "producer": producer}
    for key, change in override.items():
        change(bodies[key])
    return bodies["consumer"], bodies["term"], bodies["metric"], bodies["producer"]


def test_a_complete_chain_prints_every_hop_and_has_no_problem() -> None:
    hops, problems = chain_problems("dev", *_bodies())

    assert problems == []
    assert [hop.split(" ")[0] for hop in hops] == ["order_revenue", "glossary", "metric", "join"]
    assert "consumesFrom sales_core" in hops[0]


@pytest.mark.parametrize(
    ("override", "fragment"),
    [
        ({"consumer": lambda b: b["declared"].update(consumes_from=[])}, "does not declare consumesFrom"),
        ({"term": lambda b: b["declared"]["term"].update(metrics=[])}, "does not link its metric"),
        (
            {"metric": lambda b: b["published"].update(expression="SUM(fct_order_lines.net_amount)")},
            "no fulfilled-orders filter",
        ),
        ({"metric": lambda b: b["published"].update(fqn="net_revenue_prod")}, "not net_revenue_dev"),
        ({"metric": lambda b: b["published"].update(in_sync=False)}, "not in sync"),
        ({"producer": lambda b: b["declared"].update(join_paths=[])}, "no join path"),
        ({"producer": lambda b: b["published"]["tables"][0].update(constraints=[])}, "no join path"),
    ],
)
def test_a_hop_that_does_not_hold_is_named(override: dict[str, Any], fragment: str) -> None:
    _, problems = chain_problems("dev", *_bodies(**override))

    assert any(fragment in problem for problem in problems), problems


def _evidence(stage: str, **change: Any) -> StageEvidence:
    values: dict[str, Any] = {
        "stage": stage,
        "metric_fqn": f"net_revenue_{stage}",
        "fact_fqn": f"polaris.lakehouse_{stage}.sales_core_gold.fct_order_lines",
        "constraint_types": ("PRIMARY_KEY", "FOREIGN_KEY"),
        "profile_fqn": f"polaris.lakehouse_{stage}.sales_core_gold.fct_order_lines",
        "profile_rows": 100.0,
        "sla_state": "compliant",
        "revision": "abc123",
    }
    return StageEvidence(**{**values, **change})


def test_two_stages_with_their_own_state_from_one_revision_are_separate() -> None:
    assert isolation_problems([_evidence("dev"), _evidence("prod")]) == []


def test_a_stage_that_reads_another_stage_s_table_or_metric_is_named() -> None:
    prod = _evidence("prod", metric_fqn="net_revenue_dev", profile_fqn="polaris.lakehouse_dev.x.fct_order_lines")

    problems = isolation_problems([_evidence("dev"), prod])

    assert any("prod: the metric" in p for p in problems)
    assert any("prod: the fct_order_lines profile is of" in p for p in problems)
    assert any("share a metric" in p for p in problems)


def test_stages_that_hold_different_revisions_are_a_problem() -> None:
    (problem,) = isolation_problems([_evidence("dev"), _evidence("prod", revision="def456")])

    assert "different revisions" in problem


def test_a_stage_without_its_key_constraints_or_sla_answer_is_named() -> None:
    problems = isolation_problems([_evidence("dev", constraint_types=("PRIMARY_KEY",), sla_state=None)])

    assert any("no FOREIGN_KEY" in p for p in problems)
    assert any("no entry for order_revenue" in p for p in problems)


def _sla(state: str, cause: str) -> dict[str, Any]:
    return {"products": [{"product": "order_revenue", "sla": {"state": state, "cause": cause}}]}


def test_a_stopped_schedule_is_only_accepted_as_not_applicable_with_that_cause() -> None:
    assert not_applicable_problem(_sla("not_applicable", "schedule_stopped"), "order_revenue") is None
    assert "compliant" in (not_applicable_problem(_sla("compliant", "within_bounds"), "order_revenue") or "")
    assert "no answer" in (not_applicable_problem({"products": []}, "order_revenue") or "")


def test_the_stop_mutation_follows_the_arguments_the_schema_gives_it() -> None:
    state = {"id": "origin", "selectorId": "selector"}

    both, variables = stop_mutation({"stopRunningSchedule": {"scheduleOriginId", "scheduleSelectorId"}}, state)
    only_id, id_variables = stop_mutation({"stopRunningSchedule": {"id"}}, state)

    assert "scheduleOriginId: $o, scheduleSelectorId: $s" in both and variables == {"o": "origin", "s": "selector"}
    assert "stopRunningSchedule(id: $i)" in only_id and id_variables == {"i": "origin"}
    with pytest.raises(E2EError, match="no stopRunningSchedule"):
        stop_mutation({}, state)
    with pytest.raises(E2EError, match="does not know"):
        stop_mutation({"stopRunningSchedule": {"other"}}, state)


class _Dagster:
    """A Dagster whose schedule status changes only when a mutation succeeds."""

    def __init__(self, *, stops: bool = True) -> None:
        self.status = "RUNNING"
        self.stops = stops
        self.queries: list[str] = []

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        self.queries.append(query)
        if "__type(name" in query:
            return {"__type": {"fields": [{"name": "stopRunningSchedule", "args": [{"name": "id"}]}]}}
        if "scheduleOrError" in query:
            state = {"id": "origin", "selectorId": "selector", "status": self.status}
            return {"scheduleOrError": {"__typename": "Schedule", "scheduleState": state}}
        if "stopRunningSchedule" in query:
            self.status = "STOPPED" if self.stops else self.status
            return {"stopRunningSchedule": {"__typename": "ScheduleStateResult"}}
        self.status = "RUNNING"
        return {"startSchedule": {"__typename": "ScheduleStateResult"}}


def _ref() -> Any:
    return _exit_chain.ScheduleRef("loc", "repo", "order_revenue_schedule", ())  # type: ignore[arg-type]


def test_a_schedule_is_stopped_and_started_and_its_status_read_back() -> None:
    dagster = _Dagster()
    control = ScheduleControl(dagster, _ref())

    control.stop()
    assert dagster.status == "STOPPED"
    control.start()
    assert dagster.status == "RUNNING"


def test_a_stop_that_leaves_the_schedule_running_fails_instead_of_passing() -> None:
    with pytest.raises(E2EError, match="reads RUNNING after it was stopped"):
        ScheduleControl(_Dagster(stops=False), _ref()).stop()


def test_the_scratch_project_drops_the_metric_and_renames_the_term_and_still_loads(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    _exit_chain.shutil.copytree(E2E_REPO_ROOT / "lakehouse_code", checkout / "lakehouse_code")
    # What `olf check dbt` leaves in a checkout: dbt names a directory after each compiled schema.yml.
    (checkout / "lakehouse_code/gold/target/compiled/gold/models/sales_core/schema.yml").mkdir(
        parents=True, exist_ok=True
    )
    scratch = tmp_path / "scratch"
    code = _exit_chain._copy_project(checkout, scratch)

    drop_metric_and_rename_term(code)

    ossie = (code / "semantic" / "sales_core" / "sales.ossie.yaml").read_text()
    assert "name: net_revenue\n" not in ossie and "name: gross_revenue\n" in ossie
    glossary = (code / "glossaries" / "sales.yml").read_text()
    assert "- name: GrossRevenueRenamed\n" in glossary and "sales.GrossRevenueRenamed" in glossary
    assert "sales.GrossRevenue\n" not in glossary and "sales.GrossRevenue," not in glossary
    assert "sales.GrossRevenueRenamed" in (code / "governance.yml").read_text()
    inventory = load_lakehouse_inventory(scratch)
    assert inventory.products
    metrics = {m.name for model in inventory.semantic_inventory.models for m in model.metrics}
    assert "net_revenue" not in metrics and "gross_revenue" in metrics


def test_the_live_project_is_untouched_by_the_scratch_copy() -> None:
    assert "name: net_revenue\n" in (E2E_REPO_ROOT / "lakehouse_code/semantic/sales_core/sales.ossie.yaml").read_text()


def test_the_stale_drill_wants_the_metric_in_its_stage_and_the_term_as_shared() -> None:
    items = [
        DriftItem(STALE, "metric", "net_revenue_dev", "dev", "x"),
        DriftItem(STALE, "glossary term", "sales.GrossRevenue", "shared", "x"),
        DriftItem(CHANGED, "glossary term", "sales.NetRevenue", "shared", "relatedTerms"),
    ]

    assert stale_problems(items, "dev") == []
    (problem,) = stale_problems(items[:1], "dev")
    assert "glossary term sales.GrossRevenue" in problem
    assert stale_problems(items, "prod")


def test_a_redeploy_that_keeps_the_human_edits_and_the_role_tag_passes() -> None:
    kept = {
        "description": _exit_chain.HUMAN_DESCRIPTION,
        "tags": [{"tagFQN": _exit_chain.HUMAN_TAG}, {"tagFQN": "GoldRole.Dimension"}],
    }

    assert survived_problems(kept) == []
    lost = survived_problems({"description": "crawled", "tags": [{"tagFQN": "GoldRole.Dimension"}]})
    assert len(lost) == 2


def test_the_schedule_is_found_by_the_product_s_job_not_by_the_product_id() -> None:
    data = {
        "repositoriesOrError": {
            "__typename": "RepositoryConnection",
            "nodes": [
                {
                    "name": "repo",
                    "location": {"name": "loc"},
                    "schedules": [
                        {
                            "name": "order_revenue_schedule",
                            "pipelineName": "order_revenue_pipeline",
                            "futureTicks": {"results": [{"timestamp": 1_800_000_000}, {"timestamp": 1_800_086_400}]},
                        }
                    ],
                }
            ],
        }
    }

    job = next(p.job_name for p in E2E_INVENTORY.products if p.id == "order_revenue")
    assert job == "order_revenue_pipeline"
    assert _exit_chain.find_schedule(data, "order_revenue") is None
    found = _exit_chain.find_schedule(data, job)
    assert found is not None and found.name == "order_revenue_schedule"


def test_the_demo_project_declares_everything_the_exit_chain_reads(tmp_path: Path) -> None:
    assert _exit_chain._undeclared_chain(e2e_cfg(tmp_path)) is None


def test_a_project_without_the_join_the_chain_walks_skips_the_gate_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    monkeypatch.setattr(_exit_chain, "_undeclared", lambda _cfg: None)
    metric = SimpleNamespace(name="net_revenue")
    model = SimpleNamespace(metrics=[metric], datasets=[SimpleNamespace(name="fct_order_lines")], relationships=[])
    inventory = SimpleNamespace(
        products=[SimpleNamespace(id="order_revenue")], semantic_inventory=SimpleNamespace(models=[model])
    )

    absent = _exit_chain._undeclared_chain(replace(e2e_cfg(tmp_path), inventory=inventory))

    assert absent is not None and "dim_account" in absent


def test_a_stage_is_held_to_the_revision_of_the_stages_before_it_not_of_those_it_has_not_reached() -> None:
    dev = _evidence("dev", revision="new")
    uat = _evidence("uat", revision="new")
    prod = _evidence("prod", revision="old")

    assert isolation_problems([dev, uat, prod], "uat") == []
    assert isolation_problems([dev, uat, prod], "dev") == []
    assert any("different revisions" in p for p in isolation_problems([dev, uat, prod], "prod"))
    assert any("different revisions" in p for p in isolation_problems([dev, prod]))


class _Table:
    """OpenMetadata's table endpoint as far as the human-edit drill uses it: description and tags by JSON Patch."""

    def __init__(self, tags: list[str], description: str = "") -> None:
        self.entity: dict[str, Any] = {
            "id": "t1",
            "description": description,
            "tags": [{"tagFQN": tag} for tag in tags],
        }

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if method == "GET":
            return {k: v for k, v in self.entity.items() if v or k == "id"}
        for op in kwargs["json_body"]:
            target = op["path"].strip("/").split("/")
            if target[0] == "description":
                if op["op"] == "remove":
                    self.entity["description"] = ""
                else:
                    self.entity["description"] = op["value"]
            elif op["op"] == "remove":
                self.entity["tags"].pop(int(target[1]))
            elif target == ["tags"]:
                self.entity["tags"] = list(op["value"])
            else:
                self.entity["tags"].append(op["value"])
        return {}

    def tags(self) -> list[str]:
        return [t["tagFQN"] for t in self.entity["tags"]]


def test_the_human_edit_drill_removes_only_what_it_added() -> None:
    table = _Table(["GoldRole.Dimension"], "crawled")

    with _exit_chain._human_edit(table, "x.y.z"):  # type: ignore[arg-type]  # a stand-in client
        assert table.tags() == ["GoldRole.Dimension", _exit_chain.HUMAN_TAG]
        assert table.entity["description"] == _exit_chain.HUMAN_DESCRIPTION

    assert table.tags() == ["GoldRole.Dimension"] and table.entity["description"] == "crawled"


def test_a_tag_a_person_put_there_before_the_drill_is_still_there_after_it() -> None:
    table = _Table(["GoldRole.Dimension", _exit_chain.HUMAN_TAG])

    with _exit_chain._human_edit(table, "x.y.z"):  # type: ignore[arg-type]  # a stand-in client
        assert table.tags().count(_exit_chain.HUMAN_TAG) == 1

    assert table.tags() == ["GoldRole.Dimension", _exit_chain.HUMAN_TAG]
    assert table.entity["description"] == ""
