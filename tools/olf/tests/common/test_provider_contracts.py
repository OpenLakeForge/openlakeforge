from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path

import jsonschema
import pytest

from olf.common.contracts_check import _hcl
from olf.common.profile import AccessSpec, StageName, resolve_topology, validate_deployment_profile
from olf.common.provider_contracts import ProviderContractError, aws_catalog_name, parse_provider_contracts
from olf.infra.contracts import build_contract_env

FIXTURES = Path(__file__).parents[1] / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[4]
SCHEMA = json.loads((REPO_ROOT / "docs/schema/provider-contracts.schema.json").read_text())


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _synthetic_multi_capability_contract() -> dict:
    """A hand-assembled v3 contract exercising two governed stages plus one
    analytics-only stage - deliberately NOT a captured `terraform output -json
    provider_contracts`, unlike every other fixture in this file.

    No committed fixture combination has this shape: `local-provider-
    contracts-v3.json` (the only fixture whose contracts.tf root actually
    emits `pipeline_service_name`/`dashboard_service_name` - see
    infra/terraform/environments/local/contracts.tf) governs no stage at all,
    and `aws-provider-contracts-v3.json` is a hand-authored capture standing
    in for `aws-poc/contracts.tf`, which does not emit either field yet (that
    adapter work is deliberately still open). Building this input
    from local's dev stage - the one root that is honest about these fields -
    keeps the test from asserting behaviour no real provider produces.
    """
    base = _fixture("local-provider-contracts-v3.json")
    base["shared"]["governance_service"] = {
        "ref": "shared/governance_service",
        "implementation": "governance.openmetadata",
    }

    dev = base["stages"]["dev"]
    dev["governance"] = {"service_ref": "shared/governance_service", "endpoint_ref": "stage/dev/endpoints/governance"}
    dev["reporting"] = {
        "service_ref": "stage/dev/reporting",
        "endpoint_ref": "stage/dev/endpoints/reporting",
        "dashboard_service_name": "superset_dev",
    }
    dev["endpoints"]["governance"] = "stage/dev/endpoints/governance"
    dev["endpoints"]["reporting"] = "stage/dev/endpoints/reporting"

    # uat: governed like dev, but analytics-off - cloned from dev (post-
    # governance) by renaming every dev-scoped token, then stripped of the
    # reporting capability it would otherwise inherit.
    uat = json.loads(json.dumps(dev).replace("dev", "uat"))
    del uat["reporting"]
    del uat["endpoints"]["reporting"]

    # prod: analytics-on, governance-off - the mirror image of uat, proving
    # `analytics_stages` and `governed_stages` diverge in both directions.
    prod = base["stages"]["prod"]
    prod["reporting"] = {
        "service_ref": "stage/prod/reporting",
        "endpoint_ref": "stage/prod/endpoints/reporting",
        "dashboard_service_name": "superset_prod",
    }
    prod["endpoints"]["reporting"] = "stage/prod/endpoints/reporting"

    base["stages"] = {"dev": dev, "uat": uat, "prod": prod}
    return base


def _topology(contract: dict, identity: dict | None = None, access: dict | None = None):
    stages = {
        name: {
            "enabled": True,
            "capabilities": {
                "analytics": "reporting" in stage,
                "governance": "governance" in stage,
            },
        }
        for name, stage in contract["stages"].items()
    }
    deployment = contract["deployment"]
    return resolve_topology(
        validate_deployment_profile(
            {
                "apiVersion": "openlakeforge.io/v1beta1",
                "kind": "DeploymentProfile",
                "metadata": {"name": deployment["profile_name"]},
                "spec": {
                    "provider": {
                        "type": deployment["provider"],
                        **({"region": deployment["region"]} if deployment["region"] else {}),
                        **({"cluster": {"context": "k3d-olf-onprem"}} if deployment["provider"] == "onprem" else {}),
                    },
                    "preset": "slim",
                    "stages": stages,
                    **(
                        {"access": access or {"tls": "local-ca"}}
                        if contract["shared"]["access"]["implementation"] == "access.ingress"
                        else {}
                    ),
                    **(
                        {
                            "identity": identity
                            or (
                                _GITHUB_IDENTITY
                                if deployment["provider"] in ("local", "onprem")
                                else _EXTERNAL_IDENTITY
                            )
                        }
                        if identity
                        or deployment["provider"] not in ("local", "onprem")
                        or contract["shared"]["identity"]["implementation"] == "identity.oidc"
                        else {}
                    ),
                },
            }
        )
    )


@pytest.mark.parametrize(
    "fixture_name",
    [
        "local-provider-contracts-v3.json",
        "azure-provider-contracts-v3.json",
        "aws-provider-contracts-v3.json",
        "onprem-provider-contracts-v3.json",
    ],
)
def test_v3_provider_fixtures_match_the_strict_schema_and_topology(fixture_name: str) -> None:
    contract = _fixture(fixture_name)

    jsonschema.validate(contract, SCHEMA)
    parsed = parse_provider_contracts(contract, _topology(contract))

    assert {stage.value for stage in parsed.stages} == set(contract["stages"])


def test_aws_fixture_preserves_logical_names_under_one_shared_glue_catalog() -> None:
    """This account's Glue service refuses to create a custom catalog per
    stage, so every stage shares the account's one default catalog
    (glue_catalog_id identical across stages) - `catalog_name` is what
    stays distinct, since it becomes each stage's physical database-name
    prefix rather than a catalog identity."""
    contract = _fixture("aws-provider-contracts-v3.json")
    parsed = parse_provider_contracts(contract, _topology(contract))

    dev = parsed.for_stage("dev")
    prod = parsed.for_stage("prod")

    assert dev.catalog["catalog_name"] == "lakehouse_dev"
    assert prod.catalog["catalog_name"] == "lakehouse_prod"
    assert dev.catalog["glue_catalog_id"] == "123456789012"
    assert dev.catalog["glue_catalog_id"] == prod.catalog["glue_catalog_id"]
    assert dev.catalog["catalog_namespace_model"] == prod.catalog["catalog_namespace_model"] == "medallion-owner"


def test_aws_catalog_name_is_stable_and_obeys_the_glue_limit() -> None:
    profile = "a" * 80
    name = aws_catalog_name(profile, "prod")

    assert len(name) == 64
    assert name.startswith("olf_")
    assert name.endswith("_prod_" + name[-8:])


def test_native_v3_requires_explicit_stage_for_environment_generation() -> None:
    contract = _fixture("local-provider-contracts-v3.json")

    with pytest.raises(ProviderContractError, match="requires an explicit stage"):
        build_contract_env({}, contract, repo_root=REPO_ROOT, topology=_topology(contract))


def test_stage_environment_exposes_only_its_selected_stage_values() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)

    dev_exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=topology, stage="dev")
    prod_exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=topology, stage="prod")

    assert dev_exports["OPENLAKEFORGE_STORAGE_BRONZE_BUCKET"] == "acme-data-dev-bronze"
    assert dev_exports["OPENLAKEFORGE_CATALOG_NAME"] == "lakehouse_dev"
    assert dev_exports["OPENLAKEFORGE_ARTIFACT_BASE_URI"].endswith("activations/dev")
    assert "prod" not in "\n".join(dev_exports.values())
    assert prod_exports["OPENLAKEFORGE_STORAGE_BRONZE_BUCKET"] == "acme-data-prod-bronze"
    assert prod_exports["OPENLAKEFORGE_CATALOG_NAME"] == "lakehouse_prod"
    assert "dev" not in "\n".join(prod_exports.values())


def test_stage_environment_carries_only_shared_and_its_own_routes() -> None:
    contract = _fixture("local-provider-contracts-v3.json")

    exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=_topology(contract), stage="prod")

    assert json.loads(exports["OPENLAKEFORGE_ACCESS_JSON"]) == {
        "tls": "local-ca",
        "routes": {
            "shared/portal": "https://olf.localhost",
            "shared/query": "https://trino.olf.localhost",
            "stage/prod/orchestration": "https://dagster-prod.olf.localhost",
        },
        "protected": ["shared/portal", "shared/query", "stage/prod/orchestration"],
    }


def test_each_governed_stage_emits_lineage_under_its_own_pipeline_service() -> None:
    """OpenMetadata auto-creates pipelines named after the OpenLineage
    namespace, so each stage's must be its own root."""
    contract = _fixture("conformance-provider-contracts.json")
    topology = _topology(contract)

    for stage in ("dev", "prod"):
        exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=topology, stage=stage)
        assert exports["OPENLINEAGE_NAMESPACE"] == f"dagster_{stage}"


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda contract: contract.__setitem__("schema_version", "9.0.0"), "unsupported"),
        (lambda contract: contract["stages"].pop("prod"), "must equal enabled topology stages"),
        (
            lambda contract: contract["stages"].__setitem__("uat", copy.deepcopy(contract["stages"]["dev"])),
            "must equal enabled topology stages",
        ),
        (
            lambda contract: contract["stages"]["dev"]["query"].__setitem__("service_ref", "shared/missing"),
            "does not resolve",
        ),
        (
            lambda contract: contract["stages"]["dev"]["query"].__setitem__("coordinator", "trino"),
            "coordinator must be 'none'",
        ),
        (
            lambda contract: contract["stages"]["dev"]["query"].__setitem__("catalog_ref", "stage/prod/catalog"),
            "cannot reference another stage",
        ),
        (
            lambda contract: contract["stages"]["prod"]["storage"]["gold"].__setitem__(
                "physical_id", "acme-data-dev-gold"
            ),
            "shared between stages",
        ),
        (lambda contract: contract["stages"]["dev"].__setitem__("unexpected", True), "unsupported fields"),
    ],
)
def test_v3_contracts_fail_closed_for_cross_stage_and_unknown_shapes(mutate, match: str) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    mutate(contract)

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def test_a_stage_may_say_it_deploys_no_trino() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    contract["stages"]["dev"]["query"]["coordinator"] = "none"

    jsonschema.validate(contract, SCHEMA)
    parsed = parse_provider_contracts(contract, _topology(contract))

    assert parsed.stages[StageName.DEV].query["coordinator"] == "none"


def test_observability_capabilities_are_optional_for_a_contract_already_in_state() -> None:
    contract = _fixture("azure-provider-contracts-v3.json")

    assert "logs" not in contract["shared"]["observability"]
    parse_provider_contracts(contract, _topology(contract))


_METRICS_ENDPOINT = {
    "supported": True,
    "query_api": "prometheus-http-v1",
    "query_url": "http://prometheus.olf-system.svc:9090",
}


def test_metrics_query_endpoint_is_null_in_the_local_contract_and_accepted_when_supported() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    metrics = contract["shared"]["observability"]["metrics"]
    assert metrics["query_api"] is None and metrics["query_url"] is None
    parse_provider_contracts(contract, _topology(contract))

    metrics.update(_METRICS_ENDPOINT)
    parsed = parse_provider_contracts(contract, _topology(contract))
    assert parsed.shared.values["observability"]["metrics"]["query_url"] == _METRICS_ENDPOINT["query_url"]


def test_fixtures_declare_metrics_support_as_each_root_renders_it() -> None:
    """The local root implements metrics with Prometheus (ADR 0024) and
    publishes its query endpoint only when the profile enables them; aws-poc
    has no metrics adapter yet, so its contract keeps metrics unsupported
    even though the profile asks for them."""
    conformance = _fixture("conformance-provider-contracts.json")["shared"]["observability"]["metrics"]
    assert conformance["enabled"] and conformance["supported"]
    assert (conformance["query_api"], conformance["query_url"]) == (
        _METRICS_ENDPOINT["query_api"],
        _METRICS_ENDPOINT["query_url"],
    )

    metrics_off = _fixture("local-provider-contracts-v3.json")["shared"]["observability"]["metrics"]
    assert not metrics_off["enabled"] and metrics_off["supported"]
    assert metrics_off["query_api"] is None and metrics_off["query_url"] is None

    aws = _fixture("aws-provider-contracts-v3.json")["shared"]["observability"]["metrics"]
    assert aws["enabled"] and not aws["supported"] and not aws["retention_supported"]
    assert aws["query_api"] is None and aws["query_url"] is None


