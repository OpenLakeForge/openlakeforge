"""olf's Polaris bootstrap: catalogs, principal credentials, grants and people's roles."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from _polaris_fake import ASSIGNED, ROOT, STAGES, STS, Cluster, FakePolaris, conformance_plan, serve
from conftest import CONFORMANCE_PROFILE

from olf.common.profile import StageName
from olf.common.provider_contracts import ProviderContracts, parse_provider_contracts
from olf.common.tooling.kubectl import Kubectl
from olf.infra import k8s
from olf.infra.commands._shared import deployment_context_for_profile
from olf.infra.polaris import PolarisClient, PolarisConfig, PolarisError
from olf.infra.polaris_bootstrap import (
    DROP_WITH_PURGE,
    NAMESPACE_CUSTOM_LOCATION,
    SEAWEEDFS_VENDING_ROLE,
    BootstrapPlan,
    CatalogSts,
    Credential,
    PersonAccess,
    StageCatalog,
    bootstrap_from_contract,
    bootstrap_plan,
    ensure_catalog,
    ensure_credential,
    run_bootstrap,
)

_ENVIRON = {"KUBE_CONTEXT": "kind-test"}
_SHARED = Credential("trino-dev", "polaris-dev-trino-creds", "TRINO_ID", "TRINO_SECRET", "olf-system")
# Stage namespaces are deleted by `--allow-stage-removal` and recreated empty.
_STAGE = Credential("olf-dev-processing", "polaris-dev-processing-creds", "ID", "SECRET", "olf-dev", recreatable=True)
_DEV = StageCatalog(
    "dev",
    "lakehouse_dev",
    "lakehouse-dev-bronze",
    "lakehouse-dev-silver",
    "lakehouse-dev-gold",
    _STAGE,
    _STAGE,
    _STAGE,
)


@pytest.fixture
def polaris() -> Iterator[tuple[FakePolaris, PolarisClient]]:
    fake = FakePolaris()
    with serve(fake) as url:
        client = PolarisClient(PolarisConfig(url, "", *ROOT))
        client.login()
        yield fake, client


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Cluster:
    cluster = Cluster(tmp_path / "cluster.json")
    resolver = Mock()
    resolver.resolve.return_value = tmp_path / "kubectl"
    monkeypatch.setattr(k8s, "ProcessRunner", lambda: cluster)
    monkeypatch.setattr(k8s, "_kubectl_executable", lambda *_a: "kubectl")
    monkeypatch.setattr(k8s.Toolkit, "default", lambda **_k: SimpleNamespace(kubectl=Kubectl(cluster, resolver)))
    return cluster


def _ensure(client: PolarisClient, credential: Credential = _SHARED) -> None:
    ensure_credential(client, credential, environ=_ENVIRON)


def _current(credential: Credential) -> dict[str, dict[str, str]]:
    key = f"secret/{credential.namespace}/{credential.secret}"
    return {
        key: {
            credential.client_id_key: f"id of {credential.principal}",
            credential.client_secret_key: f"secret of {credential.principal}",
        }
    }


@pytest.mark.parametrize("sts", [CatalogSts(**STS), None], ids=["sts", "static-keys"])
def test_a_new_stage_catalog_is_confined_to_its_buckets_and_allows_drop_with_purge(
    polaris: tuple[FakePolaris, PolarisClient], sts: CatalogSts | None
) -> None:
    fake, client = polaris

    ensure_catalog(client, _DEV, sts)

    storage: dict[str, Any] = {
        "storageType": "S3",
        "allowedLocations": [f"s3://lakehouse-dev-{layer}/" for layer in ("bronze", "silver", "gold")],
        "pathStyleAccess": True,
    }
    if sts:
        storage |= {
            "roleArn": sts.role_arn,
            "region": sts.region,
            "endpoint": sts.endpoint,
            "stsEndpoint": sts.sts_endpoint,
            "stsUnavailable": False,
        }
    else:
        storage["stsUnavailable"] = True
    assert fake.state()["catalogs"] == {
        "lakehouse_dev": {
            "name": "lakehouse_dev",
            "type": "INTERNAL",
            "properties": {
                "default-base-location": "s3://lakehouse-dev-silver/",
                DROP_WITH_PURGE: "true",
                NAMESPACE_CUSTOM_LOCATION: "true",
            },
            "storageConfigInfo": storage,
        }
    }


def test_an_existing_catalog_gains_the_required_properties_and_keeps_its_other_properties(
    polaris: tuple[FakePolaris, PolarisClient],
) -> None:
    fake, client = polaris
    before = {"default-base-location": "s3://lakehouse-dev-silver/", "operator-set": "kept"}
    fake.catalogs["lakehouse_dev"] = {
        "name": "lakehouse_dev",
        "properties": dict(before),
        "storageConfigInfo": {"storageType": "S3", "stsUnavailable": True},
        "entityVersion": 3,
    }

    ensure_catalog(client, _DEV, None)

    assert fake.catalogs["lakehouse_dev"]["properties"] == {
        **before,
        DROP_WITH_PURGE: "true",
        NAMESPACE_CUSTOM_LOCATION: "true",
    }


@pytest.mark.parametrize(
    ("existing", "sts", "message"),
    [
        ({"stsUnavailable": True}, CatalogSts(**STS), "is keyed but the contract asks for vended"),
        (
            {"stsUnavailable": False, "roleArn": STS["role_arn"], "stsEndpoint": STS["sts_endpoint"]},
            None,
            "vends credentials but the contract asks for keyed",
        ),
    ],
    ids=["keyed-to-vended", "vended-to-keyed"],
)
def test_an_adopted_catalog_in_the_other_storage_mode_stops_the_bootstrap(
    polaris: tuple[FakePolaris, PolarisClient], existing: dict[str, Any], sts: CatalogSts | None, message: str
) -> None:
    fake, client = polaris
    fake.catalogs["lakehouse_dev"] = {
        "name": "lakehouse_dev",
        "properties": {},
        "storageConfigInfo": {"storageType": "S3", **existing},
        "entityVersion": 3,
    }

    with pytest.raises(PolarisError, match=message) as raised:
        run_bootstrap(client, conformance_plan(sts=sts is not None), environ=_ENVIRON)

    assert "olf infra destroy" in str(raised.value)
    assert fake.writes == ["POST /api/management/v1/catalogs"]  # the 409, and nothing after it


def test_an_adopted_keyed_catalog_with_a_placeholder_role_arn_stays_keyed(
    polaris: tuple[FakePolaris, PolarisClient],
) -> None:
    # Polaris calls no STS when stsUnavailable is true, so a role ARN an operator set does not make it vend.
    fake, client = polaris
    fake.catalogs["lakehouse_dev"] = {
        "name": "lakehouse_dev",
        "properties": {},
        "storageConfigInfo": {"storageType": "S3", "stsUnavailable": True, "roleArn": STS["role_arn"]},
        "entityVersion": 3,
    }

    ensure_catalog(client, _DEV, None)

    assert fake.catalogs["lakehouse_dev"]["properties"][DROP_WITH_PURGE] == "true"


def test_a_catalog_from_before_polaris_1_8_gains_namespace_custom_locations(
    polaris: tuple[FakePolaris, PolarisClient],
) -> None:
    # A catalog an earlier olf created holds drop-with-purge only; on Polaris 1.8 its Gold namespaces would be
    # refused, because they live in the Gold bucket and the default base location is the Silver bucket.
    fake, client = polaris
    before = {"default-base-location": "s3://lakehouse-dev-silver/", DROP_WITH_PURGE: "true"}
    fake.catalogs["lakehouse_dev"] = {
        "name": "lakehouse_dev",
        "properties": dict(before),
        "storageConfigInfo": {"storageType": "S3", "stsUnavailable": True},
        "entityVersion": 5,
    }

    ensure_catalog(client, _DEV, None)

    assert fake.catalogs["lakehouse_dev"]["properties"] == {**before, NAMESPACE_CUSTOM_LOCATION: "true"}


def test_a_catalog_with_the_required_properties_is_not_updated(polaris: tuple[FakePolaris, PolarisClient]) -> None:
    fake, client = polaris
    ensure_catalog(client, _DEV, None)
    fake.writes.clear()

    ensure_catalog(client, _DEV, None)

    assert fake.writes == ["POST /api/management/v1/catalogs"]  # answered 409


def test_a_new_principal_gets_its_secret_and_no_marker_is_left(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris

    _ensure(client)

    assert cluster.state(fake) == _current(_SHARED)


def test_a_rerun_rotates_nothing_and_writes_nothing(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    _ensure(client)
    before, issued = cluster.load(), fake.issued
    fake.writes.clear()
    cluster.argv.clear()

    _ensure(client)

    assert (cluster.load(), fake.issued, fake.writes) == (before, issued, [])
    assert {argv[0] for argv in cluster.argv} == {"get"}


def test_a_pending_marker_rotates_the_principal_its_secret_was_lost_for(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    _ensure(client)
    # The window the marker exists for: Polaris created the principal, Kubernetes kept an older Secret.
    cluster.put("configmap", "olf-system", "polaris-dev-trino-creds-bootstrap-pending", {"principal": "trino-dev"})
    cluster.put("secret", "olf-system", "polaris-dev-trino-creds", {"TRINO_ID": "old", "TRINO_SECRET": "old"})

    _ensure(client)

    assert cluster.state(fake) == _current(_SHARED)


def test_a_re_enabled_stage_namespace_gets_fresh_credentials(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    fake, client = polaris
    _ensure(client, _STAGE)
    cluster.save({})  # the namespace was deleted; the principal survives in the metastore

    _ensure(client, _STAGE)

    assert cluster.state(fake) == _current(_STAGE)
    assert "Polaris principal 'olf-dev-processing' exists but 'olf-dev' has no Secret" in capsys.readouterr().err


def test_a_shared_secret_deleted_by_hand_fails_without_rotating_the_client_using_it(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    _ensure(client)
    issued = fake.issued
    cluster.save({})

    with pytest.raises(PolarisError, match="'trino-dev' exists but credential Secret 'polaris-dev-trino-creds'"):
        _ensure(client)

    assert fake.issued == issued


def test_a_credential_polaris_did_not_return_fails_and_keeps_the_marker(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, client = polaris
    monkeypatch.setattr(fake, "_issue", lambda name: {"principal": {"name": name}})

    with pytest.raises(PolarisError, match="no client credentials for principal 'trino-dev'"):
        _ensure(client)

    assert cluster.load() == {
        "configmap/olf-system/polaris-dev-trino-creds-bootstrap-pending": {"principal": "trino-dev"}
    }


def test_the_rerun_after_a_lost_credential_rotates_it(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    fake.principals["trino-dev"] = {}
    cluster.put("configmap", "olf-system", "polaris-dev-trino-creds-bootstrap-pending", {"principal": "trino-dev"})

    _ensure(client)

    assert cluster.state(fake) == _current(_SHARED)


def test_no_credential_reaches_argv_or_output(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    fake, client = polaris
    _ensure(client)
    cluster.put("configmap", "olf-system", "polaris-dev-trino-creds-bootstrap-pending", {"principal": "trino-dev"})
    _ensure(client)

    output = capsys.readouterr()
    exposed = output.out + output.err + json.dumps(cluster.argv)
    assert fake.principals["trino-dev"]["clientSecret"] not in exposed
    assert ROOT[1] not in exposed
    assert "Stored the credentials of Polaris principal 'trino-dev' in 'olf-system'." in output.out


def test_an_unexpected_polaris_answer_fails(
    polaris: tuple[FakePolaris, PolarisClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, client = polaris
    monkeypatch.setattr(fake, "handle", lambda *_a: (503, {}))

    with pytest.raises(PolarisError, match="HTTP 503") as raised:
        ensure_catalog(client, _DEV, None)

    assert raised.value.status == 503


def _bootstrap(client: PolarisClient, plan: BootstrapPlan | None = None) -> None:
    run_bootstrap(client, plan or conformance_plan(), environ=_ENVIRON)


def _secret(namespace: str, name: str, keys: str, principal: str) -> dict[str, dict[str, str]]:
    return _current(Credential(principal, name, f"{keys}_CLIENT_ID", f"{keys}_CLIENT_SECRET", namespace))


def test_a_fresh_stack_gets_every_principal_role_grant_and_secret(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris

    _bootstrap(client)

    state = fake.state()
    assert sorted(state["catalogs"]) == ["lakehouse_dev", "lakehouse_prod"]
    assert state["principals"] == {
        **{f"olf-{s}-processing": [f"processing-{s}"] for s in STAGES},
        **{f"deployer-{s}": [f"namespace-admin-{s}"] for s in STAGES},
        "openmetadata": ["data-reader"],
        "github": sorted(ASSIGNED),
        **{f"trino-catalog-{s}": [] for s in STAGES},
    }
    assert state["catalog_roles"]["lakehouse_dev"] == {
        "catalog-processing": ["CATALOG_MANAGE_CONTENT"],
        "catalog-reader-dev": [
            "NAMESPACE_READ_PROPERTIES",
            "TABLE_READ_DATA",
            "TABLE_READ_PROPERTIES",
            "VIEW_READ_PROPERTIES",
        ],
        "catalog-namespace-admin": ["CATALOG_MANAGE_ACCESS", "CATALOG_MANAGE_METADATA"],
        "olf-write": ["CATALOG_MANAGE_CONTENT"],
        "olf-read": ["NAMESPACE_READ_PROPERTIES", "TABLE_READ_DATA", "VIEW_READ_PROPERTIES"],
        "olf-gold-read": ["NAMESPACE_LIST"],
    }
    assert state["principal_roles"] == {
        "processing-dev": {"lakehouse_dev": ["catalog-processing"]},
        "processing-prod": {"lakehouse_prod": ["catalog-processing"]},
        "data-reader": {"lakehouse_dev": ["catalog-reader-dev"], "lakehouse_prod": ["catalog-reader-prod"]},
        "namespace-admin-dev": {"lakehouse_dev": ["catalog-namespace-admin"]},
        "namespace-admin-prod": {"lakehouse_prod": ["catalog-namespace-admin"]},
        **{role: {catalog: [name] for catalog, name in catalogs.items()} for role, catalogs in ASSIGNED.items()},
    }
    expected: dict[str, dict[str, str]] = {}
    for s in STAGES:
        expected |= _secret(f"olf-{s}", f"polaris-{s}-processing-creds", "POLARIS_PROCESSING", f"olf-{s}-processing")
        expected |= _secret(f"olf-{s}", f"polaris-{s}-deployer-creds", "POLARIS_DEPLOYER", f"deployer-{s}")
        # Beside the stage's own Trino, which reads it.
        expected |= _secret(f"olf-{s}", f"polaris-{s}-trino-catalog-creds", "POLARIS", f"trino-catalog-{s}")
    expected |= _secret("olf-system", "polaris-om-creds", "POLARIS_OM", "openmetadata")
    assert cluster.state(fake) == expected


def test_a_rerun_of_the_whole_bootstrap_changes_nothing(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    _bootstrap(client)
    before, issued = (fake.state(), cluster.state(fake)), fake.issued
    fake.writes.clear()
    cluster.argv.clear()

    _bootstrap(client)

    assert (fake.state(), cluster.state(fake), fake.issued) == (*before, issued)
    # Only creates Polaris answers with 409, and the removal of what earlier deployments left (each answers 404).
    assert all(w.startswith(("POST", "DELETE")) for w in fake.writes)
    assert [argv for argv in cluster.argv if argv[0] in {"create", "apply"}] == []
    assert {argv[2] for argv in cluster.argv if argv[0] == "delete"} == {
        "polaris-dbt-creds",
        *(f"polaris-{s}-{kind}-creds" for s in STAGES for kind in ("trino", "floe", "trino-people")),
    }


def test_openmetadata_holds_no_write_privilege_and_a_converged_stack_loses_the_old_one(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    _bootstrap(client)
    for catalog in ("lakehouse_dev", "lakehouse_prod"):
        fake.catalog_roles[catalog][f"catalog-reader-{catalog.removeprefix('lakehouse_')}"].append(
            "CATALOG_MANAGE_CONTENT"
        )

    _bootstrap(client)

    for catalog, roles in fake.state()["catalog_roles"].items():
        assert roles[f"catalog-reader-{catalog.removeprefix('lakehouse_')}"] == [
            "NAMESPACE_READ_PROPERTIES",
            "TABLE_READ_DATA",
            "TABLE_READ_PROPERTIES",
            "VIEW_READ_PROPERTIES",
        ]


def test_the_legacy_dbt_principal_and_its_secret_are_removed(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    fake.principals["dbt"] = {"roles": []}
    cluster.put("secret", "olf-system", "polaris-dbt-creds", {"POLARIS_DBT_CLIENT_ID": "x"})

    _bootstrap(client)

    assert "dbt" not in fake.principals
    assert "secret/olf-system/polaris-dbt-creds" not in cluster.load()


def test_the_trino_and_floe_principals_of_an_earlier_deployment_give_way_to_processing(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    for stage in conformance_plan().stages:
        for old in stage.legacy:
            fake.principals[old.principal] = {"roles": []}
            cluster.put("secret", old.namespace, old.secret, {"x": "y"})
    _bootstrap(client)
    fake.principal_roles["data-engineer-dev"] = {}
    fake.catalog_roles["lakehouse_dev"]["catalog-writer"] = ["CATALOG_MANAGE_CONTENT"]

    _bootstrap(client)

    state = fake.state()
    assert not {"trino-dev", "floe-dev", "trino-prod", "floe-prod"} & set(state["principals"])
    assert "data-engineer-dev" not in state["principal_roles"]
    assert "catalog-writer" not in state["catalog_roles"]["lakehouse_dev"]
    assert not [key for key in cluster.load() if key.endswith(("-trino-creds", "-floe-creds"))]


def test_a_stage_removal_revokes_the_principals_of_the_stage_that_left(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    _bootstrap(client)
    full = conformance_plan()
    left = replace(full, stages=full.stages[:1], person_access=None)
    gone = {"olf-prod-processing", "deployer-prod", "trino-catalog-prod"}

    run_bootstrap(client, left, environ=_ENVIRON)

    assert not gone & set(fake.principals)
    assert {"olf-dev-processing", "deployer-dev", "openmetadata"} <= set(fake.principals)


def test_a_failing_bootstrap_still_revokes_a_removed_stage_and_narrowed_person_access(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    _bootstrap(client)
    full = conformance_plan()
    narrowed = PersonAccess("github", {**ASSIGNED, "olf-data-engineer": {"lakehouse_dev": "olf-read"}})
    left = replace(full, stages=full.stages[:1], person_access=narrowed)
    # An earlier step fails: DEV's catalog is keyed, and the contract now asks for vended storage.
    fake.catalogs["lakehouse_dev"]["storageConfigInfo"] = {"storageType": "S3", "stsUnavailable": True}

    with pytest.raises(PolarisError, match="is keyed but the contract asks for vended"):
        run_bootstrap(client, left, environ=_ENVIRON)

    assert not {"olf-prod-processing", "deployer-prod", "trino-catalog-prod"} & set(fake.principals)
    assert fake.principal_roles["olf-data-engineer"]["lakehouse_dev"] == []


def test_without_people_the_deployer_keeps_its_narrower_privilege(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris

    _bootstrap(client, conformance_plan(person_access=False))

    assert fake.state()["catalog_roles"]["lakehouse_dev"]["catalog-namespace-admin"] == ["CATALOG_MANAGE_METADATA"]
    assert "github" not in fake.principals
    assert not any(name.startswith("olf-") for name in fake.principal_roles)


def test_a_narrowed_data_access_row_loses_the_grant_it_no_longer_names(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    plan = conformance_plan()
    assert plan.person_access is not None
    wider = {**ASSIGNED, "olf-analyst": {"lakehouse_dev": "olf-read", "lakehouse_prod": "olf-read"}}
    _bootstrap(client, replace(plan, person_access=PersonAccess("github", wider)))
    fake.principal_roles["olf-signed-in"]["lakehouse_dev"] = ["olf-write"]

    _bootstrap(client, plan)

    gold = ["olf-gold-read"]
    assert fake.state()["principal_roles"]["olf-analyst"] == {"lakehouse_dev": gold, "lakehouse_prod": gold}
    assert fake.state()["principal_roles"]["olf-signed-in"] == {}


# Captured from the local root applied with openlakeforge.conformance.yaml: DEV and PROD, GitHub sign-in.
_CONTRACT = json.loads((Path(__file__).parents[1] / "fixtures" / "conformance-provider-contracts.json").read_text())
_GLUE = {"catalog_provider": "aws-glue", "catalog_name": "lakehouse"}


def _contracts(**stage_changes: dict[str, Any]) -> ProviderContracts:
    topology = deployment_context_for_profile(str(CONFORMANCE_PROFILE), stage=StageName.DEV.value).topology
    contracts = parse_provider_contracts(_CONTRACT, topology)
    stages = {name: replace(stage, **stage_changes.get(name.value, {})) for name, stage in contracts.stages.items()}
    return replace(contracts, stages=stages)


def test_the_plan_from_the_contract_names_every_stage_principal_and_secret() -> None:
    # conformance_plan() holds the catalogs, principals and Secrets the local root's DEV and PROD stages use.
    assert bootstrap_plan(_contracts()) == conformance_plan()


def test_a_store_names_the_role_polaris_assumes_in_its_contract() -> None:
    base = _contracts()
    storage = {**base.stages[StageName.DEV].storage, "sts_role_arn": "arn:aws:iam::000000000000:role/vending"}

    named = bootstrap_plan(_contracts(dev={"storage": storage}))
    default = bootstrap_plan(base)

    assert named is not None and default is not None
    named_dev, default_dev = named.stages[0], default.stages[0]
    assert named_dev.sts is not None and default_dev.sts is not None
    assert named_dev.sts.role_arn == "arn:aws:iam::000000000000:role/vending"
    assert default_dev.sts.role_arn == SEAWEEDFS_VENDING_ROLE


def test_each_stage_carries_the_sts_settings_of_its_own_storage() -> None:
    # PROD's store has its own STS endpoint and role; DEV's settings must not be applied to PROD's catalog.
    base = _contracts()
    dev, prod = base.stages[StageName.DEV].storage, base.stages[StageName.PROD].storage
    prod_storage = {
        **prod,
        "sts_endpoint": "http://other-store.olf-prod:8333",
        "sts_role_arn": "arn:aws:iam::000000000000:role/prod-vending",
    }

    plan = bootstrap_plan(_contracts(prod={"storage": prod_storage}))

    assert plan is not None
    by_stage = {stage.stage: stage.sts for stage in plan.stages}
    assert by_stage["dev"] == CatalogSts(SEAWEEDFS_VENDING_ROLE, dev["region"], dev["endpoint"], dev["sts_endpoint"])
    assert by_stage["prod"] == CatalogSts(
        "arn:aws:iam::000000000000:role/prod-vending",
        prod["region"],
        prod["endpoint"],
        "http://other-store.olf-prod:8333",
    )


def test_a_stage_without_sts_is_keyed_while_a_stage_with_it_still_vends() -> None:
    base = _contracts()
    keyed = {k: v for k, v in base.stages[StageName.PROD].storage.items() if k != "sts_endpoint"}

    plan = bootstrap_plan(_contracts(prod={"storage": keyed}))

    assert plan is not None
    assert {stage.stage: stage.sts is None for stage in plan.stages} == {"dev": False, "prod": True}


def test_a_keyed_stage_gets_a_catalog_that_vends_nothing_beside_a_vending_one(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    plan = conformance_plan()
    keyed = replace(plan.stages[1], sts=None)

    _bootstrap(client, replace(plan, stages=(plan.stages[0], keyed)))

    storage = {name: catalog["storageConfigInfo"] for name, catalog in fake.state()["catalogs"].items()}
    assert storage["lakehouse_dev"]["stsUnavailable"] is False
    assert storage["lakehouse_dev"]["roleArn"] == STS["role_arn"]
    assert storage["lakehouse_prod"]["stsUnavailable"] is True
    assert "roleArn" not in storage["lakehouse_prod"]


def test_a_stage_coordinators_credentials_are_written_beside_it() -> None:
    base = _contracts()

    def own(stage: str) -> dict[str, Any]:
        query = {**base.stages[StageName(stage)].query, "endpoint": f"http://trino.olf-{stage}:8080"}
        return {"query": query}

    plan = bootstrap_plan(_contracts(dev=own("dev"), prod=own("prod")))

    assert plan is not None and plan.person_access is not None
    assert {stage.stage: stage.processing.namespace for stage in plan.stages} == {"dev": "olf-dev", "prod": "olf-prod"}
    assert {stage.catalog.principal: stage.catalog.namespace for stage in plan.stages} == {
        "trino-catalog-dev": "olf-dev",
        "trino-catalog-prod": "olf-prod",
    }
    assert all(credential.recreatable for credential in (stage.processing for stage in plan.stages))


def test_people_get_no_access_without_github_sign_in() -> None:
    contracts = _contracts()
    identity = {k: v for k, v in contracts.shared.values["identity"].items() if k != "adapter"}
    shared = replace(contracts.shared, values={**contracts.shared.values, "identity": identity})

    plan = bootstrap_plan(replace(contracts, shared=shared))

    assert plan is not None and plan.person_access is None


def test_a_stage_on_glue_is_left_out() -> None:
    dev_only = bootstrap_plan(_contracts(prod={"catalog": _GLUE}))

    assert dev_only is not None and [stage.stage for stage in dev_only.stages] == ["dev"]
    assert bootstrap_plan(_contracts(dev={"catalog": _GLUE}, prod={"catalog": _GLUE})) is None


@pytest.fixture
def forwarded(polaris: tuple[FakePolaris, PolarisClient], monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Every port-forward and root Secret read `bootstrap_from_contract` makes, answered by the fake Polaris."""
    _, client = polaris
    calls: list[tuple[str, ...]] = []

    @contextmanager
    def port_forward(service: str, port: int, namespace: str, **_: Any) -> Iterator[int]:
        calls.append((service, str(port), namespace))
        yield int(client.config.base_url.rsplit(":", 1)[1])

    def secret_value(name: str, key: str, namespace: str, **_: Any) -> str:
        calls.append((name, namespace))
        return dict(zip(("ROOT_CLIENT_ID", "ROOT_CLIENT_SECRET"), ROOT, strict=True))[key]

    monkeypatch.setattr(k8s, "port_forward", port_forward)
    monkeypatch.setattr(k8s, "secret_value", secret_value)
    return calls


