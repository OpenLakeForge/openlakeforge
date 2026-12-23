"""The scenario file holds deployable profiles and real check groups, and covers every compute engine."""

from __future__ import annotations

from pathlib import Path
from typing import Any, get_args

import pytest
import yaml

from olf.common.profile import ComputeEngine, DeploymentTopology, load_deployment_profile, resolve_topology
from olf.infra.e2e._shell import Group

_REPO = Path(__file__).resolve().parents[4]
_DOCUMENT: dict[str, Any] = yaml.safe_load((_REPO / ".github/e2e-scenarios.yaml").read_text())
_SCENARIOS: dict[str, Any] = _DOCUMENT["scenarios"]


def _merged(base: Any, overlay: Any) -> Any:
    """What yq's `*` does in the workflow: maps merge, anything else is replaced."""
    if isinstance(base, dict) and isinstance(overlay, dict):
        return {**base, **{key: _merged(base.get(key), value) for key, value in overlay.items()}}
    return overlay


def _topology(name: str, directory: Path) -> DeploymentTopology:
    path = directory / "openlakeforge.yaml"
    path.write_text(yaml.safe_dump(_merged(_DOCUMENT["base"], {"spec": _SCENARIOS[name]["spec"]})))
    return resolve_topology(load_deployment_profile(path))


@pytest.mark.parametrize("name", _SCENARIOS)
def test_a_scenario_is_a_deployable_profile_with_known_groups(name: str, tmp_path: Path) -> None:
    _topology(name, tmp_path)

    assert _SCENARIOS[name]["groups"]
    assert set(_SCENARIOS[name]["groups"]) <= set(get_args(Group))


def test_every_compute_engine_but_the_default_builds_the_data_in_a_scenario(tmp_path: Path) -> None:
    building = [name for name, scenario in _SCENARIOS.items() if "data" in scenario["groups"]]
    built = {_topology(name, tmp_path).compute_engine for name in building}

    # Trino is the default engine, which the nightly full e2e builds with.
    assert set(ComputeEngine) - {ComputeEngine.TRINO} <= built
