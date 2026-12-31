from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from olf.common.capacity import (
    Verdict,
    check_cloud,
    check_local,
    compute_capacity,
    millicores,
    node_pool,
)
from olf.common.commands.checks._resources import workload_requests
from olf.common.commands.profile import app as profile_app
from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import DeploymentTopology, load_deployment_profile, resolve_topology, validate_deployment_profile
from olf.infra.deployment.activation import CODE_SERVER_REQUESTS
from olf.infra.deployment.engine import DeploymentEngine, DeploymentPhase

ROOT = Path(__file__).resolve().parents[4]
MIB = 2**20
GIB = 2**30
# Docker's memory on a GitHub-hosted 16 GB runner, which deploys the conformance profile in CI.
RUNNER = {"cpu": 4000, "memory": 15990 * MIB}
# No values file requests here: Trino's come from query-sizes.yaml (its own test keeps the values file equal to
# `small`), and no root passes postgresql.yaml to anything.
NOT_IN_THE_TABLE = {"infra/helm/values/local/trino.yaml#coordinator", "infra/helm/values/local/postgresql.yaml#primary"}
FULL = {"preset": "full", "stages": {"dev": {"enabled": True}, "prod": {"enabled": True}}}


def _topology(provider: str, **spec: Any) -> DeploymentTopology:
    regions = {"aws": "eu-west-1", "scaleway": "fr-par", "ovhcloud": "GRA9"}
    region = {"region": regions[provider]} if provider in regions else {}
    document = {
        "apiVersion": "openlakeforge.io/v1beta1",
        "kind": "DeploymentProfile",
        "metadata": {"name": "t"},
        "spec": {
            "provider": {"type": provider, **region},
            "preset": "slim",
            "stages": {"dev": {"enabled": True}},
            **spec,
        },
    }
    return resolve_topology(validate_deployment_profile(document, source="t", distribution_root=ROOT))


def _project_profile(name: str) -> DeploymentTopology:
    return resolve_topology(load_deployment_profile(ROOT / name, distribution_root=ROOT))


def _cloud_verdict(topology: DeploymentTopology) -> Verdict:
    pool = node_pool(ROOT, topology)
    assert pool is not None
    return check_cloud(compute_capacity(ROOT, topology), topology, pool, disk_gb=None)


def test_the_table_holds_every_request_the_platform_sets() -> None:
    table = yaml.safe_load((ROOT / "release/service-requests.yaml").read_text())["workloads"]
    listed = {
        entry["source"]: (millicores(entry["cpu"]), entry["memory"]) for entry in table.values() if "source" in entry
    }
    declared = {
        source: (millicores(requests["cpu"]), requests["memory"])
        for source, requests in workload_requests(ROOT).items()
        if source not in NOT_IN_THE_TABLE
    }

    assert listed == declared
    code_server = table["dagster-code-server"]
    assert {key: code_server[key] for key in CODE_SERVER_REQUESTS} == CODE_SERVER_REQUESTS


def test_the_table_runs_one_perimeter_proxy_per_role_floor() -> None:
    table = yaml.safe_load((ROOT / "release/service-requests.yaml").read_text())["workloads"]
    roles = yaml.safe_load((ROOT / "release/identity-roles.yaml").read_text())
    floors = {roles["precedence"][-1]} | {
        [role for role in roles["precedence"] if role in by_role][-1] for by_role in roles["grants"].values()
    }

    assert table["oauth2-proxy"]["replicas"] == len(floors)


def test_a_slim_local_profile_totals_its_services_and_one_pipeline() -> None:
    capacity = compute_capacity(ROOT, _project_profile("openlakeforge.yaml"))

    assert (capacity.running.cpu, capacity.running.memory) == (2750, 6150 * MIB)
    assert (capacity.total.cpu, capacity.total.memory, capacity.total.volume) == (3500, 7686 * MIB, 31 * GIB)
    assert capacity.largest("memory").name == "trino"


def test_the_conformance_profile_fits_the_ci_runner_and_warns_about_what_it_cannot_run_at_once() -> None:
    capacity = compute_capacity(ROOT, _project_profile("openlakeforge.conformance.yaml"))

    verdict = check_local(capacity, **RUNNER)

    assert verdict.errors == ()
    assert len(verdict.warnings) == 2  # both stages' pipelines at once, and CPU


