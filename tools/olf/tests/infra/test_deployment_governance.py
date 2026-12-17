"""The platform phase bootstraps Polaris and OpenMetadata from the applied provider contract."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import CONFORMANCE_PROFILE

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import StageName
from olf.common.provider_contracts import ProviderContracts, parse_provider_contracts
from olf.infra.commands._shared import deployment_context_for_profile
from olf.infra.commands.openmetadata import bootstrap_from_contract
from olf.infra.deployment.engine import DeploymentEngine, DeploymentPhase
from olf.infra.openmetadata import _platform, _replication
from olf.infra.openmetadata._catalog_seed import CatalogSeed
from olf.infra.openmetadata._stage_services import StageServices
from olf.infra.polaris import PolarisError

# Captured from the local root applied with openlakeforge.conformance.yaml: DEV and PROD, both
# governed and with analytics, Trino on TLS.
_CONTRACT = json.loads((Path(__file__).parents[1] / "fixtures" / "conformance-provider-contracts.json").read_text())


class _Provider:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.context = deployment_context_for_profile(str(CONFORMANCE_PROFILE), stage=StageName.DEV.value)
        self.env = self.context.command_env()

    def platform_up(self) -> None:
        self.calls.append("platform_up")


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The applied contract and the cluster edges; records what the bootstrap was given."""
    seen: dict[str, Any] = {"configmap": {"config.json": "{}"}}

    @contextmanager
    def port_forward(service: str, remote_port: int, namespace: str, **_: Any) -> Iterator[int]:
        seen["forwarded"] = (service, remote_port, namespace)
        yield 18585

    def run_bootstrap(route: Any, namespace: str, **kwargs: Any) -> None:
        seen["calls"].append("bootstrap")
        seen["bootstrap"] = {"url": route.url, "namespace": namespace, **kwargs}

    def replicate(shared: str, governed: Any, revoked: Any, **_: Any) -> None:
        seen["calls"].append("replicate")
        seen["replicated"] = (shared, tuple(governed), tuple(revoked))

    def retire(namespace: str, stage_namespaces: Any, *, reach: Any, **kwargs: Any) -> None:
        seen["calls"].append("retire")
        reached = None
        if reach is not None:
            with reach() as route:
                reached = route.url
        seen["retired"] = (namespace, tuple(stage_namespaces), reached)

    def revoke_crawl(shared: str, revoked: Any, *, ungoverned_stages: Any, **_: Any) -> None:
        seen["crawl_revoked"] = (shared, tuple(revoked), tuple(ungoverned_stages))

    def bootstrap_polaris(contracts: ProviderContracts, *, environ: Any, trino_timeout: str) -> None:
        seen["calls"].append("polaris")
        seen["polaris"] = (sorted(contracts.stages), environ["KUBECONFIG"])
        seen["trino_timeout"] = trino_timeout

    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_a, **_k: _CONTRACT)
    monkeypatch.setattr("olf.infra.k8s.configmap_data", lambda *_a, **_k: seen["configmap"])
    monkeypatch.setattr("olf.infra.k8s.port_forward", port_forward)
    monkeypatch.setattr(_platform, "run_bootstrap", run_bootstrap)
    monkeypatch.setattr(_platform, "retire_governance", retire)
    monkeypatch.setattr("olf.infra.k8s.resource_exists", lambda *_a, **_k: seen.get("openmetadata_service", False))
    monkeypatch.setattr(_replication, "replicate_ingestion_bot", replicate)
    monkeypatch.setattr(_replication, "revoke_trino_crawl", revoke_crawl)
    monkeypatch.setattr("olf.infra.polaris_bootstrap.bootstrap_from_contract", bootstrap_polaris)
    return seen