def test_metrics_query_endpoint_is_optional_for_a_contract_already_in_state() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    metrics = contract["shared"]["observability"]["metrics"]
    del metrics["query_api"], metrics["query_url"]

    parse_provider_contracts(contract, _topology(contract))


def test_metrics_query_endpoint_requires_a_supported_capability() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    contract["shared"]["observability"]["metrics"].update({**_METRICS_ENDPOINT, "supported": False})

    with pytest.raises(ProviderContractError, match="only when supported"):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda observability: observability.pop("alerts"), "together"),
        (lambda observability: observability["logs"]["archive"].__setitem__("enabled", False), "always enabled"),
        (lambda observability: observability["metrics"].__setitem__("supported", "no"), "must be a boolean"),
        (lambda observability: observability["metrics"].__setitem__("retention_days", 0), "positive integer"),
        (lambda observability: observability["metrics"].pop("retention_supported"), "retention_supported"),
        (lambda observability: observability["grafana"].__setitem__("url", "x"), "unsupported fields"),
        (lambda observability: observability["metrics"].__setitem__("query_api", "promql-v2"), "query_api must be"),
        (lambda observability: observability["metrics"].__setitem__("query_url", ""), "non-empty string"),
        (lambda observability: observability["metrics"].__setitem__("query_url", 9090), "non-empty string"),
        (lambda observability: observability["metrics"].__setitem__("query_api", "prometheus-http-v1"), "set together"),
        (lambda observability: observability["metrics"].__setitem__("query_url", "http://m:9090"), "set together"),
        (lambda observability: observability["alerts"].__setitem__("query_url", "http://m:9090"), "unsupported fields"),
    ],
)
def test_observability_capabilities_fail_closed_on_a_malformed_shape(mutate, match: str) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    mutate(contract["shared"]["observability"])

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def _receiver_with(field: str, value: object):
    def mutate(observability: dict) -> None:
        observability["alerts"]["receivers"] = [{"name": "ops", "type": "slack", field: value}]

    return mutate


def _set(path: tuple[str, ...], value: object):
    def mutate(observability: dict) -> None:
        target = observability
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return mutate


def _drop(path: tuple[str, ...]):
    def mutate(observability: dict) -> None:
        target = observability
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]

    return mutate


_ARCHIVE = ("logs", "archive")
_RECEIVERS = ("alerts", "receivers")
_AGREEMENT_CASES = {
    "valid-receiver": _set(_RECEIVERS, [{"name": "ops", "type": "slack"}]),
    "receiver-with-secret-ref": _receiver_with("secret_ref", {"name": "s", "key": "k"}),
    "bare-string-receiver": _set(_RECEIVERS, ["ops"]),
    "empty-receiver-name": _set(_RECEIVERS, [{"name": "", "type": "slack"}]),
    "receiver-with-stages": _receiver_with("stages", ["dev", "prod"]),
    "receiver-with-empty-stages": _receiver_with("stages", []),
    "receiver-with-string-stages": _receiver_with("stages", "dev"),
    "receiver-with-non-string-stage": _receiver_with("stages", ["dev", 1]),
    "receiver-with-empty-stage-name": _receiver_with("stages", [""]),
    "receiver-without-type": _set(_RECEIVERS, [{"name": "ops"}]),
    "retention-days-on-search": _set(("logs", "search", "retention_days"), 7),
    "retention-supported-on-grafana": _set(("grafana", "retention_supported"), False),
    "archive-without-retention-days": _drop((*_ARCHIVE, "retention_days")),
    "metrics-without-retention-days": _drop(("metrics", "retention_days")),
    "archive-without-retention-supported": _drop((*_ARCHIVE, "retention_supported")),
    "non-boolean-retention-supported": _set(("metrics", "retention_supported"), "no"),
    "metrics-endpoint": _set(
        ("metrics",), {**_METRICS_ENDPOINT, "enabled": True, "retention_days": 7, "retention_supported": True}
    ),
    "metrics-endpoint-unsupported": lambda o: o["metrics"].update({**_METRICS_ENDPOINT, "supported": False}),
    "metrics-unknown-api": _set(("metrics", "query_api"), "promql-v2"),
    "metrics-api-without-url": _set(("metrics", "query_api"), "prometheus-http-v1"),
    "metrics-url-without-api": _set(("metrics", "query_url"), "http://m"),
    "metrics-empty-url": _set(("metrics", "query_url"), ""),
    "metrics-endpoint-fields-absent": lambda o: [o["metrics"].pop("query_api"), o["metrics"].pop("query_url")],
    "archive-disabled": _set((*_ARCHIVE, "enabled"), False),
    "boolean-retention-days": _set((*_ARCHIVE, "retention_days"), True),
    "zero-retention-days": _set((*_ARCHIVE, "retention_days"), 0),
}


@pytest.mark.parametrize("mutate", _AGREEMENT_CASES.values(), ids=_AGREEMENT_CASES.keys())
def test_observability_reader_and_schema_agree(mutate) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    mutate(contract["shared"]["observability"])

    try:
        parse_provider_contracts(contract, topology)
    except ProviderContractError:
        reader_accepts = False
    else:
        reader_accepts = True
    schema_accepts = jsonschema.Draft202012Validator(SCHEMA).is_valid(contract)

    assert reader_accepts == schema_accepts


@pytest.mark.parametrize("stages", [["dev", "prod"], [], None], ids=["listed", "empty", "absent"])
def test_alert_receiver_stages_are_optional(stages) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    receiver = {"name": "ops", "type": "slack"}
    if stages is not None:
        receiver["stages"] = stages
    contract["shared"]["observability"]["alerts"]["receivers"] = [receiver]

    parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize("stages", ["dev", ["dev", 1], [""], {"dev": True}])
def test_alert_receiver_stages_must_be_a_list_of_non_empty_strings(stages) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    contract["shared"]["observability"]["alerts"]["receivers"] = [{"name": "ops", "type": "slack", "stages": stages}]

    with pytest.raises(
        ProviderContractError, match=r"alerts\.receivers\[0\]\.stages must be a list of non-empty strings"
    ):
        parse_provider_contracts(contract, _topology(contract))


def test_v3_contract_rejects_a_missing_capability_binding() -> None:
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    del contract["stages"]["dev"]["reporting"]

    with pytest.raises(ProviderContractError, match="reporting must match"):
        parse_provider_contracts(contract, topology)


def test_duplicate_bucket_name_across_stages_is_rejected() -> None:
    """A wiring mistake could give two stages distinct physical_id values but
    the same bucket_name; as_v2_environment_contract() exports bucket_name,
    so this must fail closed even though physical_id is already unique. The
    derived-name check rejects it first; the shared-name check stays as the
    second line."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["prod"]["storage"]["bronze"]["bucket_name"] = "acme-data-dev-bronze"
    contract["stages"]["prod"]["storage"]["bronze"]["uri"] = "s3://acme-data-dev-bronze"

    with pytest.raises(ProviderContractError, match="must be 'acme-data-prod-bronze'"):
        parse_provider_contracts(contract, topology)


def test_a_bucket_name_that_is_not_the_derived_one_is_rejected() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["storage"]["silver"]["bucket_name"] = "lakehouse-dev-silver"
    contract["stages"]["dev"]["storage"]["silver"]["uri"] = "s3://lakehouse-dev-silver"

    with pytest.raises(ProviderContractError, match=r"must be 'acme-data-dev-silver'"):
        parse_provider_contracts(contract, topology)


def test_an_ops_bucket_that_is_not_the_derived_one_is_rejected() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["shared"]["ops_storage"]["bucket_name"] = "openlakeforge-ops"
    contract["shared"]["ops_storage"]["artifact_base_uri"] = "s3://openlakeforge-ops"

    with pytest.raises(ProviderContractError, match=r"must be 'acme-data-ops'"):
        parse_provider_contracts(contract, topology)


def test_aws_bucket_names_are_not_held_to_the_derived_rule() -> None:
    """AWS keeps its generated, suffixed names and DEV's v0.2 names."""
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    for stage, suffix in (("dev", "legacy"), ("uat", "ab12cd34"), ("prod", "ab12cd34")):
        for layer in ("bronze", "silver", "gold"):
            bucket = f"acme-poc-{stage}-{layer}-{suffix}"
            contract["stages"][stage]["storage"][layer].update(
                physical_id=bucket, bucket_name=bucket, uri=f"s3://{bucket}"
            )

    parse_provider_contracts(contract, topology)


def test_dev_reporting_cannot_reference_prod() -> None:
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["reporting"]["service_ref"] = "stage/prod/reporting"

    with pytest.raises(ProviderContractError, match="reporting.service_ref must be 'stage/dev/reporting'"):
        parse_provider_contracts(contract, topology)


def test_dev_orchestration_endpoint_cannot_reference_prod() -> None:
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["orchestration"]["endpoint_ref"] = "stage/prod/endpoints/orchestration"
    contract["stages"]["dev"]["endpoints"]["orchestration"] = "stage/prod/endpoints/orchestration"

    with pytest.raises(
        ProviderContractError, match="orchestration.endpoint_ref must be 'stage/dev/endpoints/orchestration'"
    ):
        parse_provider_contracts(contract, topology)


def test_dev_endpoints_catalog_cannot_reference_prod() -> None:
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["endpoints"]["catalog"] = "stage/prod/catalog"

    with pytest.raises(ProviderContractError, match="must resolve the stage catalog"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    ("catalog_type", "catalog_provider", "match"),
    [
        ("nonsense", "polaris", "catalog_type must be one of"),
        ("rest", "polrais", "catalog_provider must be one of"),
        ("glue", "polaris", "does not match"),
        ("rest", "aws-glue", "does not match"),
    ],
)
def test_catalog_type_and_provider_must_be_a_known_matching_pair(
    catalog_type: str, catalog_provider: str, match: str
) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["catalog_type"] = catalog_type
    contract["stages"]["dev"]["catalog"]["catalog_provider"] = catalog_provider

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def test_stage_storage_region_must_match_deployment_region() -> None:
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["storage"]["region"] = "us-east-1"

    with pytest.raises(ProviderContractError, match="storage.region must match"):
        parse_provider_contracts(contract, topology)


def test_polaris_warehouse_must_match_its_own_physical_identity() -> None:
    """A Polaris catalog's warehouse is exported to the runtime by
    as_v2_environment_contract(); a stage could keep a distinct physical_id
    while pointing warehouse at another stage's catalog and reach the wrong
    Polaris warehouse despite passing the duplicate-catalog-identity check."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["prod"]["catalog"]["warehouse"] = "lakehouse_dev"

    with pytest.raises(ProviderContractError, match="warehouse must match its own physical identity"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize("capability_key", ["reporting", "governance"])
def test_endpoint_leak_is_rejected_when_the_capability_is_disabled(capability_key: str) -> None:
    """endpoints.<capability> must not survive when the capability binding
    itself is absent - otherwise a slim stage can still publish (and have a
    consumer resolve) a stray or cross-stage endpoint reference."""
    contract = _fixture("aws-provider-contracts-v3.json")
    contract["stages"]["prod"].pop(capability_key, None)
    contract["stages"]["prod"]["endpoints"][capability_key] = f"stage/prod/endpoints/orphan-{capability_key}"
    topology = _topology(contract)

    with pytest.raises(ProviderContractError, match=f"endpoints.{capability_key} must be absent"):
        parse_provider_contracts(contract, topology)


def test_query_endpoint_must_be_a_non_empty_string() -> None:
    """A schema-invalid non-string endpoint must fail closed with
    ProviderContractError at the parser boundary, not crash later in
    build_contract_env's endpoint.startswith("http://") with AttributeError."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["query"]["endpoint"] = 1

    with pytest.raises(ProviderContractError, match="query.endpoint must be a non-empty string"):
        parse_provider_contracts(contract, topology)