def test_local_refuses_memory_docker_lacks_with_both_numbers() -> None:
    capacity = compute_capacity(ROOT, _project_profile("openlakeforge.yaml"))

    verdict = check_local(capacity, cpu=8000, memory=4 * GIB)

    assert "request 7.5 GiB, and Docker has 4.0 GiB" in verdict.errors[0]
    assert "spec.preset" in verdict.errors[0]


@pytest.mark.parametrize(
    ("provider", "spec"),
    [(provider, spec) for provider in ("aws", "scaleway", "ovhcloud") for spec in ({}, FULL)],
)
def test_each_cloud_default_pool_holds_a_default_profile(provider: str, spec: dict[str, Any]) -> None:
    assert _cloud_verdict(_topology(provider, **spec)) == Verdict()


def test_a_large_trino_on_small_nodes_is_refused_with_the_numbers() -> None:
    nodes = {"nodes": {"type": "DEV1-XL", "count": 2}}
    errors = _cloud_verdict(_topology("scaleway", query={"size": "large"}, cluster=nodes)).errors

    assert errors == (
        "memory: the deployment requests 24.2 GiB, and the pool (2 x DEV1-XL) has 24.0 GiB. Change "
        "spec.cluster.nodes.type or .count, or lower spec.preset, spec.query.size, spec.jobs.size or the enabled "
        "stages (spec.stages).",
        "memory: trino on dev requests 20.0 GiB, and one DEV1-XL has 12.0 GiB. Change spec.cluster.nodes.type, or "
        "lower spec.query.size or spec.jobs.size.",
    )


def test_a_pool_the_profile_sizes_for_large_fits_and_warns_about_the_default_disk() -> None:
    topology = _topology(
        "scaleway",
        query={"size": "large"},
        jobs={"size": "large"},
        cluster={"nodes": {"type": "PRO2-M", "count": 4}},
    )

    verdict = _cloud_verdict(topology)

    assert verdict.errors == ()
    assert ["disk:" in warning for warning in verdict.warnings] == [True]


def test_aws_compares_with_the_largest_the_pool_may_grow_to() -> None:
    topology = _topology("aws", cluster={"nodes": {"type": "m7i.large", "min": 1, "max": 2}})

    assert node_pool(ROOT, topology).count == 2
    assert _cloud_verdict(topology).errors == ()


class _Provider:
    def __init__(self, host: tuple[int, int] | None) -> None:
        self.context = DeploymentContext.local(repo_root=ROOT)
        self.env: dict[str, str] = {}
        self.tools = SimpleNamespace(docker=SimpleNamespace(host_capacity=lambda env: host))
        self.calls: list[str] = []

    def foundation_up(self) -> None:
        self.calls.append("foundation_up")


def test_deploy_refuses_before_the_foundation_phase() -> None:
    provider = _Provider((8, 4 * GIB))

    with pytest.raises(DeploymentPreconditionError, match="the profile does not fit"):
        DeploymentEngine(provider).deploy(DeploymentPhase.FOUNDATION)  # type: ignore[arg-type]

    assert provider.calls == []


def test_deploy_goes_on_when_docker_info_cannot_be_read(capsys: pytest.CaptureFixture[str]) -> None:
    provider = _Provider(None)

    DeploymentEngine(provider).deploy(DeploymentPhase.FOUNDATION)  # type: ignore[arg-type]

    assert provider.calls == ["foundation_up"]
    assert "capacity not checked" in "".join(capsys.readouterr())


def test_profile_resolve_prints_the_totals_and_the_pool() -> None:
    runner = CliRunner()

    text = runner.invoke(profile_app, ["resolve", "--project", str(ROOT)])
    document = json.loads(runner.invoke(profile_app, ["resolve", "--project", str(ROOT), "--json"]).stdout)

    assert "requests: services cpu=2.75 CPU memory=6.0 GiB" in text.stdout
    assert "volumes=31.0 GiB" in text.stdout
    assert document["capacity"]["total"]["memory"] == 7686 * MIB
    assert document["capacity"]["pool"] is None