def test_the_platform_phase_bootstraps_openmetadata_after_the_apply_from_the_contract(cluster: dict) -> None:
    cluster["calls"] = []
    provider = _Provider(cluster["calls"])

    DeploymentEngine(provider).deploy(DeploymentPhase.PLATFORM)

    assert cluster["calls"] == ["platform_up", "polaris", "bootstrap", "replicate"]
    assert cluster["polaris"] == ([StageName.DEV, StageName.PROD], provider.env["KUBECONFIG"])
    assert cluster["replicated"] == ("olf-system", ("olf-dev", "olf-prod"), ())
    assert cluster["forwarded"] == ("openmetadata", 8585, "olf-system")
    given = cluster["bootstrap"]
    assert (given["url"], given["namespace"]) == ("http://127.0.0.1:18585", "olf-system")
    assert (given["email"], given["sso"]) == ("admin@open-metadata.org", True)
    assert given["seed"] == CatalogSeed(
        service="polaris",
        display_name="Lakehouse catalogs (Trino)",
        # Each stage's own coordinator, DEV (the canonical stage) first.
        trino_namespaces=("trino://trino.olf-dev:8080", "trino://trino.olf-prod:8080"),
        pipeline_service="dagster_dev",
        databases=("lakehouse_dev", "lakehouse_prod"),
        catalog_uri=_parsed().stages[StageName.DEV].catalog["rest_uri"],
    )
    assert given["stages"] == (
        StageServices("dev", "http://dagster-dagster-webserver.olf-dev:80", "http://superset.olf-dev:8088", "olf-dev"),
        StageServices(
            "prod", "http://dagster-dagster-webserver.olf-prod:80", "http://superset.olf-prod:8088", "olf-prod"
        ),
    )
    assert given["environ"]["KUBECONFIG"] == provider.env["KUBECONFIG"]


@pytest.mark.parametrize(("has_foundation", "timeout"), [(True, "300s"), (False, "600s")])
def test_the_trino_wait_after_the_polaris_bootstrap_is_longer_without_a_foundation(
    cluster: dict, monkeypatch: pytest.MonkeyPatch, has_foundation: bool, timeout: str
) -> None:
    cluster["calls"] = []
    provider = _Provider(cluster["calls"])
    monkeypatch.setattr(type(provider.context), "has_foundation", has_foundation)

    DeploymentEngine(provider).deploy(DeploymentPhase.PLATFORM)

    assert cluster["trino_timeout"] == timeout


def test_basic_login_is_kept_without_the_published_sso_configuration(cluster: dict) -> None:
    cluster.update(calls=[], configmap=None)

    DeploymentEngine(_Provider(cluster["calls"])).deploy(DeploymentPhase.PLATFORM)

    assert cluster["bootstrap"]["sso"] is False


def _parsed() -> ProviderContracts:
    topology = deployment_context_for_profile(str(CONFORMANCE_PROFILE), stage=StageName.DEV.value).topology
    return parse_provider_contracts(_CONTRACT, topology)


def _with(contracts: ProviderContracts, **changes: dict[str, Any]) -> ProviderContracts:
    stages = {name: replace(stage, **changes.get(name.value, {})) for name, stage in contracts.stages.items()}
    return replace(contracts, stages=stages)


def test_a_stage_without_governance_is_left_out_and_the_next_one_is_canonical() -> None:
    contracts = _with(_parsed(), dev={"governance": None}, prod={"reporting": None})

    inputs = _platform.bootstrap_inputs(contracts)

    assert inputs is not None
    seed, stages = inputs
    assert (seed.pipeline_service, seed.databases) == ("dagster_prod", ("lakehouse_prod",))
    assert stages == (StageServices("prod", "http://dagster-dagster-webserver.olf-prod:80"),)