def test_glue_region_must_match_deployment_region() -> None:
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["glue_region"] = "ap-south-1"

    with pytest.raises(ProviderContractError, match="glue_region must match"):
        parse_provider_contracts(contract, topology)


def test_local_provider_region_is_unconstrained() -> None:
    """Local deployments have no cloud region (deployment.region is null);
    the S3-compatible region string is a placeholder and must not be forced
    to agree with a region the deployment does not have."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    assert topology.region is None

    parse_provider_contracts(contract, topology)  # does not raise


def test_prod_stage_does_not_leak_dev_polaris_warehouse() -> None:
    """Regression for the two-pass default/apply ordering in build_contract_env:
    the first default pass pins POLARIS_WAREHOUSE to the dev default before
    contracts apply, and env.default() will not move an already-set value, so
    a PROD stage must be re-derived explicitly rather than keeping that stale
    default."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)

    prod_exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=topology, stage="prod")

    assert prod_exports["POLARIS_WAREHOUSE"] == "lakehouse_prod"


def test_non_default_s3_endpoint_does_not_leak_the_generic_local_default() -> None:
    """Same two-pass staleness as the POLARIS_* aliases, but for
    AWS_ENDPOINT_URL_S3/AWS_S3_FORCE_PATH_STYLE: the first default pass pins
    them from the generic local endpoint default before the stage's real
    storage.endpoint/path_style_access apply, and env.default() (used for
    both in the non-aws_s3 branch) will not move an already-set value.
    Consumers like openlakeforge_runtime/bronze_csv.py would otherwise connect to the wrong
    SeaweedFS host or use the wrong addressing style for a stage with a
    genuinely different endpoint."""
    contract = _fixture("local-provider-contracts-v3.json")
    contract["stages"]["prod"]["storage"]["endpoint"] = "http://custom-seaweedfs:9000"
    contract["stages"]["prod"]["storage"]["path_style_access"] = False
    topology = _topology(contract)

    dev_exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=topology, stage="dev")
    prod_exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=topology, stage="prod")

    assert dev_exports["AWS_ENDPOINT_URL_S3"] == "http://seaweedfs-s3:8333"
    assert dev_exports["AWS_S3_FORCE_PATH_STYLE"] == "true"
    assert prod_exports["AWS_ENDPOINT_URL_S3"] == "http://custom-seaweedfs:9000"
    assert prod_exports["AWS_S3_FORCE_PATH_STYLE"] == "false"


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("bucket_name", 12345, "bucket_name must be a non-empty string"),
        ("bucket_name", ["not-hashable"], "bucket_name must be a non-empty string"),
        ("uri", ["not-a-string"], "uri must be a non-empty string"),
    ],
)
def test_storage_layer_fields_must_be_the_declared_type(field: str, value, match: str) -> None:
    """A malformed physical_id was already caught by _string(); bucket_name and
    uri were not, so a non-string value silently reached as_v2_environment_contract()
    (an empty/wrong-typed bucket) or crashed the cross-stage dedupe set with
    TypeError on an unhashable value."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["storage"]["bronze"][field] = value

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def test_query_service_ref_must_be_the_shared_query_service_specifically() -> None:
    """query.service_ref resolving to *any* shared/* binding (e.g. shared/ops_storage)
    would let a stage's query service masquerade as something else entirely; the
    documented shared-query exception is specifically shared.query."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["query"]["service_ref"] = "shared/ops_storage"
    contract["stages"]["dev"]["endpoints"]["query"] = "shared/ops_storage"

    with pytest.raises(ProviderContractError, match="must reference the shared query service"):
        parse_provider_contracts(contract, topology)


def _stage_scoped_query(contract: dict) -> None:
    for name, stage in contract["stages"].items():
        stage["query"]["service_ref"] = f"stage/{name}/query"
        stage["query"]["endpoint"] = f"http://trino-{name}:8080"
        stage["endpoints"]["query"] = f"stage/{name}/query"


def test_stage_scoped_query_binding_parses_with_its_own_endpoint() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    _stage_scoped_query(contract)

    parsed = parse_provider_contracts(contract, topology)

    for name, stage in parsed.stages.items():
        assert stage.query["service_ref"] == f"stage/{name.value}/query"
        assert stage.query["endpoint"] == f"http://trino-{name.value}:8080"


def test_each_stages_query_service_has_a_route_of_its_own() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    _stage_scoped_query(contract)
    access = contract["shared"]["access"]
    access["routes"].pop("shared/query")
    protected = access["perimeter"]["protected_routes"]
    protected.remove("shared/query")
    for name in contract["stages"]:
        ref = f"stage/{name}/query"
        url = f"https://trino-{name}.olf.localhost"
        access["routes"][ref] = {"url": url, "enabled": True, "exposure": "user-facing"}
        protected.append(ref)

    parsed = parse_provider_contracts(contract, topology)

    routes = parsed.shared.values["access"]["routes"]
    assert {ref: route["url"] for ref, route in routes.items() if ref.endswith("/query")} == {
        f"stage/{name}/query": f"https://trino-{name}.olf.localhost" for name in ("dev", "prod")
    }


def test_stage_may_keep_the_shared_query_while_another_is_stage_scoped() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    prod = contract["stages"]["prod"]
    prod["query"]["service_ref"] = "stage/prod/query"
    prod["query"]["endpoint"] = "http://trino-prod:8080"
    prod["endpoints"]["query"] = "stage/prod/query"

    parse_provider_contracts(contract, topology)


def test_query_binding_cannot_reference_another_stages_query_service() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    _stage_scoped_query(contract)
    dev = contract["stages"]["dev"]
    dev["query"]["service_ref"] = "stage/prod/query"
    dev["endpoints"]["query"] = "stage/prod/query"

    with pytest.raises(ProviderContractError, match="cannot reference another stage's query service"):
        parse_provider_contracts(contract, topology)


def test_stage_scoped_query_endpoints_must_differ_between_stages() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    _stage_scoped_query(contract)
    contract["stages"]["prod"]["query"]["endpoint"] = contract["stages"]["dev"]["query"]["endpoint"]

    with pytest.raises(ProviderContractError, match="shared with another stage's query service"):
        parse_provider_contracts(contract, topology)


def test_catalog_service_ref_must_be_the_shared_catalog_service_specifically() -> None:
    """Same failure mode as query.service_ref: a Polaris stage could point its
    catalog service_ref at any resolvable shared/* binding and the StageContract
    would advertise that unrelated service as its catalog."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["service_ref"] = "shared/ops_storage"
    contract["stages"]["dev"]["endpoints"]["catalog"] = "shared/ops_storage"

    with pytest.raises(ProviderContractError, match="must reference the shared catalog service"):
        parse_provider_contracts(contract, topology)


def test_query_endpoint_must_agree_across_stages() -> None:
    """shared.query is one Trino service used by every stage, isolated by
    catalog rather than by endpoint; a stage that keeps service_ref: shared/query
    but declares a different endpoint would silently be routed to a different
    Trino host despite passing the shared-service-reference check."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["prod"]["query"]["endpoint"] = "http://other-trino:8080"

    with pytest.raises(ProviderContractError, match="query.endpoint must match the shared query service"):
        parse_provider_contracts(contract, topology)


def test_query_endpoint_must_match_the_shared_binding_even_if_every_stage_agrees() -> None:
    """The prior cross-stage-equality check only compared stages to each
    other; every stage agreeing on a value that still diverges from
    shared.query's own declared endpoint must still fail closed."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    for stage in contract["stages"].values():
        stage["query"]["endpoint"] = "http://other-trino:8080"

    with pytest.raises(ProviderContractError, match="query.endpoint must match the shared query service"):
        parse_provider_contracts(contract, topology)


def test_catalog_rest_uri_must_match_the_shared_catalog_services_endpoint() -> None:
    """as_v2_environment_contract() exports catalog.rest_uri to runtime
    consumers; a stage could keep a valid service_ref while pointing rest_uri
    at a different Polaris deployment entirely."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["rest_uri"] = "http://other-polaris:8181/api/catalog"

    with pytest.raises(ProviderContractError, match="rest_uri must match the shared catalog service's endpoint"):
        parse_provider_contracts(contract, topology)


def test_catalog_token_uri_must_be_derived_from_its_own_rest_uri() -> None:
    """floe.py renders catalog.token_uri as oauth2_server_uri alongside the
    client-credential Secret references; a stage could keep the correct,
    anchored rest_uri while pointing token_uri at an unrelated service and
    post credentials there instead."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["token_uri"] = "http://other-idp:9000/oauth/tokens"

    with pytest.raises(ProviderContractError, match="token_uri must share its own rest_uri's scheme and host:port"):
        parse_provider_contracts(contract, topology)


def test_catalog_token_uri_prefix_match_does_not_permit_a_lookalike_host() -> None:
    """A textual startswith() check treats http://polaris.attacker.test as
    prefixed by http://polaris, since the former literally begins with the
    latter's characters; comparing scheme+netloc via urlsplit instead must
    reject it even though the naive prefix check would have passed it."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["shared"]["catalog_service"]["endpoint"] = "http://polaris"
    contract["stages"]["dev"]["catalog"]["rest_uri"] = "http://polaris"
    contract["stages"]["dev"]["catalog"]["token_uri"] = "http://polaris.attacker.test/oauth"

    with pytest.raises(ProviderContractError, match="token_uri must share its own rest_uri's scheme and host:port"):
        parse_provider_contracts(contract, topology)


def test_relative_catalog_uris_do_not_bypass_same_origin_as_trivially_equal() -> None:
    """urlsplit("polaris") and urlsplit("oauth") both give an empty scheme
    and netloc, so _same_origin would have compared them as trivially equal
    without a prior absoluteness check - both operands must be validated as
    real http(s) URIs before their origins are ever compared."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["shared"]["catalog_service"]["endpoint"] = "polaris"
    contract["stages"]["dev"]["catalog"]["rest_uri"] = "polaris"
    contract["stages"]["dev"]["catalog"]["token_uri"] = "oauth"

    with pytest.raises(ProviderContractError, match="must be an absolute http:// or https:// URI"):
        parse_provider_contracts(contract, topology)


def test_non_string_token_uri_fails_closed_instead_of_crashing() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["token_uri"] = 12345

    with pytest.raises(ProviderContractError, match="must be a non-empty string"):
        parse_provider_contracts(contract, topology)


def test_catalog_rest_uri_must_not_embed_credentials() -> None:
    """A credential-bearing authority (user:password@host) would still
    same-origin-match a matching anchor without embedded credentials, and
    build_contract_env()/floe.render_profile() would export and write those
    credentials into the generated EnvironmentProfile instead of keeping
    them as Kubernetes Secret references."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["shared"]["catalog_service"]["endpoint"] = "http://user:password@polaris:8181"
    contract["stages"]["dev"]["catalog"]["rest_uri"] = "http://user:password@polaris:8181"

    with pytest.raises(ProviderContractError, match="rest_uri must not embed credentials in its authority"):
        parse_provider_contracts(contract, topology)


def test_catalog_token_uri_must_not_embed_credentials() -> None:
    """Same as rest_uri: token_uri's own credential check must fire even
    when rest_uri itself is clean, since token_uri is validated
    independently after the same-origin comparison passes."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["token_uri"] = "http://user:password@polaris:8181/v1/oauth/tokens"

    with pytest.raises(ProviderContractError, match="token_uri must not embed credentials in its authority"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    ("endpoint", "match"),
    [
        ("seaweedfs:8333", "must be an absolute http:// or https:// URI"),
        (12345, "must be a non-empty string"),
    ],
)
def test_storage_endpoint_must_be_a_valid_absolute_uri(endpoint, match: str) -> None:
    """storage.endpoint was accepted unchanged and synchronized into
    AWS_ENDPOINT_URL_S3; a bare host:port or non-string value would hand
    boto3 an invalid endpoint in openlakeforge_runtime/bronze_csv.py instead of the contract
    failing closed here."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["storage"]["endpoint"] = endpoint

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def test_storage_layer_uri_must_address_its_own_bucket_name() -> None:
    """The published contract lists storage URI as a consumer-facing
    locator; a stage could keep a unique, correctly-deduped bucket_name
    while its uri names a different bucket entirely (even another stage's),
    routing a native consumer's reads/writes to the wrong bucket."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["storage"]["bronze"]["uri"] = "s3://acme-data-prod-bronze"

    with pytest.raises(ProviderContractError, match="storage.bronze.uri must address its own bucket_name"):
        parse_provider_contracts(contract, topology)


def test_ops_storage_artifact_base_uri_must_address_its_own_bucket_name() -> None:
    """Artifact commands publish through the bucket-name environment
    variable while Dagster reads OPENLAKEFORGE_ARTIFACT_BASE_URI directly;
    a mismatch between the two would make the same deployment write and
    read different buckets."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["shared"]["ops_storage"]["artifact_base_uri"] = "s3://another-bucket"

    with pytest.raises(ProviderContractError, match="artifact_base_uri must address its own bucket_name"):
        parse_provider_contracts(contract, topology)


def test_catalog_token_uri_is_required_whenever_rest_uri_is_supplied() -> None:
    """token_uri was only validated when present; the first environment-
    default pass leaves OPENLAKEFORGE_CATALOG_TOKEN_URI at the local
    Polaris default when omitted, and Floe renders that stale address as
    oauth2_server_uri regardless of the anchored, non-default rest_uri."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    del contract["stages"]["dev"]["catalog"]["token_uri"]

    with pytest.raises(ProviderContractError, match="token_uri is required when rest_uri is supplied"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    "port_suffix",
    [":invalid", ":99999"],
)
def test_catalog_uri_port_must_be_valid(port_suffix: str) -> None:
    """urlsplit() supplies a non-empty netloc even for an invalid or
    out-of-range port (its own .port property only raises when actually
    accessed); catalog reconciliation in commands/catalog.py evaluates
    .port later and would raise an uncaught ValueError instead of failing
    closed at the contract boundary."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["rest_uri"] = f"http://polaris{port_suffix}/api/catalog"

    with pytest.raises(ProviderContractError, match="rest_uri must have a valid TCP port"):
        parse_provider_contracts(contract, topology)


def test_glue_catalog_id_must_include_the_account_id_prefix() -> None:
    """A bare catalog *name* with no account-id at all (and no colon) is
    still rejected: GlueClient would otherwise receive it as an unusable
    CatalogId and only fail at the AWS API. A bare 12-digit account ID
    (no colon) is valid, though - see the next test - it names the
    account's own shared default catalog, the only kind this account's
    Glue service allows creating."""
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    bare_id = "olf_acme_data_dev"
    contract["stages"]["dev"]["catalog"]["glue_catalog_id"] = bare_id
    contract["stages"]["dev"]["catalog"]["physical_id"] = bare_id
    contract["stages"]["dev"]["catalog"]["glue_rest_warehouse"] = bare_id

    with pytest.raises(
        ProviderContractError, match=r"glue_catalog_id must be '<12-digit-account-id>\[:<catalog-name>\]'"
    ):
        parse_provider_contracts(contract, topology)


def test_glue_catalog_id_accepts_a_bare_account_id() -> None:
    """The account's shared default catalog (no custom-catalog suffix) is a
    valid glue_catalog_id, not just the legacy '<account-id>:<name>' form -
    both stages already use this bare form in the fixture."""
    contract = _fixture("aws-provider-contracts-v3.json")
    parsed = parse_provider_contracts(contract, _topology(contract))

    assert parsed.for_stage("dev").catalog["glue_catalog_id"] == "123456789012"


def test_storage_region_is_validated_even_when_topology_has_no_region() -> None:
    """The region-agreement check only ran when topology.region was not
    None, so for local (and any region-less cloud) profile, storage.region
    had no type validation at all - a non-string value would be stringified
    into OPENLAKEFORGE_STORAGE_REGION/AWS_REGION and fail S3/Floe
    operations downstream instead of at the contract boundary."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    assert topology.region is None
    contract["stages"]["dev"]["storage"]["region"] = []

    with pytest.raises(ProviderContractError, match="storage.region must be a non-empty string"):
        parse_provider_contracts(contract, topology)


def test_query_endpoint_port_must_be_within_the_valid_tcp_range() -> None:
    """The prior fix only checked the port was all-decimal-digits, so
    http://trino:65536 (out of the 1-65535 TCP range) still passed and was
    exported into the dbt profile and SQLAlchemy URI, failing every query
    client downstream instead of at the contract boundary."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    for stage in contract["stages"].values():
        stage["query"]["endpoint"] = "http://trino:65536"

    with pytest.raises(ProviderContractError, match="must be http://<host>:<port> with a valid TCP port"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    "port",
    ["invalid", 99999, 0, True, 8333.5],
)
def test_s3_service_port_must_be_a_valid_tcp_port(port) -> None:
    """artifact_store.artifact_storage_client() and the port-forward path in
    commands/artifacts.py both call int() on the exported value without
    their own validation; a malformed port must fail closed here instead of
    with an uncaught ValueError downstream."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["storage"]["s3_service_port"] = port

    with pytest.raises(ProviderContractError, match="s3_service_port must be a valid TCP port"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    ("endpoint", "match"),
    [
        ("https://trino.example:8443", "must be an http:// URI"),
        ("http://trino", "must be http://<host>:<port>"),
        ("http://trino:notaport", "must be http://<host>:<port>"),
    ],
)
def test_query_endpoint_must_be_a_shape_the_runtime_adapter_can_parse(endpoint: str, match: str) -> None:
    """olf.infra.contracts._apply_provider_contracts only extracts host:port from an
    http:// endpoint; any other scheme or a missing/non-numeric port leaves
    OPENLAKEFORGE_QUERY_TRINO_HOST/PORT at their local defaults instead of
    routing to the declared service, silently."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    for stage in contract["stages"].values():
        stage["query"]["endpoint"] = endpoint

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def test_shared_binding_ref_must_be_its_own_canonical_name() -> None:
    """_parse_shared only checked that each binding's ref started with
    'shared/', not that it named the binding itself; a mistakenly wrong
    shared.ops_storage.ref would not resolve through the hardcoded
    activation.ops_storage_ref == 'shared/ops_storage' check, but
    environment adaptation indexes the ops_storage key directly and would
    mask the mismatch instead of failing closed."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["shared"]["ops_storage"]["ref"] = "shared/foundation"

    with pytest.raises(ProviderContractError, match="shared.ops_storage.ref must be 'shared/ops_storage'"):
        parse_provider_contracts(contract, topology)


def test_orchestration_service_ref_cannot_be_another_same_stage_binding() -> None:
    """The prior stage/<name>/* prefix check accepted ANY same-stage binding,
    so orchestration.service_ref could point at the stage's own catalog and
    the StageContract would advertise that catalog as its orchestration
    service - ADR 0011 classifies orchestration as a per-stage service with
    one canonical name, not a free-form same-stage path."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["orchestration"]["service_ref"] = "stage/dev/catalog"

    with pytest.raises(ProviderContractError, match="orchestration.service_ref must be 'stage/dev/orchestration'"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    "service_ref",
    ["shared/ops_storage", "stage/dev/orchestration"],
)
def test_reporting_service_ref_cannot_be_shared_or_another_same_stage_binding(service_ref: str) -> None:
    """reporting.service_ref previously accepted any resolvable shared/*
    binding via _stage_or_shared_reference, contradicting ADR 0011's
    classification of reporting as per-stage only (never shared) - and, like
    orchestration, also accepted another same-stage binding entirely."""
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["reporting"]["service_ref"] = service_ref

    with pytest.raises(ProviderContractError, match="reporting.service_ref must be 'stage/dev/reporting'"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    ("fixture_name", "catalog_type", "catalog_provider"),
    [
        ("local-provider-contracts-v3.json", "glue", "aws-glue"),
        ("aws-provider-contracts-v3.json", "rest", "polaris"),
    ],
)
def test_catalog_provider_must_match_the_deployment_topology_provider(
    fixture_name: str, catalog_type: str, catalog_provider: str
) -> None:
    """catalog_type/catalog_provider pairing alone doesn't stop a local/Azure
    topology from accepting a well-formed Glue catalog, or an AWS topology
    from accepting Polaris if a catalog_service happens to be supplied - ADR
    0010 binds Polaris to local/Azure and Glue to AWS specifically."""
    contract = _fixture(fixture_name)
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["catalog_type"] = catalog_type
    contract["stages"]["dev"]["catalog"]["catalog_provider"] = catalog_provider
    if catalog_provider == "polaris":
        contract["stages"]["dev"]["catalog"]["service_ref"] = "shared/catalog_service"

    with pytest.raises(ProviderContractError, match="does not match DeploymentTopology.provider"):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    ("fixture_name", "implementation"),
    [
        ("aws-provider-contracts-v3.json", "storage.s3_compatible.seaweedfs"),
        ("local-provider-contracts-v3.json", "storage.aws_s3"),
    ],
)
def test_storage_implementation_must_match_the_deployment_topology_provider(
    fixture_name: str, implementation: str
) -> None:
    """storage.provider alone doesn't stop an AWS stage from retaining a
    SeaweedFS implementation (so build_contract_env's storage.aws_s3 branch
    at contracts.py never fires and local S3-compatible endpoint/credential
    defaults leak into an AWS deployment), or a local stage from claiming
    storage.aws_s3."""
    contract = _fixture(fixture_name)
    topology = _topology(contract)
    contract["stages"]["dev"]["storage"]["implementation"] = implementation

    with pytest.raises(ProviderContractError, match="storage.implementation must match DeploymentTopology.provider"):
        parse_provider_contracts(contract, topology)


def _generic_local_contract() -> dict:
    """The local fixture pointed at an S3 endpoint through the generic adapter, as `storage_adapter =
    s3_compatible` emits it: the same endpoint and Secrets, plus the role the store's STS is assumed with."""
    contract = _fixture("local-provider-contracts-v3.json")
    storage = contract["stages"]["dev"]["storage"]
    storage["implementation"] = "storage.s3_compatible.generic"
    storage["sts_role_arn"] = "arn:aws:iam::000000000000:role/polaris-vending"
    return contract


def test_the_generic_s3_adapter_is_a_valid_local_storage_binding() -> None:
    contract = _generic_local_contract()

    jsonschema.validate(contract, SCHEMA)
    parsed = parse_provider_contracts(contract, _topology(contract))

    storage = parsed.for_stage("dev").storage
    assert storage["implementation"] == "storage.s3_compatible.generic"
    assert storage["sts_role_arn"] == "arn:aws:iam::000000000000:role/polaris-vending"


@pytest.mark.parametrize("field", ["endpoint", "credentials_secret_name", "access_key_id_key", "secret_access_key_key"])
def test_the_generic_s3_adapter_requires_what_a_consumer_cannot_default(field: str) -> None:
    """SeaweedFS's module owns its Service and Secrets, so its contract can lean on defaults; an endpoint OLF
    did not deploy has no default to lean on."""
    contract = _generic_local_contract()
    del contract["stages"]["dev"]["storage"][field]

    with pytest.raises(ProviderContractError, match=rf"stages\.dev\.storage\.{field}"):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("credentials_secret_name", "Not A Secret", "Kubernetes Secret name"),
        ("access_key_id_key", "bad key", "Kubernetes Secret data key"),
        ("path_style_access", False, "virtual-host addressing is not supported"),
    ],
)
def test_the_generic_s3_adapter_rejects_what_a_pod_cannot_consume(field: str, value: object, match: str) -> None:
    contract = _generic_local_contract()
    contract["stages"]["dev"]["storage"][field] = value

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize("missing", ["sts_endpoint", "sts_role_arn"])
def test_the_generic_s3_adapter_declares_its_sts_endpoint_and_role_together(missing: str) -> None:
    contract = _generic_local_contract()
    del contract["stages"]["dev"]["storage"][missing]

    with pytest.raises(ProviderContractError, match="sts_endpoint and sts_role_arn must be declared together"):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize("field", ["access_key_id", "secret_access_key", "session_token"])
def test_the_generic_s3_adapter_carries_no_credential_value(field: str) -> None:
    contract = _generic_local_contract()
    contract["stages"]["dev"]["storage"][field] = "AKIAEXAMPLE"

    with pytest.raises(ProviderContractError, match="unsupported fields"):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize("fixture_name", ["aws-provider-contracts-v3.json", "azure-provider-contracts-v3.json"])
def test_the_generic_s3_adapter_is_not_yet_offered_on_cloud_roots(fixture_name: str) -> None:
    contract = _fixture(fixture_name)
    contract["stages"]["dev"]["storage"]["implementation"] = "storage.s3_compatible.generic"

    with pytest.raises(ProviderContractError, match="storage.implementation must match DeploymentTopology.provider"):
        parse_provider_contracts(contract, _topology(contract))


def test_catalog_physical_id_must_be_a_non_empty_string() -> None:
    """catalog.physical_id feeds the cross-stage catalog_ids dedupe set in
    _parse_v3 without prior type validation, unlike storage physical_id, which
    already used _string(); an unhashable value there would crash with
    TypeError instead of failing closed."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["catalog"]["physical_id"] = ["not-hashable"]

    with pytest.raises(ProviderContractError, match="catalog.physical_id must be a non-empty string"):
        parse_provider_contracts(contract, topology)


def test_glue_rest_warehouse_must_match_its_own_glue_catalog_id() -> None:
    """as_v2_environment_contract() exports glue_rest_warehouse to the runtime;
    a stage could point glue_rest_warehouse at a different Glue catalog ID
    than its own glue_catalog_id (both stages now legitimately share the
    same glue_catalog_id - the account's one default catalog - so this can
    no longer be tested by cross-wiring another stage's value)."""
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["prod"]["catalog"]["glue_rest_warehouse"] = "999999999999"

    with pytest.raises(ProviderContractError, match="glue_rest_warehouse must match its own Glue catalog ID"):
        parse_provider_contracts(contract, topology)


def test_duplicate_namespace_across_stages_is_rejected() -> None:
    """Each stage is documented as owning its Kubernetes namespace; two stages
    sharing one namespace would let stage-specific orchestration and artifact
    operations target the same resource scope."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["prod"]["namespace"] = contract["stages"]["dev"]["namespace"]

    with pytest.raises(ProviderContractError, match="namespace .* is shared between stages"):
        parse_provider_contracts(contract, topology)


def test_governance_service_ref_must_be_the_shared_governance_service_specifically() -> None:
    """Same failure mode as query.service_ref and catalog.service_ref: a
    governance-enabled stage could point governance.service_ref at any
    resolvable shared/* binding instead of shared.governance_service."""
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["governance"]["service_ref"] = "shared/ops_storage"

    with pytest.raises(ProviderContractError, match="must reference the shared governance service"):
        parse_provider_contracts(contract, topology)


def test_two_governed_stages_each_expose_their_own_deterministic_service_roots() -> None:
    """A contract declaring more than one governed stage must parse as
    that many entries, each with its own lakehouse_<stage>/dagster_<stage>/
    superset_<stage> service roots - not collapse to Terraform's single
    selected stage the way main.tf's governance_dagster_stage/
    governance_superset_stage still do for the shared instance's live
    connections. See _synthetic_multi_capability_contract for why this input
    is built rather than read from a captured fixture."""
    contract = _synthetic_multi_capability_contract()
    topology = _topology(contract)

    parsed = parse_provider_contracts(contract, topology)

    assert {stage.value for stage in parsed.governed_stages} == {"dev", "uat"}
    dev = parsed.governed_stages[StageName.DEV]
    uat = parsed.governed_stages[StageName.UAT]
    assert dev.catalog["catalog_name"] == "lakehouse_dev"
    assert dev.orchestration["pipeline_service_name"] == "dagster_dev"
    assert dev.reporting["dashboard_service_name"] == "superset_dev"
    assert uat.catalog["catalog_name"] == "lakehouse_uat"
    assert uat.orchestration["pipeline_service_name"] == "dagster_uat"
    # uat is governed without analytics: its own deterministic roots are
    # still present even though it has no dashboard root to go with them.
    assert uat.reporting is None
    # prod is enabled but not governed: excluded from the governed map even
    # though it has its own reporting/orchestration service roots too.
    assert StageName.PROD not in parsed.governed_stages


@pytest.mark.parametrize(
    ("field", "path", "bad_value", "match"),
    [
        ("orchestration", "pipeline_service_name", "dagster-dev", "pipeline_service_name must be canonical"),
        ("reporting", "dashboard_service_name", "superset-dev", "dashboard_service_name must be canonical"),
    ],
)
def test_governed_stage_service_root_names_must_be_canonical(field: str, path: str, bad_value: str, match: str) -> None:
    """A stage-qualified service root that drifts from lakehouse_<stage>'s own
    naming convention would register an OpenMetadata service under a name a
    future bootstrap does not expect, silently orphaning it from the stage it
    describes."""
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"][field][path] = bad_value

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    ("principal", "match"),
    [
        (["not-hashable"], "principal must be a non-empty string"),
        ("", "principal must be a non-empty string"),
    ],
)
def test_runtime_identity_principal_must_be_a_non_empty_string(principal, match: str) -> None:
    """runtime_identity.principal feeds the cross-stage principals dedupe set
    in _parse_v3 without prior type validation; an unhashable value would
    crash with TypeError, and an empty string would pass a single-stage
    topology's dedupe check entirely."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["runtime_identity"]["principal"] = principal

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def test_glue_stage_does_not_leak_local_polaris_token_and_scope_aliases() -> None:
    """The POLARIS_* compatibility aliases were re-derived before the is_glue
    normalization cleared OPENLAKEFORGE_CATALOG_TOKEN_URI/OAUTH_SCOPE, so an
    AWS/Glue stage exported the local Polaris dev defaults through
    POLARIS_TOKEN_URI/POLARIS_OAUTH_SCOPE while the canonical variables were
    correctly blank."""
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)

    exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=topology, stage="dev")

    assert exports["OPENLAKEFORGE_CATALOG_TOKEN_URI"] == ""
    assert exports["POLARIS_TOKEN_URI"] == ""
    assert exports["OPENLAKEFORGE_CATALOG_OAUTH_SCOPE"] == ""
    assert exports["POLARIS_OAUTH_SCOPE"] == ""


def test_a_v2_contract_is_refused_with_the_supported_versions_and_the_remedy() -> None:
    """Platform state written before v0.3 (schema 2.0.0) is no longer supported."""
    with pytest.raises(ProviderContractError, match=r"'2\.0\.0' is unsupported.*3\.0\.0.*lakehouse.*stage-removal"):
        parse_provider_contracts(_fixture("local-provider-contracts.json"))


def _binding(contract: dict, stage: str) -> str:
    from olf.common.profile import StageName
    from olf.infra.deployment.activation import provider_binding_digest

    return provider_binding_digest(contract, topology=_topology(contract), stage=StageName(stage))


def test_binding_digest_tracks_nested_contract_values() -> None:
    """Parsed contracts freeze nested bindings; hashing their field names hides a rebind."""
    contract = _fixture("aws-provider-contracts-v3.json")
    mutated = copy.deepcopy(contract)

    def rename(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, str) and "bronze" in value:
                    node[key] = value.replace("bronze", "other-bucket")
                else:
                    rename(value)

    rename(mutated["stages"]["dev"]["storage"])

    assert _binding(contract, "dev") != _binding(mutated, "dev")
    # A stage nothing touched must not be disturbed by another stage's rebind.
    assert _binding(contract, "prod") == _binding(mutated, "prod")


def test_binding_digest_is_stable_for_an_unchanged_contract() -> None:
    contract = _fixture("aws-provider-contracts-v3.json")

    assert _binding(contract, "dev") == _binding(copy.deepcopy(contract), "dev")


def test_stage_carries_its_contracted_code_locations() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    contract["stages"]["dev"]["orchestration"]["code_locations"] = [
        {"name": "sales", "definitions_module": "lakehouse_code.sales_definitions"},
        {"name": "finance", "definitions_module": "lakehouse_code.finance_definitions"},
    ]

    parsed = parse_provider_contracts(contract, _topology(contract))

    assert [(location.name, location.definitions_module) for location in parsed.for_stage("dev").code_locations] == [
        ("sales", "lakehouse_code.sales_definitions"),
        ("finance", "lakehouse_code.finance_definitions"),
    ]


def test_contract_emitted_before_the_field_resolves_the_merged_default() -> None:
    """A platform last applied before the field existed has a persisted 3.0.0 contract with
    no code_locations. Rejecting it would make a code commit demand a platform
    apply -- ADR 0002 keeps those two lifecycles apart -- so it resolves to the
    single merged location that state is actually running."""
    contract = _fixture("local-provider-contracts-v3.json")
    del contract["stages"]["dev"]["orchestration"]["code_locations"]

    jsonschema.validate(contract, SCHEMA)
    parsed = parse_provider_contracts(contract, _topology(contract))

    assert [(location.name, location.definitions_module) for location in parsed.for_stage("dev").code_locations] == [
        ("openlakeforge-dagster", "lakehouse_code.pipelines.definitions")
    ]


def test_a_contract_predating_the_field_still_builds_its_runtime_environment() -> None:
    """`olf infra deploy`'s artifacts phase reads the same contract; it must not start
    failing on Terraform state nobody has re-applied."""
    contract = _fixture("local-provider-contracts-v3.json")
    for stage in contract["stages"].values():
        del stage["orchestration"]["code_locations"]

    exports, _ = build_contract_env({}, contract, repo_root=REPO_ROOT, topology=_topology(contract), stage="dev")

    assert exports["OPENLAKEFORGE_CATALOG_NAME"] == "lakehouse_dev"


def test_a_contract_predating_the_field_still_digests_stably() -> None:
    """The resolved default is read through the property, never written back into
    the parsed binding, so a legacy contract keeps hashing to one value however
    often it is read -- a CLI upgrade alone does not move it."""
    contract = _fixture("aws-provider-contracts-v3.json")
    del contract["stages"]["dev"]["orchestration"]["code_locations"]

    assert _binding(contract, "dev") == _binding(copy.deepcopy(contract), "dev")


@pytest.mark.parametrize(
    ("code_locations", "match"),
    [
        ([], "must be a non-empty list"),
        ("openlakeforge-dagster", "must be a non-empty list"),
        ([{"name": "sales"}], r"code_locations\[0\] is missing required fields"),
        ([{"name": "sales", "definitions_module": "m", "port": 3030}], "contains unsupported fields"),
        # dagster-user-deployments names the Service after the deployment, so
        # a name the API server would reject is unusable as an in-cluster host.
        ([{"name": "Sales Domain", "definitions_module": "m"}], "must be an RFC 1035 label"),
        # A Service name may not start with a digit: DNS-1123 allows it, RFC 1035
        # does not, and the API server rejects it mid-rollout rather than here.
        ([{"name": "1sales", "definitions_module": "m"}], "must be an RFC 1035 label"),
        # `$` alone would match before a trailing newline and let it through.
        ([{"name": "sales\n", "definitions_module": "m"}], "must be an RFC 1035 label"),
        ([{"name": "sales", "definitions_module": "m\n"}], "must be a dotted Python module path"),
        ([{"name": "sales", "definitions_module": "lakehouse_code/definitions"}], "dotted Python module path"),
        (
            [
                {"name": "sales", "definitions_module": "a"},
                {"name": "sales", "definitions_module": "b"},
            ],
            "declares the code location 'sales' twice",
        ),
    ],
)
def test_malformed_code_locations_fail_closed(code_locations: object, match: str) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    contract["stages"]["dev"]["orchestration"]["code_locations"] = code_locations

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, _topology(contract))


def test_two_stages_may_reuse_one_code_location_name() -> None:
    """Each stage runs in its own namespace, so the same name is not the kind of
    collision a shared bucket or catalog identity is - and every root hands
    every stage the same default list."""
    contract = _fixture("local-provider-contracts-v3.json")

    parsed = parse_provider_contracts(contract, _topology(contract))

    assert [location.name for location in parsed.for_stage("dev").code_locations] == [
        location.name for location in parsed.for_stage("prod").code_locations
    ]


def test_renaming_a_code_location_moves_the_binding_digest() -> None:
    """Activation renders the user deployments from this list, so a rename has
    to force a rollout rather than leaving the previous Services in place."""
    contract = _fixture("aws-provider-contracts-v3.json")
    renamed = copy.deepcopy(contract)
    renamed["stages"]["dev"]["orchestration"]["code_locations"][0]["name"] = "sales"

    assert _binding(contract, "dev") != _binding(renamed, "dev")


def test_deployment_profile_name_mismatch_names_both_values() -> None:
    """The nightly full e2e failed on this check for eleven runs: `olf infra deploy
    --profile full` records the "legacy" shorthand topology while `olf infra e2e
    run` re-resolved the project profile. A message without the two names
    sends the reader to the CI log rather than to the two profiles that
    disagree."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["deployment"]["profile_name"] = "legacy"

    with pytest.raises(ProviderContractError) as excinfo:
        parse_provider_contracts(contract, topology)

    message = str(excinfo.value)
    assert "'legacy'" in message
    assert repr(topology.profile_name) in message


def test_deployment_region_mismatch_names_both_values() -> None:
    contract = _fixture("aws-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["deployment"]["region"] = "eu-west-9"

    with pytest.raises(ProviderContractError) as excinfo:
        parse_provider_contracts(contract, topology)

    message = str(excinfo.value)
    assert "'eu-west-9'" in message
    assert repr(topology.region) in message


def test_analytics_stages_are_tracked_separately_from_governed_stages() -> None:
    """Analytics and governance are independent per-stage capabilities
    (ADR 0011), so the dashboard roots OpenMetadata registers cannot be found
    by iterating the governed set. A stage with analytics and no governance
    owns the only `superset_<stage>` that exists; looping `governed_stages`
    for all three service types would skip it silently. See
    _synthetic_multi_capability_contract for why this input is built rather
    than read from a captured fixture."""
    contract = _synthetic_multi_capability_contract()
    topology = _topology(contract)

    parsed = parse_provider_contracts(contract, topology)

    analytics_only = set(parsed.analytics_stages) - set(parsed.governed_stages)
    assert analytics_only, (
        "the fixture no longer has an analytics stage without governance, so this "
        "test cannot show the two sets differ; pick another stage rather than deleting it."
    )
    for stage in analytics_only:
        reporting = parsed.analytics_stages[stage].reporting
        assert reporting is not None
        assert reporting["dashboard_service_name"] == f"superset_{stage.value}"


def test_local_access_routes_only_enabled_user_facing_services() -> None:
    """The captured local contract routes each stage's Dagster, the shared
    Trino and the apex portal, and nothing internal or disabled (no reporting, no governance)."""
    contract = _fixture("local-provider-contracts-v3.json")

    jsonschema.validate(contract, SCHEMA)
    parsed = parse_provider_contracts(contract, _topology(contract))

    routes = parsed.shared.values["access"]["routes"]
    assert {ref: route["url"] for ref, route in routes.items()} == {
        "shared/portal": "https://olf.localhost",
        "shared/query": "https://trino.olf.localhost",
        "stage/dev/orchestration": "https://dagster-dev.olf.localhost",
        "stage/prod/orchestration": "https://dagster-prod.olf.localhost",
    }
    assert {route["exposure"] for route in routes.values()} == {"user-facing"}


def _route(ref: str, url: str) -> dict:
    return {ref: {"url": url, "enabled": True, "exposure": "user-facing"}}


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        # Internal endpoints cannot be published to users, by contract.
        (
            lambda access: access["routes"].update(_route("shared/metadata_database", "https://pg.olf.localhost")),
            "internal endpoint",
        ),
        (
            lambda access: access["routes"].update(_route("shared/ops_storage", "https://s3.olf.localhost")),
            "internal endpoint",
        ),
        # A disabled capability (no reporting on this fixture) has no service to route.
        (
            lambda access: access["routes"].update(_route("stage/dev/reporting", "https://superset-dev.olf.localhost")),
            "does not resolve",
        ),
        (
            lambda access: access["routes"].update(_route("stage/dev/code-server", "https://code-dev.olf.localhost")),
            "does not resolve",
        ),
        (lambda access: access.pop("tls"), "declared together"),
        (lambda access: access.__setitem__("base_domain", "olf.example.com"), "does not match the profile"),
        (lambda access: access.__setitem__("tls", "external"), "must match the profile"),
        (
            lambda access: access["routes"]["stage/dev/orchestration"].__setitem__(
                "url", "http://dagster-dev.olf.localhost"
            ),
            "must be https",
        ),
        (
            lambda access: access["routes"]["stage/dev/orchestration"].__setitem__(
                "url", "https://dagster.example.com"
            ),
            "must be https",
        ),
        (
            lambda access: access["routes"].update(
                {
                    "shared/catalog_service": {
                        "url": "https://trino.olf.localhost",
                        "enabled": True,
                        "exposure": "internal",
                    }
                }
            ),
            "already routed",
        ),
        (lambda access: access["routes"]["shared/query"].__setitem__("exposure", "public"), "exposure must be"),
        (
            lambda access: [access.pop(field) for field in ("base_domain", "tls", "tls_mode", "routes")],
            "access.ingress requires",
        ),
        (
            lambda access: access["routes"]["shared/query"].__setitem__("url", "https://DAGSTER.dev.olf.localhost:443"),
            "must be https",
        ),
        (
            lambda access: access["routes"]["shared/query"].__setitem__(
                "url", "https://dagster-dev.olf.localhost/trino"
            ),
            "must be https",
        ),
        (
            lambda access: access["routes"].update(
                {
                    "shared/catalog_service": {
                        "url": "https://TRINO.olf.localhost",
                        "enabled": True,
                        "exposure": "internal",
                    }
                }
            ),
            "already routed",
        ),
        # A stage route carries its own stage label; a shared route carries none.
        (
            lambda access: access["routes"]["stage/dev/orchestration"].__setitem__(
                "url", "https://dagster-prod.olf.localhost"
            ),
            "must be https",
        ),
        (
            lambda access: access["routes"]["stage/dev/orchestration"].__setitem__(
                "url", "https://dagster.olf.localhost"
            ),
            "must be https",
        ),
        (
            lambda access: access["routes"]["shared/query"].__setitem__("url", "https://trino.dev.olf.localhost"),
            "must be https",
        ),
        (
            lambda access: access["routes"]["shared/query"].__setitem__("url", "https://bad_host.olf.localhost"),
            "must be https",
        ),
        (
            lambda access: access["routes"]["shared/query"].__setitem__("url", "https://a..olf.localhost"),
            "must be https",
        ),
        (
            lambda access: access["routes"].update(
                {"shared/secrets": {"url": "https://vault.olf.localhost", "enabled": True, "exposure": "internal"}}
            ),
            "does not resolve",
        ),
        # The portal is the apex route; every other shared route sits under it.
        (
            lambda access: access["routes"]["shared/portal"].__setitem__("url", "https://portal.olf.localhost"),
            "must be https://olf.localhost",
        ),
        (
            lambda access: access["routes"]["shared/query"].__setitem__("url", "https://olf.localhost"),
            "must be https://<service>",
        ),
        (lambda access: access["routes"]["shared/query"].__setitem__("enabled", "yes"), "enabled must be"),
        (lambda access: access.__setitem__("tls_mode", "passthrough"), "tls_mode must be one of"),
        (lambda access: access.__setitem__("tls_mode", ["ingress-terminated"]), "tls_mode"),
    ],
)
def test_access_ingress_contract_fails_closed(mutate, match: str) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    mutate(contract["shared"]["access"])

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        # A user-facing route left out of the perimeter is an open door.
        (lambda perimeter: perimeter["protected_routes"].remove("shared/query"), "must be exactly"),
        (lambda perimeter: perimeter["protected_routes"].append("shared/identity"), "never behind the perimeter"),
        (lambda perimeter: perimeter.__setitem__("enabled", False), "must be exactly \\[\\]"),
        (lambda perimeter: perimeter.__setitem__("enabled", "yes"), "enabled must be a boolean"),
        (lambda perimeter: perimeter.pop("callback_url"), "callback_url"),
        (lambda perimeter: perimeter.__setitem__("callback_url", "http://oauth2.olf.localhost/x"), "callback_url"),
    ],
)
def test_perimeter_contract_fails_closed(mutate, match: str) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    mutate(contract["shared"]["access"]["perimeter"])

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def _drop_identity_roles(contract: dict) -> None:
    del contract["shared"]["identity"]["roles"]


def _data_access(contract: dict) -> dict:
    return contract["shared"]["identity"]["roles"]["data_access"]


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (_drop_identity_roles, "missing required field 'roles'"),
        (
            lambda contract: contract["shared"]["identity"]["roles"]["grants"]["query"].__setitem__("guest", "yes"),
            "unknown role 'guest'",
        ),
        (
            lambda contract: contract["shared"]["identity"]["roles"]["grants"].__setitem__("portal", {"viewer": "x"}),
            "unknown service 'portal'",
        ),
        (
            # analyst holds a grant its superior data-engineer lacks.
            lambda contract: contract["shared"]["identity"]["roles"]["grants"].__setitem__(
                "query", {"platform-admin": "yes", "analyst": "yes"}
            ),
            "query is not monotonic",
        ),
        (
            lambda contract: contract["shared"]["identity"]["roles"]["grants"]["reporting"].__setitem__(
                "analyst", "Admin"
            ),
            "differs from release/identity-roles.yaml",
        ),
        (
            lambda contract: contract["shared"]["identity"]["roles"]["precedence"].append(["viewer"]),
            "precedence entry must be a non-empty string",
        ),
        (
            lambda contract: contract["shared"]["identity"]["roles"]["precedence"].append("auditor"),
            "differs from release/identity-roles.yaml",
        ),
        (
            lambda contract: contract["shared"]["identity"]["roles"].pop("data_access"),
            "missing required fields \\['data_access'\\]",
        ),
        (
            lambda contract: _data_access(contract).__setitem__("guest", {"prod": {"gold": "read"}}),
            "data_access names unknown role 'guest'",
        ),
        (
            lambda contract: _data_access(contract)["viewer"].__setitem__("staging", {"gold": "read"}),
            "data_access.viewer names unknown stage 'staging'",
        ),
        (
            lambda contract: _data_access(contract)["viewer"].__setitem__("prod", {"platinum": "read"}),
            "data_access.viewer.prod names unknown layer 'platinum'",
        ),
        (
            lambda contract: _data_access(contract)["viewer"].__setitem__("prod", {"gold": "own"}),
            "data_access.viewer.prod.gold must be read or write",
        ),
        (
            lambda contract: _data_access(contract)["viewer"].__setitem__("prod", {"gold": ["read"]}),
            "data_access.viewer.prod.gold must be read or write",
        ),
        (
            lambda contract: _data_access(contract)["data-engineer"].__setitem__(
                "prod", {"bronze": "read", "silver": "read", "gold": "read"}
            ),
            "names bronze.*#966",
        ),
        (
            # Silver alone is no catalog role Polaris can express.
            lambda contract: _data_access(contract)["data-engineer"].__setitem__("prod", {"silver": "read"}),
            "data_access.data-engineer.prod must be every layer write, every layer read, or gold read alone",
        ),
        (
            # viewer reads DEV Gold, which analyst above it may not.
            lambda contract: (
                _data_access(contract)["analyst"].pop("dev"),
                _data_access(contract)["viewer"].__setitem__("dev", {"gold": "read"}),
            ),
            "not monotonic: 'viewer' reaches dev gold further than 'analyst'",
        ),
        (
            lambda contract: _data_access(contract)["data-engineer"].__setitem__(
                "prod", {"silver": "write", "gold": "write"}
            ),
            "differs from release/identity-roles.yaml",
        ),
    ],
)
def test_identity_roles_fail_closed_unless_they_equal_the_release_role_model(mutate, match: str) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    mutate(contract)

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def test_identity_roles_fail_closed_when_the_release_role_model_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    monkeypatch.setenv("OLF_DISTRIBUTION_ROOT", str(tmp_path))

    with pytest.raises(ProviderContractError, match="cannot read the canonical role model"):
        parse_provider_contracts(contract, topology)


def _oidc_contract(name: str) -> dict:
    contract = _fixture("local-provider-contracts-v3.json")
    identity = contract["shared"]["identity"]
    identity.update(json.loads((FIXTURES / f"identity-oidc-{name}.json").read_text()))
    return contract


_OIDC_FIXTURES = sorted(p.stem.removeprefix("identity-oidc-") for p in FIXTURES.glob("identity-oidc-*.json"))


_EXTERNAL_IDENTITY = {
    "issuer": "external",
    "issuer_url": "https://login.example.com/",
    "role_claim": "groups",
    "role_mapping": {"platform-admin": ["olf-admins"]},
}

_GITHUB_IDENTITY = {
    "issuer": "github",
    "github": {
        "organization": "OpenLakeForge",
        "teams": {
            "platform-admin": ["olf-platform-admins"],
            "data-engineer": ["olf-data-engineers"],
            "analyst": ["olf-analysts"],
            "viewer": ["olf-viewers"],
        },
        "oauth_app_secret_ref": {"name": "github-oauth-app"},
    },
}


@pytest.mark.parametrize("name", _OIDC_FIXTURES)
def test_identity_oidc_accepts_every_adapter_fixture(name: str) -> None:
    contract = _oidc_contract(name)
    shared = contract["shared"]["identity"]
    # Dex serves `github`; any other adapter needs an external spec.
    external = (
        _GITHUB_IDENTITY
        if name == "dex"
        else {
            "issuer": "external",
            "issuer_url": shared["issuer_url"],
            "role_claim": shared["role_claim"],
            "role_mapping": shared["role_mapping"],
            "client_ids": {n: c["client_id"] for n, c in shared["clients"].items()},
        }
    )
    parsed = parse_provider_contracts(contract, _topology(contract, external))

    # Conformance: every issuer satisfies the same consumer-facing surface.
    identity = parsed.shared.values["identity"]
    assert {"issuer_url", "role_claim", "role_mapping", "clients"} <= set(identity)
    assert set(identity["clients"]) == {"perimeter", "superset", "openmetadata", "olf-cli"}
    assert identity["role_claim"] == json.loads((FIXTURES / f"identity-oidc-{name}.json").read_text())["role_claim"]
    assert _hcl.secret_value_fields(contract) == []
    jsonschema.validate(contract, SCHEMA)


def test_an_external_issuer_has_no_internal_url() -> None:
    contract = _oidc_contract("cognito")
    shared = contract["shared"]["identity"]
    external = {
        "issuer": "external",
        "issuer_url": shared["issuer_url"],
        "role_claim": shared["role_claim"],
        "role_mapping": shared["role_mapping"],
        "client_ids": {n: c["client_id"] for n, c in shared["clients"].items()},
    }
    parse_provider_contracts(contract, _topology(contract, external))  # absent is fine
    shared["internal_url"] = None
    parse_provider_contracts(contract, _topology(contract, external))  # null is how the local root emits it
    shared["internal_url"] = "http://idp.internal:8080"
    with pytest.raises(ProviderContractError, match="only for an issuer OpenLakeForge deploys"):
        parse_provider_contracts(contract, _topology(contract, external))


def test_identity_oidc_adapter_must_correlate_with_the_profiles_issuer() -> None:
    cognito = _oidc_contract("cognito")
    with pytest.raises(ProviderContractError, match="dex adapter when spec.identity is github"):
        parse_provider_contracts(cognito, _topology(cognito, _GITHUB_IDENTITY))


def test_identity_oidc_dex_mapping_must_match_the_profiles_github_teams() -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["identity"]["role_mapping"]["viewer"] = ["openlakeforge:somebody-else"]
    with pytest.raises(ProviderContractError, match="must match the profile's"):
        parse_provider_contracts(contract, _topology(contract, _GITHUB_IDENTITY))


def test_identity_oidc_must_match_the_profiles_external_identity() -> None:
    contract = _oidc_contract("cognito")
    shared = contract["shared"]["identity"]
    external = {
        "issuer": "external",
        "issuer_url": shared["issuer_url"],
        "role_claim": shared["role_claim"],
        "role_mapping": {role: list(values) for role, values in shared["role_mapping"].items()},
        "client_ids": {n: c["client_id"] for n, c in shared["clients"].items()},
    }
    parse_provider_contracts(contract, _topology(contract, external))

    for field, other in (
        ("issuer_url", "https://other.example.com/t"),
        ("role_claim", "other"),
        ("role_mapping", {"viewer": ["x"]}),
    ):
        with pytest.raises(ProviderContractError, match="must match the profile's external"):
            parse_provider_contracts(contract, _topology(contract, {**external, field: other}))

    ids = external["client_ids"]
    with pytest.raises(ProviderContractError, match="client_id must match"):
        parse_provider_contracts(contract, _topology(contract, {**external, "client_ids": {**ids, "superset": "x"}}))

    with pytest.raises(ProviderContractError, match="olf-cli.client_id must match"):
        parse_provider_contracts(contract, _topology(contract, {**external, "client_ids": {**ids, "olf-cli": "stale"}}))
    without_cli = {n: v for n, v in ids.items() if n != "olf-cli"}
    with pytest.raises(ProviderContractError, match="olf-cli.client_id must match"):
        parse_provider_contracts(contract, _topology(contract, {**external, "client_ids": without_cli}))

    local = _fixture("local-provider-contracts-v3.json")
    with pytest.raises(ProviderContractError, match="external spec.identity"):
        parse_provider_contracts(local, _topology(local, external))


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda i: i["capabilities"].__setitem__("sso", True), "capabilities.sso"),
        (lambda i: i["role_mapping"].__setitem__("guest", ["x"]), "unknown role 'guest'"),
        (lambda i: i["role_mapping"].__setitem__("viewer", []), "non-empty list"),
        (lambda i: i.__setitem__("role_mapping", {}), "at least one canonical role"),
        (
            lambda i: i.__setitem__("role_mapping", {"viewer": ["g"], "platform-admin": ["g"]}),
            "more than one role",
        ),
        (lambda i: i.__setitem__("issuer_url", "https://idp.example/[realm]"), "outside the host"),
        (lambda i: i["clients"].pop("superset"), "missing required fields"),
        (lambda i: i["clients"].pop("olf-cli"), "missing required fields"),
        (lambda i: i["clients"]["olf-cli"].__setitem__("secret_ref", {"name": "s", "key": "k"}), "unsupported fields"),
        (lambda i: i["clients"].__setitem__("cli", {"client_id": "cli"}), "unsupported fields"),
        (lambda i: i["clients"]["superset"].__setitem__("client_secret", "hunter2"), "unsupported fields"),
        (lambda i: i["clients"]["superset"].__setitem__("secret_ref", "hunter2"), "secret_ref must be an object"),
        (lambda i: i["clients"]["superset"]["secret_ref"].pop("key"), "missing required fields"),
        (lambda i: i.__setitem__("issuer_url", "http://auth.example.com"), "an https URL"),
        (lambda i: i.__setitem__("issuer_url", "https://auth.example.com/t?realm=x"), "no query or fragment"),
        (lambda i: i.__setitem__("issuer_url", "https://auth.example.com/t#f"), "no query or fragment"),
        (lambda i: i.__setitem__("internal_url", "ftp://dex.olf-system.svc:5556"), "internal_url must be"),
        (lambda i: i.__setitem__("internal_url", "http://dex.olf-system.svc:5556/?x=1"), "no query or fragment"),
        (lambda i: i.pop("role_claim"), "identity.oidc requires"),
        (lambda i: i.__setitem__("implementation", "identity.local_development_credentials"), "require implementation"),
    ],
)
def test_identity_oidc_fails_closed(mutate, match: str) -> None:
    contract = _oidc_contract("dex")
    mutate(contract["shared"]["identity"])

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize(
    "issuer_url", ["https://idp.example/a b", "https://idp.example/a\tb", "https://idp.example/a\x00b"]
)
def test_issuer_url_rejects_whitespace(issuer_url: str) -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["identity"]["issuer_url"] = issuer_url
    with pytest.raises(ProviderContractError, match="whitespace or control"):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize(
    "issuer_url",
    ["https://idp.example/<a>", 'https://idp.example/"', "https://idp.example/a\\b", "https://idp.example/%ZZ"],
)
def test_issuer_url_rejects_non_uri_characters(issuer_url: str) -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["identity"]["issuer_url"] = issuer_url
    with pytest.raises(ProviderContractError, match="RFC 3986"):
        parse_provider_contracts(contract, _topology(contract))


def test_secret_ref_name_rejects_label_over_63() -> None:
    contract = _oidc_contract("dex")
    client = next(iter(contract["shared"]["identity"]["clients"].values()))
    client["secret_ref"]["name"] = "a" * 64 + ".b"
    with pytest.raises(ProviderContractError, match="valid Kubernetes Secret name"):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "Bad_Name"),
        ("name", "-lead"),
        ("name", "a" * 254),
        ("key", "has space"),
        ("key", ".."),
        ("key", "."),
        ("key", "k" * 254),
    ],
)
def test_identity_oidc_secret_ref_must_be_kubernetes_valid(field: str, value: str) -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["identity"]["clients"]["superset"]["secret_ref"][field] = value
    with pytest.raises(ProviderContractError, match="valid Kubernetes Secret"):
        parse_provider_contracts(contract, _topology(contract))
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(contract, SCHEMA)


def test_malformed_issuer_authority_is_a_contract_error() -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["identity"]["issuer_url"] = "https://[bad]/"
    with pytest.raises(ProviderContractError, match="not a valid URI"):
        parse_provider_contracts(contract, _topology(contract))


def test_issuer_url_requires_a_host() -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["identity"]["issuer_url"] = "https://:443/"
    with pytest.raises(ProviderContractError, match="with a host"):
        parse_provider_contracts(contract, _topology(contract))


def _quickstart_contract() -> dict:
    """The local fixture as a profile with no spec.access or spec.identity emits it: roles only, no routes."""
    contract = _fixture("local-provider-contracts-v3.json")
    shared = contract["shared"]
    shared["access"] = {"ref": "shared/access", "implementation": "access.port_forward"}
    shared["identity"] = {
        "ref": "shared/identity",
        "implementation": "identity.none",
        "roles": shared["identity"]["roles"],
    }
    del shared["portal"]
    return contract


def test_a_quickstart_contract_parses_with_roles_but_no_routes_issuer_or_perimeter() -> None:
    contract = _quickstart_contract()

    parsed = parse_provider_contracts(contract, _topology(contract))

    assert "routes" not in parsed.shared.values["access"]
    assert "roles" in parsed.shared.values["identity"]


def test_a_contract_with_ingress_needs_the_profile_to_declare_access() -> None:
    contract = _quickstart_contract()
    contract["shared"]["access"] = _fixture("local-provider-contracts-v3.json")["shared"]["access"]

    with pytest.raises(ProviderContractError, match="profile has no spec.access"):
        parse_provider_contracts(contract, _topology(_quickstart_contract()))


def test_an_oidc_issuer_needs_the_profile_to_declare_identity() -> None:
    contract = _quickstart_contract()
    contract["shared"]["identity"] = _fixture("local-provider-contracts-v3.json")["shared"]["identity"] | {
        "implementation": "identity.oidc"
    }

    with pytest.raises(ProviderContractError, match="declares no spec.identity"):
        parse_provider_contracts(contract, _topology(_quickstart_contract()))


def _plain_http(contract: dict) -> dict:
    """The local fixture as `tls: none` renders it: http routes and callback, tls_mode none."""
    access = contract["shared"]["access"]
    access["tls"] = "none"
    access["tls_mode"] = "none"
    for route in access["routes"].values():
        route["url"] = route["url"].replace("https://", "http://")
    perimeter = access["perimeter"]
    perimeter["callback_url"] = perimeter["callback_url"].replace("https://", "http://")
    identity = contract["shared"]["identity"]
    identity["issuer_url"] = identity["issuer_url"].replace("https://", "http://")
    return contract


def test_plain_http_access_contract_is_accepted_with_tls_none() -> None:
    contract = _plain_http(_oidc_contract("dex"))

    parsed = parse_provider_contracts(contract, _topology(contract, access={"tls": "none"}))

    access = parsed.shared.values["access"]
    assert access["tls_mode"] == "none"
    assert all(route["url"].startswith("http://") for route in access["routes"].values())
    assert parsed.shared.values["identity"]["issuer_url"].startswith("http://")


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (
            lambda access: access["routes"]["shared/query"].__setitem__("url", "https://trino.olf.localhost"),
            "must be http",
        ),
        (
            lambda access: access["perimeter"].__setitem__("callback_url", "https://oauth2.olf.localhost/x"),
            "callback_url",
        ),
        (lambda access: access.__setitem__("tls_mode", "ingress-terminated"), "tls_mode must be 'none'"),
    ],
)
def test_plain_http_access_contract_fails_closed(mutate, match: str) -> None:
    contract = _plain_http(_oidc_contract("dex"))
    topology = _topology(contract, access={"tls": "none"})
    mutate(contract["shared"]["access"])

    with pytest.raises(ProviderContractError, match=match):
        parse_provider_contracts(contract, topology)


def test_local_only_is_an_optional_boolean_on_the_access_contract() -> None:
    contract = _plain_http(_oidc_contract("dex"))
    topology = _topology(contract, access={"tls": "none"})
    parse_provider_contracts(contract, topology)

    contract["shared"]["access"]["local_only"] = True
    assert parse_provider_contracts(contract, topology).shared.values["access"]["local_only"] is True

    contract["shared"]["access"]["local_only"] = "yes"
    with pytest.raises(ProviderContractError, match="local_only must be a boolean"):
        parse_provider_contracts(contract, topology)


def test_tls_mode_none_is_rejected_with_a_tls_issuer() -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["access"]["tls_mode"] = "none"

    with pytest.raises(ProviderContractError, match="tls_mode must be 'ingress-terminated'"):
        parse_provider_contracts(contract, _topology(contract))


def test_a_contract_in_state_with_the_v1alpha1_issuer_key_is_still_read() -> None:
    contract = _oidc_contract("dex")
    access = contract["shared"]["access"]
    access["issuer"] = access.pop("tls")

    assert parse_provider_contracts(contract, _topology(contract)) is not None


def test_external_tls_is_edge_terminated_with_https_routes() -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["access"]["tls"] = "external"
    contract["shared"]["access"]["tls_mode"] = "edge-terminated"
    topology = replace(_topology(contract), access=AccessSpec("olf.localhost", "external"))

    assert parse_provider_contracts(contract, topology) is not None
    contract["shared"]["access"]["tls_mode"] = "ingress-terminated"
    with pytest.raises(ProviderContractError, match="tls_mode must be 'edge-terminated'"):
        parse_provider_contracts(contract, topology)


def test_acme_tls_is_ingress_terminated() -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["access"]["tls"] = "acme"
    topology = replace(_topology(contract), access=AccessSpec("olf.localhost", "acme"))

    assert parse_provider_contracts(contract, topology) is not None


def test_an_http_issuer_url_is_rejected_unless_the_issuer_is_none() -> None:
    contract = _oidc_contract("dex")
    contract["shared"]["identity"]["issuer_url"] = contract["shared"]["identity"]["issuer_url"].replace("https", "http")

    with pytest.raises(ProviderContractError, match="must be an https URL"):
        parse_provider_contracts(contract, _topology(contract))


@pytest.mark.parametrize(
    "field",
    [{"tls_port": "8443"}, {"ca_configmap_name": "ca"}, {"credential_secret_name": "trino-credential"}],
    ids=lambda field: next(iter(field)),
)
def test_a_stage_query_carries_no_trino_tls_or_password_fields(field: dict[str, str]) -> None:
    """Trino takes no password and serves no HTTPS (ADR 0016): the fields that configured them are unknown keys."""
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    contract["stages"]["dev"]["query"].update(field)
    unknown = rf"stages\.dev\.query contains unsupported fields \['{next(iter(field))}'\]"

    with pytest.raises(ProviderContractError, match=unknown):
        parse_provider_contracts(contract, topology)


def test_artifact_registry_keeps_the_existing_binding_fields() -> None:
    document = _fixture("local-provider-contracts-v3.json")
    document["shared"]["artifact_registry"].update(
        endpoint="https://registry.example.org",
        bucket_name="bucket",
        artifact_base_uri="s3://bucket",
        access_mode="private",
        local_upload_access_mode="private",
    )

    jsonschema.validate(document, SCHEMA)
    parse_provider_contracts(document, _topology(document))


@pytest.mark.parametrize("repository", ["localhost:5001/project-code", "registry.example.org/team/code"])
def test_artifact_registry_can_offer_a_provider_owned_repository(repository: str) -> None:
    document = _fixture("local-provider-contracts-v3.json")
    document["shared"]["artifact_registry"]["image_repository"] = repository

    jsonschema.validate(document, SCHEMA)
    parsed = parse_provider_contracts(document, _topology(document))

    assert parsed.shared.values["artifact_registry"]["image_repository"] == repository


@pytest.mark.parametrize(
    "repository",
    [
        "",
        "https://registry.example.org/code",
        "registry.example.org/code:latest",
        "registry.example.org/code@sha256:" + "a" * 64,
        "user:password@registry.example.org/code",
        "team/code",
        42,
    ],
)
def test_artifact_registry_rejects_an_ambiguous_or_credentialed_repository(repository: object) -> None:
    document = _fixture("local-provider-contracts-v3.json")
    document["shared"]["artifact_registry"]["image_repository"] = repository

    with pytest.raises(ProviderContractError, match="artifact_registry.image_repository"):
        parse_provider_contracts(document, _topology(document))


@pytest.mark.parametrize("fixture", ["local-provider-contracts-v3.json", "azure-provider-contracts-v3.json"])
def test_a_seaweedfs_stage_without_sts_is_refused(fixture: str) -> None:
    """A store with STS keeps the keyless engine; dropping `sts_endpoint` must not silently turn on keyed mode."""
    contract = _fixture(fixture)
    topology = _topology(contract)
    del contract["stages"]["dev"]["storage"]["sts_endpoint"]

    with pytest.raises(
        ProviderContractError, match=r"stages\.dev\.storage has no sts_endpoint.*s3_compatible\.generic"
    ):
        parse_provider_contracts(contract, topology)


@pytest.mark.parametrize("fixture", ["local-provider-contracts-v3.json", "azure-provider-contracts-v3.json"])
def test_a_polaris_stage_with_sts_and_no_endpoint_is_refused(fixture: str) -> None:
    """Bootstrap reads `storage.endpoint` to build the catalog's STS settings, so the parser must require it."""
    contract = _fixture(fixture)
    topology = _topology(contract)
    del contract["stages"]["dev"]["storage"]["endpoint"]

    with pytest.raises(ProviderContractError, match=r"stages\.dev\.storage declares sts_endpoint.*endpoint"):
        parse_provider_contracts(contract, topology)


def test_the_generic_s3_adapter_without_sts_is_keyed_mode() -> None:
    contract = _generic_local_contract()
    for field in ("sts_endpoint", "sts_role_arn"):
        del contract["stages"]["dev"]["storage"][field]

    jsonschema.validate(contract, SCHEMA)  # what `storage_sts = false` in the local root emits
    parsed = parse_provider_contracts(contract, _topology(contract))

    storage = parsed.for_stage("dev").storage
    assert "sts_endpoint" not in storage
    assert storage["credentials_secret_name"]


@pytest.mark.parametrize("fixture", ["local-provider-contracts-v3.json", "_generic"])
def test_a_role_arn_must_be_a_string_for_every_storage(fixture: str) -> None:
    contract = _generic_local_contract() if fixture == "_generic" else _fixture(fixture)
    contract["stages"]["dev"]["storage"]["sts_role_arn"] = 7

    with pytest.raises(ProviderContractError, match=r"stages\.dev\.storage\.sts_role_arn"):
        parse_provider_contracts(contract, _topology(contract))


def test_a_contract_without_the_portal_parses_when_the_perimeter_lists_the_same_routes() -> None:
    contract = _fixture("local-provider-contracts-v3.json")
    topology = _topology(contract)
    del contract["shared"]["portal"]
    access = contract["shared"]["access"]
    del access["routes"]["shared/portal"]
    access["perimeter"]["protected_routes"].remove("shared/portal")

    parse_provider_contracts(contract, topology)

    # An ingress-only route in protected_routes is not a contract route, so the reader rejects it.
    access["perimeter"]["protected_routes"].append("shared/root")
    with pytest.raises(ProviderContractError, match="must be exactly"):
        parse_provider_contracts(contract, topology)
