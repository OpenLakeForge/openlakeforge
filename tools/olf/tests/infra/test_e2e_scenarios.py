"""The scenario file holds deployable profiles and real check groups, and covers every engine and group."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from typing import Any, get_args

import pytest
import yaml

from olf.common.profile import (
    ComputeEngine,
    DeploymentTopology,
    QueryEngine,
    load_deployment_profile,
    resolve_topology,
)
from olf.infra.e2e import _alerts
from olf.infra.e2e._shell import Group

_REPO = Path(__file__).resolve().parents[4]
_DOCUMENT: dict[str, Any] = yaml.safe_load((_REPO / ".github/e2e-scenarios.yaml").read_text())
_SCENARIOS: dict[str, Any] = _DOCUMENT["scenarios"]
_WORKFLOW = (_REPO / ".github/workflows/e2e-scenarios.yml").read_text()
_JOBS: dict[str, Any] = yaml.safe_load(_WORKFLOW)["jobs"]


def _merged(base: Any, overlay: Any) -> Any:
    """What yq's `*` does in the workflow: maps merge, anything else is replaced."""
    if isinstance(base, dict) and isinstance(overlay, dict):
        return {**base, **{key: _merged(base.get(key), value) for key, value in overlay.items()}}
    return overlay


def _topology(name: str, directory: Path) -> DeploymentTopology:
    scenario = _SCENARIOS[name]
    path = directory / "openlakeforge.yaml"
    if "profile" in scenario:
        path.write_text((_REPO / scenario["profile"]).read_text())
    else:
        path.write_text(yaml.safe_dump(_merged(_DOCUMENT["base"], {"spec": scenario["spec"]})))
    return resolve_topology(load_deployment_profile(path))


@pytest.mark.parametrize("name", _SCENARIOS)
def test_a_scenario_is_a_deployable_profile_with_known_groups(name: str, tmp_path: Path) -> None:
    scenario = _SCENARIOS[name]
    stages = {stage.name.value for stage in _topology(name, tmp_path).stages if stage.enabled}

    assert set(scenario) <= {"spec", "profile", "checks", "groups", "promote", "weekly", "paths"}
    assert scenario["groups"]
    assert {*scenario["groups"], *scenario.get("promote", [])} <= set(get_args(Group))
    assert scenario.get("checks", "core") in {"core", "all"}
    assert stages == ({"dev", "prod"} if "promote" in scenario else {"dev"})


def test_every_engine_builds_or_serves_the_data_in_a_scenario(tmp_path: Path) -> None:
    topologies = [_topology(name, tmp_path) for name, scenario in _SCENARIOS.items() if "data" in scenario["groups"]]

    assert {topology.compute_engine for topology in topologies} == set(ComputeEngine)
    assert {topology.query_engine for topology in topologies} == set(QueryEngine)


def test_the_scenarios_run_every_group() -> None:
    run = {group for scenario in _SCENARIOS.values() for group in (*scenario["groups"], *scenario.get("promote", []))}

    assert run == set(get_args(Group))


def test_the_workflow_promotes_exactly_the_scenarios_that_say_so() -> None:
    (promote,) = (step for step in _JOBS["scenario"]["steps"] if step.get("id") == "promote")
    names = json.loads(promote["if"].split("fromJSON('")[1].split("')")[0])

    assert set(names) == {name for name, scenario in _SCENARIOS.items() if "promote" in scenario}


def test_the_weekly_schedule_is_the_one_the_select_job_compares_with() -> None:
    crons = [entry["cron"] for entry in yaml.safe_load(_WORKFLOW)[True]["schedule"]]
    select = next(step for step in _JOBS["select"]["steps"] if step.get("id") == "select")

    assert [cron for cron in crons if f"github.event.schedule == '{cron}'" in select["env"]["WEEKLY"]] == crons[1:]


def test_only_the_job_that_pushes_the_image_can_write_packages() -> None:
    writers = [name for name, job in _JOBS.items() if job.get("permissions", {}).get("packages") == "write"]

    assert writers == ["image-pull"]
    assert "packages" not in yaml.safe_load(_WORKFLOW)["permissions"]


def test_only_the_report_of_the_restore_drill_leaves_the_runner() -> None:
    assert _WORKFLOW.count(".tmp/restore-drill") == _WORKFLOW.count(".tmp/restore-drill/report ") == 1


def test_the_workflow_provides_what_the_observability_checks_need() -> None:
    (receiver,) = _SCENARIOS["observability"]["spec"]["observability"]["alerts"]["receivers"]
    browser = tomllib.loads((_REPO / "tools/olf/pyproject.toml").read_text())["dependency-groups"]["browser"]

    assert receiver["secret_ref"] == {"name": _alerts.RECEIVER_REF_NAME, "key": _alerts.RECEIVER_KEY}
    assert f"create secret generic {_alerts.RECEIVER_REF_NAME}" in _WORKFLOW
    assert f"--from-literal={_alerts.RECEIVER_KEY}=https://{_alerts.STUB_NAME}.olf-system.svc/hook" in _WORKFLOW
    assert f'PLAYWRIGHT_VERSION: "{browser[0].removeprefix("playwright==")}"' in _WORKFLOW


def test_a_pull_request_can_pick_every_nightly_scenario_and_no_weekly_one() -> None:
    assert {name for name, scenario in _SCENARIOS.items() if scenario.get("paths")} == {
        name for name, scenario in _SCENARIOS.items() if not scenario.get("weekly")
    }


@pytest.mark.parametrize(
    ("name", "path"), [(name, path) for name, scenario in _SCENARIOS.items() for path in scenario.get("paths", [])]
)
def test_a_path_that_picks_a_scenario_still_exists(name: str, path: str) -> None:
    files = subprocess.run(
        ["git", "ls-files", "--", path], cwd=_REPO, check=True, capture_output=True, text=True
    ).stdout
    assert files, f"{name}: no tracked file matches {path}; update .github/e2e-scenarios.yaml"