# Each stage runs its own Trino in its own namespace, reading that namespace's Polaris credentials.
_TRINO_DEV = ("deployment/olf-dev/trino-coordinator", "deployment/olf-dev/trino-worker")
_TRINO_PROD = ("deployment/olf-prod/trino-coordinator", "deployment/olf-prod/trino-worker")
_TRINO = (*_TRINO_DEV, *_TRINO_PROD)


def _trino_restarts(cluster: Cluster) -> list[str]:
    """The Trino Deployments a run patched, which rolls them out, as `deployment/<namespace>/<name>`."""
    return [
        f"deployment/{argv[3]}/{argv[1].removeprefix('deployment/')}" for argv in cluster.argv if argv[0] == "patch"
    ]


def test_the_deploy_bootstraps_polaris_as_root_through_a_port_forward(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, forwarded: list[tuple[str, ...]]
) -> None:
    fake, _ = polaris

    bootstrap_from_contract(_contracts(), environ=_ENVIRON)

    assert set(forwarded) == {("polaris", "8181", "olf-system"), ("polaris-bootstrap-credentials", "olf-system")}
    assert set(fake.catalogs) == {"lakehouse_dev", "lakehouse_prod"}
    assert "secret/olf-dev/polaris-dev-processing-creds" in cluster.load()