def test_nothing_is_bootstrapped_when_no_stage_is_governed_but_the_crawl_and_credentials_are_revoked(
    cluster: dict,
) -> None:
    cluster["calls"] = []
    contracts = _with(_parsed(), dev={"governance": None}, prod={"governance": None})

    bootstrap_from_contract(contracts, environ={"OPENLAKEFORGE_SHARED_NAMESPACE": "olf-system"})

    # The apply removed OpenMetadata: its Service is gone, so nothing is forwarded and the Secrets go alone.
    assert cluster["calls"] == ["retire"] and "forwarded" not in cluster
    assert cluster["retired"] == ("olf-system", ("olf-dev", "olf-prod"), None)
    # The `openmetadata` Polaris principal outlives the last governed stage, so its copies must not.
    assert cluster["crawl_revoked"] == ("olf-system", ("olf-dev", "olf-prod"), ("dev", "uat", "prod"))


def test_with_no_stage_governed_an_openmetadata_still_serving_is_reached_to_retire_the_bots(cluster: dict) -> None:
    cluster.update(calls=[], openmetadata_service=True)
    contracts = _with(_parsed(), dev={"governance": None}, prod={"governance": None})

    bootstrap_from_contract(contracts, environ={"OPENLAKEFORGE_SHARED_NAMESPACE": "olf-system"})

    assert cluster["calls"] == ["retire"]
    assert cluster["retired"] == ("olf-system", ("olf-dev", "olf-prod"), "http://127.0.0.1:18585")
    assert cluster["forwarded"] == ("openmetadata", 8585, "olf-system")


def test_a_stage_that_keeps_governance_is_bootstrapped_and_nothing_is_retired(cluster: dict) -> None:
    cluster["calls"] = []
    contracts = _with(_parsed(), prod={"governance": None})

    bootstrap_from_contract(contracts, environ={"OPENLAKEFORGE_SHARED_NAMESPACE": "olf-system"})

    assert cluster["calls"] == ["bootstrap", "replicate"]
    assert [stage.stage for stage in cluster["bootstrap"]["stages"]] == ["dev"]
    assert cluster["replicated"] == ("olf-system", ("olf-dev",), ("olf-prod",))


def test_the_platform_phase_fails_when_the_apply_left_no_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_a, **_k: None)
    calls: list[str] = []

    with pytest.raises(DeploymentPreconditionError, match="provider contracts are unavailable"):
        DeploymentEngine(_Provider(calls)).deploy(DeploymentPhase.PLATFORM)

    assert calls == ["platform_up"]


def test_a_failed_polaris_bootstrap_stops_the_platform_phase_before_openmetadata(
    cluster: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster["calls"] = []

    def refuse(*_a: Any, **_k: Any) -> None:
        raise PolarisError("Polaris principal 'trino-dev' exists but credential Secret 'polaris-dev-trino-creds' ...")

    monkeypatch.setattr("olf.infra.polaris_bootstrap.bootstrap_from_contract", refuse)

    with pytest.raises(DeploymentPreconditionError, match="Polaris bootstrap: Polaris principal 'trino-dev'"):
        DeploymentEngine(_Provider(cluster["calls"])).deploy(DeploymentPhase.PLATFORM)

    assert cluster["calls"] == ["platform_up"]


def test_every_governed_stage_trino_is_mapped_canonical_first() -> None:
    seed, _ = _platform.bootstrap_inputs(_parsed())  # type: ignore[misc]

    # One coordinator per stage: each is mapped, and the canonical stage's comes first.
    assert seed.trino_namespaces == ("trino://trino.olf-dev:8080", "trino://trino.olf-prod:8080")


def test_a_coordinator_two_stages_share_is_mapped_once() -> None:
    # AWS and Azure still serve every stage from one coordinator: both stages name the same endpoint.
    contracts = _parsed()
    dev_query = contracts.stages[StageName.DEV].query
    shared = _with(
        contracts, prod={"query": {**contracts.stages[StageName.PROD].query, "endpoint": dev_query["endpoint"]}}
    )

    seed, _ = _platform.bootstrap_inputs(shared)  # type: ignore[misc]

    assert seed.trino_namespaces == ("trino://trino.olf-dev:8080",)
