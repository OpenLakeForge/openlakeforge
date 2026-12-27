import dataclasses
from pathlib import Path

import pytest
from conftest import e2e_cfg

from olf.infra import stage_run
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
    assert set(ENVIRONMENTS) == {"local", "azure", "aws", "scaleway", "ovhcloud", "onprem"}
    flags = {
        name: (
            s.kind_drills,
            s.network_policy,
            s.ingress,
            s.node_log_collector,
            s.local_stack,
            s.seaweedfs,
            s.ops_services,
        )
        for name, s in ENVIRONMENTS.items()
    }
    assert flags == {
        "local": (True, True, True, True, True, True, False),
        "onprem": (False, True, False, True, True, True, False),
        "azure": (False, False, False, False, False, True, False),
        "aws": (False, False, False, False, False, False, False),
        "scaleway": (False, True, False, True, False, False, True),
        "ovhcloud": (False, True, False, True, False, False, True),
    }
    assert [n for n, s in ENVIRONMENTS.items() if s.smoke_preflight] == ["aws"]


def test_a_contract_with_routes_runs_the_route_assertions(tmp_path: Path) -> None:
    contracts = {"shared": {"access": {"routes": {"shared/portal": {}}}}}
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
    contracts = {"shared": {"access": {"routes": {"shared/portal": {}}, "perimeter": {"enabled": enabled}}}}
    cfg = dataclasses.replace(e2e_cfg(tmp_path, env="aws"), provider_contracts=contracts)
    assert (PERIMETER_LABELS <= _labels(cfg)) is enabled


def test_network_assertions_follow_the_table_not_the_contract(tmp_path: Path) -> None:
    assert NETWORK_LABEL in _labels(e2e_cfg(tmp_path, env="local"))
    assert NETWORK_LABEL in _labels(e2e_cfg(tmp_path, env="scaleway"))
    assert NETWORK_LABEL not in _labels(e2e_cfg(tmp_path, env="aws"))


@pytest.mark.parametrize(
    ("env", "endpoint"),
    [("scaleway", "https://s3.fr-par.scw.cloud"), ("ovhcloud", "https://s3.gra.io.cloud.ovh.net")],
)
def test_cloud_ops_bucket_client_uses_the_contract_endpoint_not_aws(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str, endpoint: str
) -> None:
    import contextlib
    import dataclasses
    from collections.abc import Mapping

    from conftest import e2e_cfg

    from olf.infra.e2e import _artifacts

    cfg = dataclasses.replace(
        e2e_cfg(tmp_path, env=env),
        environ={"AWS_ENDPOINT_URL_S3": endpoint, "OPENLAKEFORGE_STORAGE_PROVIDER": env},
    )
    seen: list[tuple] = []

    @contextlib.contextmanager
    def direct(via: str, bucket: str, *, environ: Mapping[str, str]):
        seen.append((via, bucket, environ["AWS_ENDPOINT_URL_S3"]))
        yield "client"

    contracts = {"shared": {"ops_storage": {"bucket_name": "ops"}}}
    monkeypatch.setattr(_artifacts, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    monkeypatch.setattr(_artifacts, "artifact_storage_client", direct, raising=False)
    monkeypatch.setattr(_artifacts, "aws_stack_region", lambda _cfg: pytest.fail("AWS region read"))

    with _artifacts.ops_bucket_client(cfg) as (client, bucket):
        assert (client, bucket) == ("client", "ops")
    assert seen == [("direct", "ops", endpoint)]


def test_a_customer_store_ops_bucket_is_reached_at_its_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import contextlib

    from olf.infra.e2e import _artifacts

    storage = {"endpoint": "http://s3.customer.test:9000", "region": "us-east-1"}  # no s3_service_name
    ops = {"bucket_name": "ops", "credentials_secret_name": "external-s3-creds"}
    ops |= {"access_key_id_key": "AWS_ACCESS_KEY_ID", "secret_access_key_key": "AWS_SECRET_ACCESS_KEY"}
    contracts = {"shared": {"ops_storage": ops}, "stages": {"dev": {"storage": storage}}}
    seen: list[tuple[str, str | None]] = []

    @contextlib.contextmanager
    def reached(bucket: str, *, endpoint: str, service: str | None, **_):
        seen.append((endpoint, service))
        yield "client"

    monkeypatch.setattr(_artifacts, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    monkeypatch.setattr(_artifacts, "ops_store_client", reached)

    with _artifacts.ops_bucket_client(e2e_cfg(tmp_path, env="onprem")) as (client, bucket):
        assert (client, bucket) == ("client", "ops")
    assert seen == [("http://s3.customer.test:9000", None)]


def test_the_provider_contract_is_read_only_when_the_configuration_holds_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reads: list[str] = []
    monkeypatch.setattr(
        stage_run.contract_state, "load_provider_contracts", lambda root, **_: reads.append(root) or {"read": True}
    )
    cfg = e2e_cfg(tmp_path, env="local")

    held = dataclasses.replace(cfg, provider_contracts={"held": True})
    assert stage_run.load_provider_contracts_or_raise(held) == {"held": True}
    assert not reads

    assert stage_run.load_provider_contracts_or_raise(cfg) == {"read": True}
    assert reads == [str(cfg.contract_terraform_dir)]