def test_trino_restarts_when_a_credential_it_reads_changes(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, forwarded: list[tuple[str, ...]]
) -> None:
    for deployment in _TRINO:
        cluster.put(*deployment.split("/"), {})
    bootstrap_from_contract(_contracts(), environ=_ENVIRON)
    assert _trino_restarts(cluster) == list(_TRINO)
    for namespace in ("olf-dev", "olf-prod"):
        assert ["rollout", "status", "deployment/trino-worker", "-n", namespace, "--timeout=300s"] in cluster.argv
    cluster.argv.clear()
    # The window the pending marker exists for: PROD's catalog credential is rotated on the next run. The marker
    # sits beside the credential, in the namespace of the Trino that reads it.
    cluster.put(
        "configmap",
        "olf-prod",
        "polaris-prod-trino-catalog-creds-bootstrap-pending",
        {"principal": "trino-catalog-prod"},
    )

    bootstrap_from_contract(_contracts(), environ=_ENVIRON)

    # Only the stage whose credential changed restarts its Trino; DEV's reads nothing that changed.
    assert _trino_restarts(cluster) == list(_TRINO_PROD)


def test_a_rerun_restarts_trino_when_the_run_that_rotated_its_credential_failed(
    polaris: tuple[FakePolaris, PolarisClient],
    cluster: Cluster,
    forwarded: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for deployment in _TRINO:
        cluster.put(*deployment.split("/"), {})
    bootstrap_from_contract(_contracts(), environ=_ENVIRON)
    cluster.put(
        "configmap",
        "olf-prod",
        "polaris-prod-trino-catalog-creds-bootstrap-pending",
        {"principal": "trino-catalog-prod"},
    )
    # The run stores Trino's new credential, then fails before Trino restarts.
    with monkeypatch.context() as failing:
        failing.setattr(k8s, "annotate_pod_templates", Mock(side_effect=RuntimeError("API server gone")))
        with pytest.raises(RuntimeError):
            bootstrap_from_contract(_contracts(), environ=_ENVIRON)
    cluster.argv.clear()

    bootstrap_from_contract(_contracts(), environ=_ENVIRON)

    assert _trino_restarts(cluster) == list(_TRINO_PROD)


def test_a_trino_still_starting_is_waited_for_not_restarted(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, forwarded: list[tuple[str, ...]]
) -> None:
    for deployment in _TRINO:
        cluster.put(*deployment.split("/"), {})
    # A first deploy on a cluster that pulls its images: DEV's Trino is still pulling when its credential appears.
    cluster.starting.update(_TRINO_DEV)

    bootstrap_from_contract(_contracts(), environ=_ENVIRON)

    assert _trino_restarts(cluster) == list(_TRINO_PROD)
    waited = [argv[6] for argv in cluster.argv if argv[0] == "rollout" and "-l" in argv]
    assert sorted(waited) == ["olf-dev", "olf-prod"]


def test_trino_keeps_running_when_nothing_it_reads_changed(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, forwarded: list[tuple[str, ...]]
) -> None:
    for deployment in _TRINO:
        cluster.put(*deployment.split("/"), {})
    bootstrap_from_contract(_contracts(), environ=_ENVIRON)
    cluster.argv.clear()

    bootstrap_from_contract(_contracts(), environ=_ENVIRON)

    assert _trino_restarts(cluster) == []


def test_a_re_enabled_stage_restarts_only_its_own_trino(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, forwarded: list[tuple[str, ...]]
) -> None:
    for deployment in _TRINO:
        cluster.put(*deployment.split("/"), {})
    bootstrap_from_contract(_contracts(), environ=_ENVIRON)
    cluster.argv.clear()

    # A removed-then-re-enabled DEV: its namespace's credentials rotate, and DEV's Trino reads them (its workload
    # catalog's is `olf-dev-processing`). PROD's Trino reads none of them.
    cluster.save({k: v for k, v in cluster.load().items() if not k.startswith("secret/olf-dev/")})
    bootstrap_from_contract(_contracts(), environ=_ENVIRON)

    assert "secret/olf-dev/polaris-dev-processing-creds" in cluster.load()
    assert _trino_restarts(cluster) == list(_TRINO_DEV)


def test_every_deploy_waits_for_trino_which_helm_no_longer_waits_for(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, forwarded: list[tuple[str, ...]]
) -> None:
    bootstrap_from_contract(_contracts(), environ=_ENVIRON)
    cluster.argv.clear()

    bootstrap_from_contract(_contracts(), environ=_ENVIRON)

    # Each stage runs its own Trino in its own namespace: the deploy waits for each, and for none in olf-system.
    waited = [argv[6] for argv in cluster.argv if argv[0] == "rollout"]
    assert sorted(waited) == ["olf-dev", "olf-prod"]


def test_a_stage_without_a_coordinator_gets_no_trino_credential_and_no_trino_is_rolled_or_waited_for(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster, forwarded: list[tuple[str, ...]]
) -> None:
    fake, _ = polaris
    base = _contracts()

    def none(stage: str) -> dict[str, Any]:
        return {"query": {**base.stages[StageName(stage)].query, "coordinator": "none"}}

    contracts = _contracts(dev=none("dev"), prod=none("prod"))
    # A stack that had a Trino: switching it off removes what the earlier deploy created.
    bootstrap_from_contract(base, environ=_ENVIRON)
    assert "secret/olf-dev/polaris-dev-trino-catalog-creds" in cluster.load()
    cluster.argv.clear()

    bootstrap_from_contract(contracts, environ=_ENVIRON)

    assert "secret/olf-dev/polaris-dev-processing-creds" in cluster.load()
    assert not any("trino-catalog" in key for key in cluster.load())
    assert not any(name.startswith("trino-") for name in fake.state()["principals"])
    assert [argv for argv in cluster.argv if argv[0] in ("patch", "rollout")] == []

    bootstrap_from_contract(base, environ=_ENVIRON)

    assert "secret/olf-dev/polaris-dev-trino-catalog-creds" in cluster.load()
    assert "trino-catalog-dev" in fake.state()["principals"]


def test_nothing_is_reached_without_a_polaris_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(k8s, "port_forward", Mock(side_effect=AssertionError("no Polaris to reach")))

    bootstrap_from_contract(_contracts(dev={"catalog": _GLUE}, prod={"catalog": _GLUE}), environ=_ENVIRON)


def test_without_identity_each_stage_trinos_catalog_credential_holds_its_catalogs_content(
    polaris: tuple[FakePolaris, PolarisClient], cluster: Cluster
) -> None:
    fake, client = polaris
    contracts = _contracts()
    assert bootstrap_plan(contracts).anonymous is False  # type: ignore[union-attr]
    identity = {**contracts.shared.values["identity"], "implementation": "identity.none"}
    shared = replace(contracts.shared, values={**contracts.shared.values, "identity": identity})
    plan = bootstrap_plan(replace(contracts, shared=shared))
    assert plan is not None and plan.anonymous

    _bootstrap(client, plan)

    state = fake.state()
    for stage in plan.stages:
        role = f"anonymous-{stage.stage}"
        assert role in state["principals"][stage.catalog.principal]
        assert state["principal_roles"][role] == {stage.catalog_name: ["catalog-anonymous"]}
        assert state["catalog_roles"][stage.catalog_name]["catalog-anonymous"] == ["CATALOG_MANAGE_CONTENT"]

    # Identity back on: the grant goes with the principal role.
    _bootstrap(client, replace(plan, anonymous=False))
    state = fake.state()
    assert not any(role.startswith("anonymous-") for role in state["principal_roles"])
    assert not any(r.startswith("anonymous-") for s in plan.stages for r in state["principals"][s.catalog.principal])
