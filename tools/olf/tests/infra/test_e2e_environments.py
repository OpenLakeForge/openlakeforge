import dataclasses
from pathlib import Path

import pytest
from conftest import e2e_cfg

from olf.infra.e2e import _runner
from olf.infra.e2e._shell import ENVIRONMENTS

ROUTES_LABEL = "landing page routes"
PERIMETER_LABELS = {
    "identity sign-in and perimeter role decisions",
    "perimeter dashboard latency",
    "issuer-outage recovery drill",
}
NETWORK_LABEL = "network flows and service-account RBAC"


def _labels(cfg) -> set[str]:
    return {a.label for a in _runner.full_assertions(cfg)}


def test_environment_table_attributes() -> None:
    assert set(ENVIRONMENTS) == {"local", "azure", "aws", "scaleway"}
    flags = {
        name: (s.kind_drills, s.network_policy, s.ingress, s.node_log_collector, s.local_stack, s.seaweedfs)
        for name, s in ENVIRONMENTS.items()
    }
    assert flags == {
        "local": (True, True, True, True, True, True),
        "azure": (False, False, False, False, False, True),
        "aws": (False, False, False, False, False, False),
        "scaleway": (False, False, False, False, False, False),
    }
    assert [n for n, s in ENVIRONMENTS.items() if s.smoke_preflight] == ["aws"]


def test_a_contract_with_routes_runs_the_route_assertions(tmp_path: Path) -> None:
    contracts = {"shared": {"access": {"routes": {}}}}
    cfg = dataclasses.replace(e2e_cfg(tmp_path, env="aws"), provider_contracts=contracts)
    assert ROUTES_LABEL in _labels(cfg)
    assert not PERIMETER_LABELS & _labels(cfg)


def test_a_contract_without_routes_skips_the_route_assertions(tmp_path: Path) -> None:
    contracts = {"shared": {"access": {"implementation": "access.kubectl_port_forward"}}}
    cfg = dataclasses.replace(e2e_cfg(tmp_path, env="local"), provider_contracts=contracts)
    assert not {ROUTES_LABEL} & _labels(cfg)
    assert not PERIMETER_LABELS & _labels(cfg)


@pytest.mark.parametrize("enabled", [True, False])
def test_the_perimeter_assertions_follow_an_enabled_perimeter(tmp_path: Path, enabled: bool) -> None:
    contracts = {"shared": {"access": {"routes": {}, "perimeter": {"enabled": enabled}}}}
    cfg = dataclasses.replace(e2e_cfg(tmp_path, env="aws"), provider_contracts=contracts)
    assert (PERIMETER_LABELS <= _labels(cfg)) is enabled


def test_network_assertions_follow_the_table_not_the_contract(tmp_path: Path) -> None:
    assert NETWORK_LABEL in _labels(e2e_cfg(tmp_path, env="local"))
    assert NETWORK_LABEL not in _labels(e2e_cfg(tmp_path, env="aws"))
