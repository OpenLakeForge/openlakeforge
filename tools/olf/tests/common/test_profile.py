from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest
import yaml

import olf.common.profile as profile_module
from olf.common.profile import (
    AWS_BUCKET_PREFIX_MAX_LENGTH,
    AWS_BUCKET_SUFFIX_LENGTH,
    BUCKET_LAYERS,
    BUCKET_PREFIX_MAX_LENGTH,
    AccessSpec,
    AcmeDns01Spec,
    ComputeEngine,
    DeploymentProfileError,
    NodesSpec,
    Preset,
    Provider,
    QueryEngine,
    ResolvedProject,
    Size,
    StageName,
    StateStore,
    bucket_name,
    legacy_single_stage_topology,
    load_deployment_profile,
    resolve_project,
    resolve_topology,
    validate_deployment_profile,
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "profiles"
SCHEMAS = Path(__file__).resolve().parents[4] / "docs" / "schema"
AWS_S3_MODULE = Path(__file__).resolve().parents[4] / "infra" / "terraform" / "modules" / "storage" / "aws-s3"


def _load_fixture(name: str) -> dict:
    return yaml.safe_load((FIXTURES / name).read_text())


def test_load_deployment_profile_parses_the_repo_root_profile() -> None:
    repo_root = Path(__file__).resolve().parents[4]

    profile = load_deployment_profile(repo_root / "openlakeforge.yaml")

    assert profile.name == "openlakeforge"
    assert profile.provider.type == Provider.LOCAL
    assert profile.preset == Preset.SLIM
    assert len(profile.stages) == 1
    assert profile.stage(StageName.DEV) is not None
    assert profile.stage(StageName.DEV).enabled is True


def test_valid_slim_local_profile_resolves_dev_only_with_no_capabilities() -> None:
    profile = validate_deployment_profile(_load_fixture("valid_slim_local.yaml"))
    topology = resolve_topology(profile)

    assert topology.provider == Provider.LOCAL
    assert topology.region is None
    assert topology.preset == Preset.SLIM

    dev = topology.stage(StageName.DEV)
    assert dev.enabled is True
    assert dev.capabilities.analytics is False
    assert dev.capabilities.governance is False

    for stage_name in (StageName.UAT, StageName.PROD):
        stage = topology.stage(stage_name)
        assert stage.enabled is False
        assert stage.capabilities.analytics is False
        assert stage.capabilities.governance is False


def test_valid_full_aws_profile_applies_preset_defaults_and_explicit_overrides() -> None:
    profile = validate_deployment_profile(_load_fixture("valid_full_aws_with_uat_prod.yaml"))
    topology = resolve_topology(profile)

    assert topology.provider == Provider.AWS
    assert topology.region == "eu-west-3"
    assert topology.preset == Preset.FULL

    # dev/uat wrote no capabilities -> the 'full' preset default applies.
    for stage_name in (StageName.DEV, StageName.UAT):
        stage = topology.stage(stage_name)
        assert stage.enabled is True
        assert stage.capabilities.analytics is True
        assert stage.capabilities.governance is True

    # prod explicitly overrides governance -> explicit wins over the preset.
    prod = topology.stage(StageName.PROD)
    assert prod.enabled is True
    assert prod.capabilities.analytics is True
    assert prod.capabilities.governance is False


def test_disabled_stage_forces_capabilities_false_even_if_written_true() -> None:
    document = _load_fixture("valid_full_aws_with_uat_prod.yaml")
    document["spec"]["stages"]["uat"] = {"enabled": False, "capabilities": {"analytics": True, "governance": True}}
    profile = validate_deployment_profile(document)

    topology = resolve_topology(profile)

    uat = topology.stage(StageName.UAT)
    assert uat.enabled is False
    assert uat.capabilities.analytics is False
    assert uat.capabilities.governance is False


def test_missing_stage_resolves_disabled_and_prod_is_never_implicit() -> None:
    profile = validate_deployment_profile(_load_fixture("valid_slim_local.yaml"))

    topology = resolve_topology(profile)

    assert topology.stage(StageName.PROD).enabled is False


def test_render_json_is_stable_across_repeated_resolutions() -> None:
    profile = validate_deployment_profile(_load_fixture("valid_full_aws_with_uat_prod.yaml"))

    first = resolve_topology(profile).render_json()
    second = resolve_topology(profile).render_json()

    assert first == second


@pytest.mark.parametrize(
    ("provider", "adapters"),
    [
        (
            "local",
            {
                "cluster": "kind",
                "storage": "seaweedfs",
                "catalog": "polaris",
                "metadata_database": "postgresql",
                "state": "local",
            },
        ),
        ("aws", {"cluster": "eks", "storage": "s3", "catalog": "glue", "metadata_database": "rds", "state": "local"}),
        (
            "azure",
            {
                "cluster": "aks",
                "storage": "seaweedfs",
                "catalog": "polaris",
                "metadata_database": "postgresql",
                "state": "local",
            },
        ),
        (
            "scaleway",
            {
                "cluster": "kapsule",
                "storage": "s3_compatible",
                "catalog": "polaris",
                "metadata_database": "postgresql",
                "state": "s3",
            },
        ),
        (
            "ovhcloud",
            {
                "cluster": "mks",
                "storage": "s3_compatible",
                "catalog": "polaris",
                "metadata_database": "postgresql",
                "state": "s3",
            },
        ),
    ],
)
def test_provider_defaults_can_be_named_explicitly_without_changing_topology(provider, adapters, tmp_path) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"]["type"] = provider
    if provider != "local":
        document["spec"]["provider"]["region"] = "GRA11"
    omitted = resolve_topology(validate_deployment_profile(document))
    for capability, adapter in adapters.items():
        document["spec"][capability] = {"backend" if capability == "state" else "adapter": adapter}

    explicit = resolve_topology(validate_deployment_profile(document))

    assert explicit == omitted
    assert json.loads(explicit.render_json())["adapters"] == adapters
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("capability", "selection", "tracker"),
    [
        ("cluster", "existing", "existing Kubernetes"),
        ("storage", "s3_compatible", "external S3-compatible storage"),
        ("catalog", "glue", "#681"),
        ("metadata_database", "external", "#335"),
        ("state", "kubernetes", "Terraform backends"),
        ("state", "s3", "Terraform backends"),
    ],
)
def test_unimplemented_adapters_fail_with_tracking_issue(capability, selection, tracker, tmp_path) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    field = "backend" if capability == "state" else "adapter"
    document["spec"][capability] = {field: selection}

    with pytest.raises(DeploymentProfileError, match=rf"spec\.{capability}\.{field}.*{tracker}"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize("capability", ["cluster", "storage", "catalog", "metadata_database", "state"])
@pytest.mark.parametrize("value", [None, "default", {"endpoint": "https://storage.example"}, {"adapter": None}])
def test_adapter_blocks_reject_malformed_or_unimplemented_configuration(capability, value, tmp_path) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"][capability] = value

    with pytest.raises(DeploymentProfileError, match=rf"spec\.{capability}"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_storage_adapter_preserves_sizing(tmp_path) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["storage"] = {"adapter": "seaweedfs", "size": "medium"}

    assert resolve_topology(validate_deployment_profile(document)).storage_size == Size.MEDIUM
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("fixture_name", "match"),
    [
        ("invalid_unsupported_api_version.yaml", "unsupported apiVersion"),
        ("invalid_unknown_envelope_field.yaml", "must not contain"),
        ("invalid_unknown_stage.yaml", "unknown stage"),
        ("invalid_no_stage_enabled.yaml", "at least one stage must be enabled"),
        ("invalid_prod_without_dev.yaml", "cannot be enabled while 'dev' is disabled"),
        ("invalid_local_with_region.yaml", "region must not be set"),
        ("invalid_unknown_provider_type.yaml", "spec.provider.type must be one of"),
        ("invalid_onprem_without_context.yaml", "spec.provider.cluster must be an object"),
        ("invalid_local_with_cluster_context.yaml", "spec.provider.cluster is only valid"),
        ("invalid_local_with_null_cluster.yaml", "spec.provider.cluster is only valid"),
        ("invalid_unknown_capability_field.yaml", "must not contain"),
    ],
)
def test_validate_deployment_profile_rejects_every_illegal_shape(fixture_name: str, match: str) -> None:
    document = _load_fixture(fixture_name)

    with pytest.raises(DeploymentProfileError, match=match):
        validate_deployment_profile(document)


def test_an_onprem_profile_resolves_its_cluster_context_and_the_existing_adapter() -> None:
    topology = resolve_topology(validate_deployment_profile(_load_fixture("valid_slim_onprem.yaml")))

    assert topology.provider.value == "onprem"
    assert topology.cluster_context == "k3d-olf-onprem"
    assert json.loads(topology.render_json())["adapters"]["cluster"] == "existing"


def test_an_onprem_profile_with_access_but_no_identity_is_refused() -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["access"] = {"base_domain": "olf.example.com"}

    with pytest.raises(DeploymentProfileError, match="without spec.identity"):
        validate_deployment_profile(document)


def test_an_onprem_profile_with_a_localhost_access_domain_is_refused() -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["access"] = {"base_domain": "olf.localhost"}
    document["spec"]["identity"] = _github_identity()

    with pytest.raises(DeploymentProfileError, match="'onprem'.*cannot resolve"):
        validate_deployment_profile(document)


def test_an_onprem_profile_with_access_and_identity_on_a_real_domain_is_accepted() -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["access"] = {"base_domain": "olf.example.com"}
    document["spec"]["identity"] = _github_identity()

    assert validate_deployment_profile(document).access.base_domain == "olf.example.com"


def test_an_onprem_profile_with_external_tls_is_refused() -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["access"] = {"base_domain": "olf.example.com", "tls": "external"}
    document["spec"]["identity"] = _github_identity()

    with pytest.raises(DeploymentProfileError, match="'external' is not supported on provider 'onprem'"):
        validate_deployment_profile(document)


def test_the_schema_agrees_with_the_parser_on_the_onprem_cluster_context(tmp_path: Path) -> None:
    assert not _schema_errors(_load_fixture("valid_slim_onprem.yaml"), tmp_path)
    for rejected in ("invalid_onprem_without_context.yaml", "invalid_local_with_cluster_context.yaml"):
        assert _schema_errors(_load_fixture(rejected), tmp_path)


def test_an_onprem_profile_selects_the_kubernetes_state_backend_with_its_namespace(tmp_path: Path) -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["state"] = {"backend": "kubernetes", "namespace": "olf-state"}

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.state_namespace == "olf-state"
    assert json.loads(topology.render_json())["adapters"]["state"] == "kubernetes"
    assert not _schema_errors(document, tmp_path)
    document["spec"]["state"]["namespace"] = "olf-system"
    assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("fixture", "state", "message"),
    [
        ("valid_slim_onprem.yaml", {"backend": "kubernetes"}, "spec.state.namespace is required"),
        ("valid_slim_onprem.yaml", {"backend": "kubernetes", "namespace": "Not_A_Name"}, "spec.state.namespace"),
        ("valid_slim_onprem.yaml", {"namespace": "olf-state"}, "only valid with backend 'kubernetes'"),
        ("valid_slim_local.yaml", {"backend": "kubernetes", "namespace": "olf-state"}, "spec.state"),
    ],
)
def test_the_kubernetes_state_backend_needs_a_namespace_and_belongs_to_onprem(
    fixture, state, message, tmp_path: Path
) -> None:
    document = _load_fixture(fixture)
    document["spec"]["state"] = state

    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize("namespace", ["olf-system", "olf-dev", "olf-prod"])
def test_the_state_namespace_cannot_be_one_olf_manages(namespace) -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["state"] = {"backend": "kubernetes", "namespace": namespace}

    with pytest.raises(DeploymentProfileError, match="spec.state.namespace.*outside the namespaces olf manages"):
        validate_deployment_profile(document)


_STATE_STORE = {"backend": "s3", "endpoint": "https://s3.infra.example:9000", "bucket": "terraform-state"}


def test_an_onprem_profile_selects_the_s3_state_backend_with_its_bucket(tmp_path: Path) -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["state"] = {**_STATE_STORE, "region": "eu-west-1"}

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.state_store == StateStore("https://s3.infra.example:9000", "terraform-state", "eu-west-1")
    assert topology.remote_state and topology.state_namespace is None
    assert json.loads(topology.render_json())["adapters"]["state"] == "s3"
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("fixture", "state", "message"),
    [
        ("valid_slim_onprem.yaml", {**_STATE_STORE, "bucket": None}, "spec.state.bucket is required"),
        ("valid_slim_onprem.yaml", {**_STATE_STORE, "bucket": "Bad_Bucket"}, "spec.state.bucket"),
        ("valid_slim_onprem.yaml", {**_STATE_STORE, "endpoint": "https://k:pw@s3.example"}, "spec.state.endpoint"),
        ("valid_slim_onprem.yaml", {**_STATE_STORE, "namespace": "olf-state"}, "namespace is only valid"),
        ("valid_slim_onprem.yaml", {"backend": "kubernetes", "namespace": "n", "bucket": "bkt"}, "only valid with"),
        ("valid_slim_local.yaml", _STATE_STORE, "spec.state"),
    ],
)
def test_the_s3_state_backend_needs_an_endpoint_and_a_bucket_and_belongs_to_onprem(
    fixture, state, message, tmp_path: Path
) -> None:
    document = _load_fixture(fixture)
    document["spec"]["state"] = {key: value for key, value in state.items() if value is not None}

    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def _onprem_store(**storage: object) -> dict:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["storage"] = {"adapter": "s3_compatible", **storage}
    return document


def test_an_onprem_profile_resolves_the_customers_s3_store(tmp_path: Path) -> None:
    document = _onprem_store(endpoint="https://s3.example.internal:9000")

    topology = resolve_topology(validate_deployment_profile(document))

    assert (topology.storage_endpoint, topology.storage_region) == ("https://s3.example.internal:9000", "us-east-1")
    assert json.loads(topology.render_json())["adapters"]["storage"] == "s3_compatible"
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    "endpoint",
    ["http://192.168.233.200:9000", "https://s3.example.com", "http://[::1]:9000", "https://s3.example.com/s3"],
)
def test_the_customers_s3_store_endpoint_forms_both_accept(tmp_path: Path, endpoint: str) -> None:
    document = _onprem_store(endpoint=endpoint)

    assert validate_deployment_profile(document)
    assert not _schema_errors(document, tmp_path)


def test_the_parsers_endpoint_pattern_is_the_schemas() -> None:
    schema = json.loads((SCHEMAS / "deployment-profile.schema.json").read_text(encoding="utf-8"))

    pattern = schema["properties"]["spec"]["properties"]["storage"]["properties"]["endpoint"]["pattern"]

    assert pattern == profile_module.STORAGE_ENDPOINT_PATTERN


@pytest.mark.parametrize(
    "storage",
    [
        {},
        {"endpoint": "s3.example.internal"},
        {"endpoint": "https://:9000"},
        {"endpoint": "http://[::1"},
        {"endpoint": "http://[abc]"},
        {"endpoint": "HTTPS://s3.example.internal"},
        {"endpoint": "https://s3.example.internal "},
        {"endpoint": "https://key:secret@s3.example.internal"},
        {"endpoint": "https://s3.example.internal", "region": ""},
    ],
)
def test_the_customers_s3_store_needs_a_usable_endpoint_in_parser_and_schema(tmp_path: Path, storage: dict) -> None:
    document = _onprem_store(**storage)

    with pytest.raises(DeploymentProfileError):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize("fixture", ["valid_slim_local.yaml", "valid_slim_onprem.yaml"])
def test_the_store_endpoint_is_refused_outside_an_onprem_s3_compatible_store(fixture: str, tmp_path: Path) -> None:
    document = _load_fixture(fixture)
    document["spec"]["storage"] = {"endpoint": "https://s3.example.internal"}

    with pytest.raises(DeploymentProfileError):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_an_onprem_profile_names_an_existing_storage_class(tmp_path: Path) -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["storage"] = {"storage_class": "olf-test"}

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.storage_class == "olf-test"
    assert not _schema_errors(document, tmp_path)
    assert resolve_topology(validate_deployment_profile(_load_fixture("valid_slim_onprem.yaml"))).storage_class is None


@pytest.mark.parametrize("fixture", ["valid_slim_local.yaml", "valid_full_aws_with_uat_prod.yaml"])
def test_a_storage_class_is_refused_outside_onprem(fixture: str, tmp_path: Path) -> None:
    document = _load_fixture(fixture)
    document["spec"]["storage"] = {"storage_class": "olf-test"}

    with pytest.raises(DeploymentProfileError, match="storage_class"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize("name", ["", "Olf-Test", "olf_test", "-olf", "olf-", 7, "a" * 254])
def test_a_storage_class_must_be_a_name_in_parser_and_schema(name: object, tmp_path: Path) -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["storage"] = {"storage_class": name}

    with pytest.raises(DeploymentProfileError):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_validate_deployment_profile_rejects_wrong_kind() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["kind"] = "NotAProfile"

    with pytest.raises(DeploymentProfileError, match="kind must be"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("field", ["bucket", "catalog", "endpoint", "credentials"])
def test_validate_deployment_profile_rejects_provider_physical_details(field: str) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"][field] = "provider-owned"

    with pytest.raises(DeploymentProfileError, match="must not contain"):
        validate_deployment_profile(document)


def test_validate_deployment_profile_rejects_non_mapping_document() -> None:
    with pytest.raises(DeploymentProfileError, match="must contain a YAML object"):
        validate_deployment_profile([])  # type: ignore[arg-type]


def test_load_deployment_profile_reports_missing_file() -> None:
    with pytest.raises(FileNotFoundError):
        load_deployment_profile("/nonexistent/openlakeforge.yaml")


def test_legacy_single_stage_topology_matches_the_v02_slim_shorthand() -> None:
    topology = legacy_single_stage_topology(provider=Provider.LOCAL, preset=Preset.SLIM)

    assert topology.provider == Provider.LOCAL
    dev = topology.stage(StageName.DEV)
    assert dev.enabled is True
    assert dev.capabilities.analytics is False
    assert dev.capabilities.governance is False
    for stage_name in (StageName.UAT, StageName.PROD):
        assert topology.stage(stage_name).enabled is False


def test_legacy_single_stage_topology_matches_the_v02_full_shorthand() -> None:
    topology = legacy_single_stage_topology(provider=Provider.LOCAL, preset=Preset.FULL)

    dev = topology.stage(StageName.DEV)
    assert dev.capabilities.analytics is True
    assert dev.capabilities.governance is True


@pytest.mark.parametrize(
    "name",
    ["acme-", "acme_data", "-acme", "1acme", "a" * 64],
)
def test_validate_deployment_profile_rejects_names_kubernetes_cannot_label_with(name: str) -> None:
    """The profile name becomes the `openlakeforge.io/profile` label value on
    every namespace the deployment owns, and teardown selects on it. A name a
    label value cannot hold would validate here and fail the apply that
    creates the namespaces."""
    document = _load_fixture("valid_slim_local.yaml")
    document["metadata"]["name"] = name

    with pytest.raises(DeploymentProfileError, match="metadata.name must match"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("name", ["a", "acme-data", "acme2", "a" + "b" * 50])
def test_validate_deployment_profile_accepts_label_safe_names(name: str) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["metadata"]["name"] = name

    assert validate_deployment_profile(document).name == name


def test_a_name_too_long_for_the_scaleway_storage_module_is_rejected_on_scaleway_only() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["metadata"]["name"] = "a" * 32

    assert validate_deployment_profile(document).name == "a" * 32
    document["spec"]["provider"] = {"type": "scaleway", "region": "fr-par"}
    with pytest.raises(DeploymentProfileError, match="at most 31"):
        validate_deployment_profile(document)
    document["metadata"]["name"] = "a" * 31
    assert validate_deployment_profile(document).name == "a" * 31


def test_bucket_names_follow_prefix_stage_layer_for_enabled_stages_only() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["metadata"]["name"] = "acme-data"
    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.bucket_names() == {
        "dev": {"bronze": "acme-data-dev-bronze", "silver": "acme-data-dev-silver", "gold": "acme-data-dev-gold"}
    }


@pytest.mark.parametrize("name", ["a" * 52, "xn--acme"])
def test_validate_deployment_profile_rejects_names_that_cannot_prefix_a_bucket(name: str) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["metadata"]["name"] = name

    with pytest.raises(DeploymentProfileError, match="metadata.name"):
        validate_deployment_profile(document)


def test_longest_bucket_name_fits_the_provider_limit() -> None:
    prefix = "a" * BUCKET_PREFIX_MAX_LENGTH

    assert max(len(bucket_name(prefix, stage, layer)) for stage in StageName for layer in BUCKET_LAYERS) == 63


def test_longest_aws_bucket_name_with_its_suffix_fits_the_s3_limit() -> None:
    prefix = "a" * AWS_BUCKET_PREFIX_MAX_LENGTH
    suffix = "-" + "x" * AWS_BUCKET_SUFFIX_LENGTH

    assert max(len(bucket_name(prefix, stage, layer) + suffix) for stage in StageName for layer in BUCKET_LAYERS) == 63


def test_the_aws_suffix_length_matches_the_aws_s3_module() -> None:
    main_tf = (AWS_S3_MODULE / "main.tf").read_text(encoding="utf-8")
    suffix_block = main_tf.split('resource "random_string" "bucket_suffix"', 1)[1].split("}", 1)[0]

    assert f"length  = {AWS_BUCKET_SUFFIX_LENGTH}" in suffix_block


def test_a_maximum_length_name_is_accepted_on_local(tmp_path: Path) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["metadata"]["name"] = "a" * BUCKET_PREFIX_MAX_LENGTH

    assert validate_deployment_profile(document).name == "a" * BUCKET_PREFIX_MAX_LENGTH
    assert not _schema_errors(document, tmp_path)


def test_a_name_too_long_for_the_aws_suffix_is_rejected_on_aws(tmp_path: Path) -> None:
    document = _load_fixture(_AWS)
    document["metadata"]["name"] = "a" * BUCKET_PREFIX_MAX_LENGTH

    with pytest.raises(DeploymentProfileError, match=r"is 51 characters.* would be 72 characters, over the 63"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_a_name_within_the_aws_budget_is_accepted_on_aws(tmp_path: Path) -> None:
    document = _load_fixture(_AWS)
    document["metadata"]["name"] = "a" * AWS_BUCKET_PREFIX_MAX_LENGTH

    assert validate_deployment_profile(document).name == "a" * AWS_BUCKET_PREFIX_MAX_LENGTH
    assert not _schema_errors(document, tmp_path)


def test_no_access_or_identity_block_means_a_quickstart_with_neither() -> None:
    topology = resolve_topology(validate_deployment_profile(_load_fixture("valid_slim_local.yaml")))
    assert topology.access is None and topology.identity is None
    rendered = json.loads(topology.render_json())
    assert rendered["access"] is None and rendered["identity"] is None


def _github_identity() -> dict:
    return _load_fixture("valid_github_identity.yaml")["spec"]["identity"]


def test_identity_without_access_is_rejected() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["identity"] = _github_identity()
    with pytest.raises(DeploymentProfileError, match="spec.identity requires spec.access"):
        validate_deployment_profile(document)


def test_a_cloud_profile_may_declare_identity_without_access() -> None:
    document = _load_fixture("valid_full_aws_with_uat_prod.yaml")
    document["spec"]["identity"] = _github_identity()
    assert validate_deployment_profile(document).access is None


def test_an_empty_access_block_asks_for_the_defaults_and_identity_may_follow() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["access"] = {}
    assert resolve_topology(validate_deployment_profile(document)).access == AccessSpec("olf.localhost", "none")
    document["spec"]["identity"] = _github_identity()
    assert resolve_topology(validate_deployment_profile(document)).identity.issuer == "github"


def _access(**fields: object) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["access"] = {"base_domain": "olf.example.com", **fields}
    document["spec"]["identity"] = _github_identity()
    return document


def test_tls_external_carries_its_trusted_proxies_normalised() -> None:
    document = _access(tls="external", trusted_proxies=["203.0.113.0/24", "198.51.100.7", "2001:db8::/32"])
    access = validate_deployment_profile(document).access
    assert access is not None and access.trusted_proxies == ("203.0.113.0/24", "198.51.100.7/32", "2001:db8::/32")


@pytest.mark.parametrize("missing", [{}, {"trusted_proxies": []}, {"trusted_proxies": "203.0.113.0/24"}])
def test_tls_external_requires_trusted_proxies(missing: dict) -> None:
    with pytest.raises(DeploymentProfileError, match="trusted_proxies is required with tls 'external'"):
        validate_deployment_profile(_access(tls="external", **missing))


@pytest.mark.parametrize("tls", ["none", "local-ca"])
def test_trusted_proxies_is_refused_with_any_other_tls(tls: str) -> None:
    document = _access(tls=tls, trusted_proxies=["203.0.113.0/24"])
    if tls == "none":
        document["spec"]["access"]["base_domain"] = "olf.localhost"
    with pytest.raises(DeploymentProfileError, match="only valid with tls 'external'"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("entry", ["not-a-cidr", "203.0.113.1/24", "10.0.0.0/33", 7, "0.0.0.0/0", "::/0"])
def test_trusted_proxies_entries_must_be_cidr_blocks_that_trust_a_bounded_range(entry: object) -> None:
    with pytest.raises(DeploymentProfileError, match="trusted_proxies"):
        validate_deployment_profile(_access(tls="external", trusted_proxies=[entry]))


def test_the_schema_requires_trusted_proxies_exactly_with_tls_external(tmp_path: Path) -> None:
    assert not _schema_errors(_access(tls="external", trusted_proxies=["203.0.113.0/24"]), tmp_path)
    assert _schema_errors(_access(tls="external"), tmp_path)
    assert _schema_errors(_access(tls="local-ca", trusted_proxies=["203.0.113.0/24"]), tmp_path)
    assert _schema_errors(_access(trusted_proxies=["203.0.113.0/24"]), tmp_path)


def test_access_accepts_a_real_domain() -> None:
    document = _load_fixture("valid_slim_local.yaml")

    document["spec"]["access"] = {
        "base_domain": "olf.example.com",
        "tls": "external",
        "trusted_proxies": ["203.0.113.0/24"],
    }
    document["spec"]["identity"] = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "groups",
        "role_mapping": {"platform-admin": ["olf-admins"]},
    }
    assert resolve_topology(validate_deployment_profile(document)).access == AccessSpec(
        "olf.example.com", "external", ("203.0.113.0/24",)
    )


@pytest.mark.parametrize(
    ("access", "match"),
    [
        ({"base_domain": "localhost"}, "base_domain must be"),
        ({"base_domain": "OLF.example.com"}, "base_domain must be"),
        ({"tls": "letsencrypt"}, "tls must be one of"),
        ({"issuer": "letsencrypt"}, "issuer was renamed spec.access.tls"),
        ({"tls": "none", "issuer": "none"}, "issuer was renamed spec.access.tls"),
        ({"gateway": "x"}, "must not contain"),
    ],
)
def test_access_rejects_names_a_route_host_or_tls_mode_cannot_use(access: dict, match: str) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["access"] = access

    with pytest.raises(DeploymentProfileError, match=match):
        validate_deployment_profile(document)


@pytest.mark.parametrize("identity", [{}, {"issuer": "keycloak"}])
def test_identity_needs_an_issuer_of_github_or_external(identity: dict) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"] |= {"access": {}, "identity": identity}
    with pytest.raises(DeploymentProfileError, match="issuer must be one of"):
        validate_deployment_profile(document)


def test_identity_accepts_an_external_issuer() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"] |= {"access": {}}

    document["spec"]["identity"] = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "cognito:groups",
        "role_mapping": {"platform-admin": ["olf-admins"]},
    }
    assert validate_deployment_profile(document).identity.role_mapping == {"platform-admin": ("olf-admins",)}


@pytest.mark.parametrize(
    ("identity", "match"),
    [
        ({"issuer": "okta"}, "issuer must be one of"),
        ({"issuer_url": "http://x.example.com"}, "https URL"),
        ({"role_mapping": {"guest": ["g"]}}, "unknown role 'guest'"),
        ({"role_mapping": {"viewer": []}}, "non-empty list"),
        ({"role_mapping": {"viewer": ["g", "g"]}}, "must not repeat"),
        ({"role_mapping": {"viewer": ["g"], "platform-admin": ["g"]}}, "more than one role"),
        ({"issuer_url": "https://idp.example/[realm]"}, "outside the host"),
        ({"issuer_url": "https://"}, "absolute"),
        ({"issuer_url": "https://idp.example/t?realm=x"}, "no query or fragment"),
        ({"issuer_url": "https://idp.example/t#f"}, "no query or fragment"),
        (
            {"issuer": "external", "issuer_url": None, "role_claim": "g", "role_mapping": {"viewer": ["v"]}},
            "issuer_url",
        ),
        (
            {
                "issuer": "external",
                "issuer_url": "https://i.example",
                "role_claim": None,
                "role_mapping": {"viewer": ["v"]},
            },
            "role_claim",
        ),
        ({"issuer_url": "https://u:p@example.com"}, "credentials"),
        ({"client_secret": "x"}, "must not contain"),
    ],
)
def test_identity_fails_closed(identity: dict, match: str) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"].setdefault("access", {})
    external = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "groups",
        "role_mapping": {"viewer": ["v"]},
    }
    document["spec"]["identity"] = external | identity

    with pytest.raises(DeploymentProfileError, match=match):
        validate_deployment_profile(document)


def test_external_issuer_requires_its_claim_mapping() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"] |= {"access": {}, "identity": {"issuer": "external"}}
    with pytest.raises(DeploymentProfileError, match="requires"):
        validate_deployment_profile(document)


def test_identity_survives_topology_resolution() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"].setdefault("access", {})
    document["spec"]["identity"] = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "groups",
        "role_mapping": {"viewer": ["v"]},
    }
    profile = validate_deployment_profile(document)
    assert resolve_topology(profile).identity == profile.identity


def test_identity_client_ids_are_validated() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    base = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "g",
        "role_mapping": {"viewer": ["v"]},
    }
    document["spec"].setdefault("access", {})
    document["spec"]["identity"] = base | {"client_ids": {"superset": "0oa1"}}
    assert validate_deployment_profile(document).identity.client_ids == {"superset": "0oa1"}
    document["spec"]["identity"] = base | {"client_ids": {"olf-cli": "0oa2"}}
    assert validate_deployment_profile(document).identity.client_ids == {"olf-cli": "0oa2"}
    for bad in ({"nope": "x"}, {"cli": "x"}, {"trino": "x"}, {"superset": ""}, {}):
        document["spec"].setdefault("access", {})
        document["spec"]["identity"] = base | {"client_ids": bad}
        with pytest.raises(DeploymentProfileError):
            validate_deployment_profile(document)


def test_identity_client_ids_require_external_issuer() -> None:
    with pytest.raises(DeploymentProfileError, match="client_ids requires issuer 'external'"):
        validate_deployment_profile(_github_profile(client_ids={"superset": "0oa1"}))


def test_render_json_carries_identity() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"].setdefault("access", {})
    document["spec"]["identity"] = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "groups",
        "role_mapping": {"viewer": ["v"]},
    }
    rendered = json.loads(resolve_topology(validate_deployment_profile(document)).render_json())
    assert rendered["identity"]["issuer_url"] == "https://login.example.com/"
    assert rendered["identity"]["role_mapping"] == {"viewer": ["v"]}


def test_external_identity_is_immutable_and_rejects_a_malformed_authority() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"].setdefault("access", {})
    document["spec"]["identity"] = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "groups",
        "role_mapping": {"viewer": ["v"]},
    }
    profile = validate_deployment_profile(document)
    with pytest.raises(TypeError):
        profile.identity.role_mapping["admin"] = ("x",)  # type: ignore[index]
    assert profile.identity.role_mapping == {"viewer": ("v",)}

    document["spec"]["identity"]["issuer_url"] = "https://[bad]/"
    with pytest.raises(DeploymentProfileError):
        validate_deployment_profile(document)


def test_external_identity_roles_come_from_the_given_distribution_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    (dist / "release").mkdir(parents=True)
    (dist / "release/identity-roles.yaml").write_text("precedence: [viewer]\n", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.delenv("OLF_DISTRIBUTION_ROOT", raising=False)
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"].setdefault("access", {})
    document["spec"]["identity"] = {
        "issuer": "external",
        "issuer_url": "https://[::1]:8443/realms/x",
        "role_claim": "g",
        "role_mapping": {"viewer": ["v"]},
    }
    profile = validate_deployment_profile(document, distribution_root=dist)
    assert profile.identity.role_mapping == {"viewer": ("v",)}


def test_a_missing_role_file_is_a_profile_error(tmp_path: Path) -> None:
    from olf.common.profile import DeploymentProfileError, _validate_identity

    with pytest.raises(DeploymentProfileError, match="role_mapping: cannot read"):
        _validate_identity(
            {
                "issuer": "external",
                "issuer_url": "https://idp.example.com",
                "role_claim": "groups",
                "role_mapping": {"viewer": ["g"]},
            },
            source="p",
            distribution_root=tmp_path,
        )


def _github_profile(**changes: object) -> dict:
    document = _load_fixture("valid_github_identity.yaml")
    document["spec"]["identity"].update(changes)
    return document


def test_github_issuer_derives_the_groups_claim_and_org_qualified_role_mapping() -> None:
    profile = validate_deployment_profile(_load_fixture("valid_github_identity.yaml"))
    identity = profile.identity

    assert identity.role_claim == "groups"
    assert dict(identity.role_mapping) == {
        "platform-admin": ("OpenLakeForge:olf-platform-admins",),
        "data-engineer": ("OpenLakeForge:olf-data-engineers",),
        "analyst": ("OpenLakeForge:olf-analysts",),
        "viewer": ("OpenLakeForge:olf-viewers",),
    }
    ref = identity.github.oauth_app_secret_ref
    assert (ref.name, ref.client_id_key, ref.client_secret_key) == ("github-oauth-app", "client-id", "client-secret")
    assert json.loads(resolve_topology(profile).render_json())["identity"]["github"]["organization"] == "OpenLakeForge"


def test_a_role_may_have_several_teams() -> None:
    github = _github_profile()["spec"]["identity"]["github"] | {"teams": {"viewer": ["a", "b"]}}

    identity = validate_deployment_profile(_github_profile(github=github)).identity

    assert identity.role_mapping["viewer"] == ("OpenLakeForge:a", "OpenLakeForge:b")


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"organization": ""}, "organization"),
        ({"teams": {}}, "non-empty object"),
        ({"teams": {"owner": ["x"]}}, "unknown role 'owner'"),
        ({"teams": {"viewer": []}}, "non-empty list"),
        ({"teams": {"viewer": ["a", "a"]}}, "repeat a team slug"),
        ({"teams": {"viewer": ["a"], "analyst": ["a"]}}, "more than one role"),
        ({"oauth_app_secret_ref": {"name": "Bad_Name"}}, "oauth_app_secret_ref.name"),
        ({"oauth_app_secret_ref": {"name": "s", "client_id_key": "k", "client_secret_key": "k"}}, "must differ"),
        ({"oauth_app_secret_ref": {"name": "s", "client_secret": "literal"}}, "must not contain"),
    ],
)
def test_github_fails_closed(change: dict, match: str) -> None:
    github = _github_profile()["spec"]["identity"]["github"] | change
    with pytest.raises(DeploymentProfileError, match=match):
        validate_deployment_profile(_github_profile(github=github))


@pytest.mark.parametrize(
    "extra",
    [
        {"issuer_url": "https://login.example.com/"},
        {"role_claim": "groups"},
        {"role_mapping": {"viewer": ["v"]}},
        {"client_ids": {"superset": "t"}},
        {"smtp": {"host": "smtp.example.com", "port": 587, "from_address": "noreply@example.com"}},
        {"bootstrap_admins": ["ada@example.org"]},
    ],
)
def test_github_issuer_rejects_what_it_derives_or_does_not_use(extra: dict) -> None:
    with pytest.raises(DeploymentProfileError):
        validate_deployment_profile(_github_profile(**extra))


def test_github_block_and_issuer_go_together() -> None:
    document = _github_profile()
    del document["spec"]["identity"]["github"]
    with pytest.raises(DeploymentProfileError, match="requires 'github'"):
        validate_deployment_profile(document)

    with pytest.raises(DeploymentProfileError, match="issuer must be one of"):
        validate_deployment_profile(_github_profile(issuer="keycloak"))


def test_team_slugs_are_lowercased_but_the_organization_keeps_its_login_case() -> None:
    github = _github_profile()["spec"]["identity"]["github"] | {"teams": {"analyst": ["Olf-Analysts"]}}
    identity = validate_deployment_profile(_github_profile(github=github)).identity
    assert identity.github.organization == "OpenLakeForge"
    assert identity.role_mapping["analyst"] == ("OpenLakeForge:olf-analysts",)

    for teams, match in (
        ({"viewer": ["Analysts", "analysts"]}, "repeat a team slug"),
        ({"viewer": ["Analysts"], "analyst": ["analysts"]}, "more than one role"),
    ):
        with pytest.raises(DeploymentProfileError, match=match):
            validate_deployment_profile(_github_profile(github=github | {"teams": teams}))


@pytest.mark.parametrize("slug", ["Data_Engineering", "a.b", "-a", "a--b"])
def test_github_team_slugs_must_be_canonical(slug: str) -> None:
    github = _github_profile()["spec"]["identity"]["github"] | {"teams": {"viewer": [slug]}}
    with pytest.raises(DeploymentProfileError, match="slug as GitHub shows it"):
        validate_deployment_profile(_github_profile(github=github))


def test_plain_http_tls_is_accepted_on_a_localhost_domain_of_the_local_provider() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["access"] = {"tls": "none"}

    assert resolve_topology(validate_deployment_profile(document)).access == AccessSpec("olf.localhost", "none")


@pytest.mark.parametrize(
    ("provider", "base_domain"),
    [
        ("local", "olf.example.com"),
        ("local", "localhost.example.com"),
        ("local", "olf.localhost.evil.com"),
        ("aws", "olf.localhost"),
        ("azure", "olf.localhost"),
    ],
)
def test_plain_http_tls_is_rejected_outside_local_localhost(provider: str, base_domain: str) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider, **({"region": "x"} if provider != "local" else {})}
    document["spec"]["access"] = {"tls": "none", "base_domain": base_domain}

    with pytest.raises(DeploymentProfileError, match="tls 'none' .* requires provider 'local'"):
        validate_deployment_profile(document)


def _unpublished_cloud(provider: str, access: dict[str, str]) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider, "region": "x"}
    document["spec"]["access"] = access
    return document


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
@pytest.mark.parametrize("access", [{}, {"tls": "none"}, {"base_domain": "acme.localhost", "tls": "none"}])
def test_unpublished_localhost_access_is_accepted_on_scaleway_and_ovhcloud_without_identity(
    provider: str, access: dict[str, str]
) -> None:
    topology = resolve_topology(validate_deployment_profile(_unpublished_cloud(provider, access)))

    assert topology.access is not None
    assert topology.access.tls == "none"
    assert topology.access.base_domain.endswith(".localhost")
    assert topology.identity is None


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
@pytest.mark.parametrize(
    "access",
    [
        {"base_domain": "olf.example.com", "tls": "none"},
        {"tls": "local-ca"},
        {"tls": "external", "base_domain": "olf.example.com"},
        {"tls": "acme", "acme_email": "ops@example.com"},  # acme names a public domain, not the *.localhost default
    ],
)
def test_access_that_fits_neither_forward_nor_acme_is_rejected_on_scaleway_and_ovhcloud(
    provider: str, access: dict[str, str]
) -> None:
    with pytest.raises(DeploymentProfileError, match="needs spec.access.tls 'none' with a base_domain"):
        validate_deployment_profile(_unpublished_cloud(provider, access))


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
@pytest.mark.parametrize(
    "access", [{"base_domain": "olf.example.com"}, {"base_domain": "olf.example.com", "acme_email": "ops"}]
)
def test_acme_needs_a_contact_email(provider: str, access: dict[str, str]) -> None:
    with pytest.raises(DeploymentProfileError, match="acme_email is required with tls 'acme'"):
        validate_deployment_profile(_unpublished_cloud(provider, access))


@pytest.mark.parametrize("provider", ["aws", "azure"])
def test_acme_is_only_built_for_scaleway_and_ovhcloud(provider: str) -> None:
    document = _unpublished_cloud(provider, {"tls": "acme", "base_domain": "olf.example.com", "acme_email": "a@b.co"})

    with pytest.raises(DeploymentProfileError, match="'acme' is only built for scaleway and ovhcloud"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
def test_a_published_domain_with_identity_is_accepted_on_scaleway_and_ovhcloud(provider: str) -> None:
    document = _unpublished_cloud(provider, {"base_domain": "olf.example.com", "acme_email": "ops@example.com"})
    document["spec"]["identity"] = _github_profile()["spec"]["identity"]

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.access is not None
    assert (topology.access.tls, topology.access.acme_email) == ("acme", "ops@example.com")
    assert topology.identity is not None


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
def test_a_published_domain_without_identity_is_refused_on_scaleway_and_ovhcloud(provider: str) -> None:
    document = _unpublished_cloud(provider, {"base_domain": "olf.example.com", "acme_email": "ops@example.com"})

    with pytest.raises(DeploymentProfileError, match="without spec.identity"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
def test_acme_email_without_acme_is_rejected(provider: str) -> None:
    with pytest.raises(DeploymentProfileError, match="acme_email is only valid with tls 'acme'"):
        validate_deployment_profile(_unpublished_cloud(provider, {"tls": "none", "acme_email": "ops@example.com"}))


def _dns01_profile(provider: str = "scaleway", /, **dns01: object) -> dict:
    document = _unpublished_cloud(provider, {"base_domain": "olf.example.com", "acme_email": "ops@example.com"})
    document["spec"]["identity"] = _github_profile()["spec"]["identity"]
    document["spec"]["access"]["acme_dns01"] = {
        "provider": "cloudflare",
        "api_token_secret_ref": {"name": "cloudflare-api-token"},
    } | dns01
    return document


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
def test_acme_dns01_names_the_token_secret_with_a_default_key(provider: str) -> None:
    access = validate_deployment_profile(_dns01_profile(provider)).access

    assert access is not None and access.acme_dns01 == AcmeDns01Spec("cloudflare-api-token", "api-token")
    document = _dns01_profile(provider, api_token_secret_ref={"name": "tok", "key": "cf"})
    assert validate_deployment_profile(document).access.acme_dns01 == AcmeDns01Spec("tok", "cf")  # type: ignore[union-attr]


def test_acme_dns01_is_optional_and_the_schema_accepts_it(tmp_path: Path) -> None:
    document = _dns01_profile()
    assert not _schema_errors(document, tmp_path)
    del document["spec"]["access"]["acme_dns01"]
    assert validate_deployment_profile(document).access.acme_dns01 is None  # type: ignore[union-attr]


def test_acme_dns01_needs_tls_acme() -> None:
    document = _unpublished_cloud("scaleway", {"tls": "none", "acme_dns01": {"provider": "cloudflare"}})

    with pytest.raises(DeploymentProfileError, match="acme_dns01 is only valid with tls 'acme'"):
        validate_deployment_profile(document)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"provider": "route53"}, "provider is required and must be 'cloudflare'"),
        ({"zone": "example.com"}, "must not contain"),
        ({"api_token_secret_ref": {"name": "Bad_Name"}}, "api_token_secret_ref.name is not a valid"),
        ({"api_token_secret_ref": {"name": "tok", "key": "a/b"}}, "api_token_secret_ref.key is not a valid"),
        ({"api_token_secret_ref": {"name": "tok", "value": "x"}}, "must not contain"),
        ({"api_token_secret_ref": {"key": "k"}}, "missing required field 'name'"),
    ],
)
def test_acme_dns01_refuses_a_bad_block(changes: dict, message: str, tmp_path: Path) -> None:
    document = _dns01_profile(**changes)

    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
def test_identity_is_refused_on_an_unpublished_forwarded_cloud(provider: str) -> None:
    document = _unpublished_cloud(provider, {"tls": "none"})
    document["spec"]["identity"] = _github_profile()["spec"]["identity"]

    with pytest.raises(DeploymentProfileError, match=rf"spec.identity on {provider} needs a published spec.access"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("provider", ["aws", "azure"])
def test_identity_with_access_is_unchanged_on_aws_and_azure(provider: str) -> None:
    document = _unpublished_cloud(provider, {"tls": "local-ca", "base_domain": "olf.example.com"})
    document["spec"]["identity"] = _github_profile()["spec"]["identity"]

    assert validate_deployment_profile(document).identity is not None


def test_a_v1alpha1_profile_is_refused_with_the_command_that_migrates_it() -> None:
    legacy = yaml.safe_load((FIXTURES / "legacy_v1alpha1_issuer.yaml").read_text())

    with pytest.raises(DeploymentProfileError, match="olf project migrate"):
        validate_deployment_profile(legacy)
    with pytest.raises(DeploymentProfileError, match="olf project migrate"):
        load_deployment_profile(FIXTURES / "legacy_v1alpha1_issuer.yaml")


@pytest.mark.parametrize(
    ("block", "field"),
    [("storage", "engine"), ("jobs", "engine")],
)
def test_only_query_and_compute_take_an_engine(block: str, field: str) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"][block] = {field: "duckdb"}

    with pytest.raises(DeploymentProfileError, match=f"must not contain \\['{field}'\\]"):
        validate_deployment_profile(document)


def test_spec_expose_is_not_part_of_v1beta1(tmp_path: Path) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["expose"] = {"domain": "olf.example.com"}

    with pytest.raises(DeploymentProfileError, match="must not contain \\['expose'\\]"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_the_schema_is_versioned_with_the_parser() -> None:
    schema = json.loads((SCHEMAS / "deployment-profile.schema.json").read_text(encoding="utf-8"))

    assert schema["properties"]["apiVersion"]["const"] == profile_module.PROFILE_API_VERSION
    assert schema["$id"].endswith("/v1beta1")
    assert profile_module.LEGACY_PROFILE_API_VERSION not in json.dumps(schema)


def test_external_tls_is_accepted_on_a_public_domain() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["access"] = {
        "tls": "external",
        "base_domain": "olf.example.com",
        "trusted_proxies": ["203.0.113.0/24"],
    }
    document["spec"]["identity"] = _github_identity()

    assert resolve_topology(validate_deployment_profile(document)).access == AccessSpec(
        "olf.example.com", "external", ("203.0.113.0/24",)
    )


def test_external_tls_is_refused_on_localhost() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["access"] = {"tls": "external"}

    with pytest.raises(DeploymentProfileError, match="'external' needs a public base_domain"):
        validate_deployment_profile(document)


def test_local_ca_is_accepted_on_every_provider() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["access"] = {"tls": "local-ca", "base_domain": "olf.example.com"}
    document["spec"]["identity"] = _github_identity()

    assert resolve_topology(validate_deployment_profile(document)).access.tls == "local-ca"


def test_github_host_is_optional_and_must_be_a_bare_hostname() -> None:
    github = _github_profile()["spec"]["identity"]["github"]
    assert validate_deployment_profile(_github_profile(github=github | {"host": "ghe.example.com"})) is not None
    for bad in ("https://ghe.example.com", "ghe.example.com/api", 3):
        with pytest.raises(DeploymentProfileError, match="github.host"):
            validate_deployment_profile(_github_profile(github=github | {"host": bad}))


@pytest.mark.parametrize(
    ("provider", "access"),
    [
        ("aws", {}),
        ("azure", {"base_domain": "olf.example.com"}),
        ("local", {"base_domain": "olf.example.com", "tls": "external", "trusted_proxies": ["203.0.113.0/24"]}),
    ],
)
def test_authentication_off_is_rejected_when_routes_would_leave_the_machine(provider: str, access: dict) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider, **({"region": "x"} if provider != "local" else {})}
    document["spec"].pop("identity", None)
    document["spec"]["access"] = access

    with pytest.raises(DeploymentProfileError, match="without spec.identity .* publishes nothing beyond this machine"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("provider", ["aws", "azure"])
def test_authentication_off_is_allowed_on_a_cloud_without_routes(provider: str) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider, "region": "x"}
    document["spec"].pop("identity", None)
    document["spec"].pop("access", None)

    assert validate_deployment_profile(document).identity is None


def test_authentication_off_is_allowed_on_local_with_or_without_access() -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"].pop("identity", None)
    document["spec"].pop("access", None)
    assert validate_deployment_profile(document).identity is None
    document["spec"]["access"] = {}
    assert validate_deployment_profile(document).identity is None


# --- spec.project ---------------------------------------------------

_CODE = "ghcr.io/acme/code"
_GHCR = {"repository": "https://github.com/acme/lakehouse.git", "image": {"repository": "ghcr.io/acme/lakehouse-code"}}
_PRIVATE = {"image": {"repository": _CODE, "pull_secret_ref": {"name": "ghcr-pull"}}}
_AWS = "valid_full_aws_with_uat_prod.yaml"
_EXAMPLE = "ghcr.io/openlakeforge/openlakeforge/project-code"
_ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com/acme/code"
_ENV = "PROJECT_CODE_IMAGE_REPOSITORY"
_SSH = "ssh://git@github.com/acme/l.git"
_SLASH = "https://example.com/acme/l.git/"
_OTHER = {_ENV: "ghcr.io/o/x"}


def _with_project(project: object, fixture: str = "valid_slim_local.yaml") -> dict:
    document = _load_fixture(fixture)
    if project is not None:
        document["spec"]["project"] = project
    return document


def _schema_errors(document: dict, tmp_path: Path) -> list[str]:
    from olf.common.contracts_check._descriptors import profile_schema_errors

    (tmp_path / "openlakeforge.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return [e for e in profile_schema_errors(tmp_path, schema_root=SCHEMAS) if "schema violation" in e]


@pytest.mark.parametrize(
    ("fixture", "project", "environ", "expected"),
    [
        ("valid_slim_local.yaml", None, {}, ("public-example", None, _EXAMPLE, None)),
        (_AWS, None, {}, ("public-example", None, _EXAMPLE, None)),
        ("valid_slim_local.yaml", _GHCR, {}, ("profile", _GHCR["repository"], "ghcr.io/acme/lakehouse-code", None)),
        ("valid_slim_local.yaml", _PRIVATE, {}, ("profile", None, _CODE, "ghcr-pull")),
        # a declared image beats the environment
        ("valid_slim_local.yaml", _PRIVATE, _OTHER, ("profile", None, _CODE, "ghcr-pull")),
        # the environment beats the provider default and the example
        ("valid_slim_local.yaml", None, _OTHER, ("environment", None, "ghcr.io/o/x", None)),
        (_AWS, None, {"AWS_" + _ENV: "ghcr.io/o/x"}, ("environment", None, "ghcr.io/o/x", None)),
        # a cloud project without an image resolves to the provider registry, never the example
        (_AWS, {"repository": _SSH}, {}, ("provider-default", _SSH, None, None)),
        (_AWS, {"repository": _SLASH}, {}, ("provider-default", _SLASH, None, None)),
        (_AWS, {"image": {"repository": _ECR}}, {}, ("profile", None, _ECR, None)),
    ],
)
def test_project_resolution_precedence(fixture, project, environ, expected, tmp_path) -> None:
    document = _with_project(project, fixture)
    assert resolve_project(validate_deployment_profile(document), environ) == ResolvedProject(*expected)
    assert _schema_errors(document, tmp_path) == []


_BAD_URL = "without credentials"


@pytest.mark.parametrize(
    ("project", "match"),
    [
        ({}, "must declare"),
        ({"repository": "https://github.com/acme/x.git"}, "image is required on provider 'local'"),
        ({"image": {}}, "missing required field 'repository'"),
        ({"image": {"pull_secret_ref": {"name": "s"}}}, "missing required field 'repository'"),
        ({"image": {"repository": "acme/code"}}, "registry repository"),
        ({"image": {"repository": _CODE + ":latest"}}, "registry repository"),
        ({"image": {"repository": _CODE + "@sha256:" + "a" * 64}}, "registry repository"),
        ({"image": {"repository": "ghcr.io/Acme/code"}}, "registry repository"),
        ({"image": {"repository": "https://" + _CODE}}, "registry repository"),
        ({"image": {"repository": "user:pw@" + _CODE}}, "registry repository"),
        ({"image": {"repository": _CODE, "password": "x"}}, "must not contain"),
        ({"image": {"repository": _CODE, "pull_secret_ref": {"name": "Bad_Name"}}}, "Secret name"),
        ({"image": {"repository": _CODE, "pull_secret_ref": {"name": "s", "value": "x"}}}, "must not contain"),
        ({"image": {"repository": _CODE, "pull_secret_ref": "ghcr-pull"}}, "must be an object"),
        ({"image": {"repository": _CODE}, "repository": "https://tok:x@github.com/a/b.git"}, _BAD_URL),
        ({"image": {"repository": _CODE}, "repository": "https://ghp_abc@github.com/a/b.git"}, _BAD_URL),
        ({"image": {"repository": _CODE}, "repository": "https://github.com/a/b.git?token=1"}, _BAD_URL),
        ({"image": {"repository": _CODE}, "repository": "git@github.com:a/b.git"}, _BAD_URL),
        ({"image": {"repository": _CODE}, "repository": "https://github.com"}, _BAD_URL),
        ({"image": {"repository": _CODE}, "token": "x"}, "must not contain"),
        (_CODE, "must be an object"),
    ],
)
def test_project_rejects_partial_ambiguous_and_credential_bearing_config(project, match) -> None:
    with pytest.raises(DeploymentProfileError, match=match):
        validate_deployment_profile(_with_project(project))


@pytest.mark.parametrize(
    "project",
    [
        {},
        {"image": {"repository": "acme/code"}},
        {"image": {"repository": _CODE + ":v1"}},
        {"image": {"repository": _CODE, "password": "x"}},
        {"image": {"repository": _CODE}, "repository": "https://tok:x@github.com/a/b.git"},
        {"image": {"repository": _CODE}, "repository": "git@github.com:a/b.git"},
        {"repository": "https://github.com/a/b.git"},
    ],
)
def test_the_schema_rejects_what_the_parser_rejects(project, tmp_path) -> None:
    assert _schema_errors(_with_project(project), tmp_path)


def test_a_malformed_environment_override_fails_closed() -> None:
    profile = validate_deployment_profile(_with_project(None, _AWS))
    with pytest.raises(DeploymentProfileError, match="PROJECT_CODE_IMAGE_REPOSITORY"):
        resolve_project(profile, {"PROJECT_CODE_IMAGE_REPOSITORY": "acme/code:latest"})


def _with_sizes(fixture: str = "valid_slim_local.yaml", **blocks: object) -> dict:
    document = _load_fixture(fixture)
    document["spec"].update(blocks)
    return document


@pytest.mark.parametrize("fixture", ["valid_slim_local.yaml", _AWS])
def test_sizes_default_to_small_and_an_explicit_small_resolves_identically(fixture: str) -> None:
    omitted = resolve_topology(validate_deployment_profile(_load_fixture(fixture)))
    explicit = resolve_topology(validate_deployment_profile(_with_sizes(fixture, query={"size": "small"})))

    assert (omitted.query_size, omitted.storage_size) == (Size.SMALL, Size.SMALL)
    assert explicit == omitted


@pytest.mark.parametrize("size", ["small", "medium", "large"])
def test_every_storage_size_resolves_and_the_schema_agrees(size: str, tmp_path) -> None:
    document = _with_sizes(storage={"size": size})

    assert resolve_topology(validate_deployment_profile(document)).storage_size == Size(size)
    assert not _schema_errors(document, tmp_path)


def test_small_storage_resolves_where_object_storage_is_self_hosted() -> None:
    topology = resolve_topology(validate_deployment_profile(_with_sizes(storage={"size": "small"}, query={})))

    assert json.loads(topology.render_json())["storage"] == {"size": "small"}
    assert json.loads(topology.render_json())["query"] == {"engine": "trino", "size": "small"}


@pytest.mark.parametrize("size", ["small", "medium", "large"])
@pytest.mark.parametrize("provider", [None, {"type": "scaleway", "region": "fr-par"}])
def test_every_query_size_resolves_where_the_root_sizes_trino_and_the_schema_agrees(size, provider, tmp_path) -> None:
    document = _with_sizes(query={"size": size})
    if provider is not None:
        document["spec"]["provider"] = provider

    assert resolve_topology(validate_deployment_profile(document)).query_size == Size(size)
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize("where", ["spec", "stage"])
def test_a_query_size_above_small_is_refused_on_aws_rather_than_ignored(where: str) -> None:
    document = _load_fixture(_AWS)
    if where == "spec":
        document["spec"]["query"] = {"size": "medium"}
    else:
        document["spec"]["stages"]["prod"]["query"] = {"size": "large"}

    with pytest.raises(DeploymentProfileError, match="query.size above 'small' is not available on provider 'aws'"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("size", ["small", "medium", "large"])
def test_the_schema_accepts_every_jobs_size(size: str, tmp_path) -> None:
    assert not _schema_errors(_scaleway(jobs={"size": size}), tmp_path)


def test_a_small_jobs_size_resolves_and_renders_on_any_provider() -> None:
    topology = resolve_topology(validate_deployment_profile(_with_sizes(_AWS, jobs={"size": "small"})))

    assert topology.jobs_size is Size.SMALL
    assert json.loads(topology.render_json())["jobs"] == {"size": "small"}


@pytest.mark.parametrize("size", ["medium", "large"])
def test_a_larger_jobs_size_resolves_on_the_local_root(size: str) -> None:
    topology = resolve_topology(validate_deployment_profile(_with_sizes(jobs={"size": size})))

    assert topology.jobs_size == Size(size)


@pytest.mark.parametrize("size", ["medium", "large"])
def test_a_larger_jobs_size_resolves_on_the_s3_cloud_root(size: str) -> None:
    topology = resolve_topology(validate_deployment_profile(_scaleway(jobs={"size": size})))

    assert topology.jobs_size == Size(size)
    assert json.loads(topology.render_json())["jobs"] == {"size": size}


@pytest.mark.parametrize("fixture", [_AWS])
def test_a_jobs_size_above_small_is_refused_where_no_root_passes_it_on(fixture: str) -> None:
    with pytest.raises(DeploymentProfileError, match="spec.jobs.size above .small. is not available on provider"):
        validate_deployment_profile(_with_sizes(fixture, jobs={"size": "large"}))


@pytest.mark.parametrize("bad", [{"size": "huge"}, {"size": 3}, {"workers": 4}, {"size": "small", "cpu": "2"}, "small"])
def test_unknown_or_raw_size_values_are_rejected(bad) -> None:
    with pytest.raises(DeploymentProfileError, match=r"spec\.query"):
        validate_deployment_profile(_with_sizes(query=bad))


def test_storage_is_rejected_on_aws_because_s3_is_managed() -> None:
    with pytest.raises(DeploymentProfileError, match="spec.storage is not available on provider 'aws'"):
        validate_deployment_profile(_with_sizes(_AWS, storage={"size": "small"}))


def _scaleway(**spec: object) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"] |= {"provider": {"type": "scaleway", "region": "fr-par"}, **spec}
    return document


def test_a_scaleway_profile_without_a_storage_block_selects_the_s3_compatible_store_and_s3_state(tmp_path) -> None:
    document = _scaleway(query={"size": "small"})

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.provider == Provider.SCALEWAY
    assert topology.region == "fr-par"
    adapters = json.loads(topology.render_json())["adapters"]
    assert adapters["storage"] == "s3_compatible"
    assert adapters["state"] == "s3"
    assert not _schema_errors(document, tmp_path)


def test_storage_size_is_rejected_on_scaleway_by_the_parser_and_the_schema(tmp_path) -> None:
    document = _scaleway(storage={"size": "small"})

    with pytest.raises(DeploymentProfileError, match="spec.storage is not available on provider 'scaleway'"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_a_scaleway_project_must_name_its_image_because_there_is_no_registry(tmp_path) -> None:
    document = _scaleway(project={"repository": "https://github.com/acme/x.git"})

    with pytest.raises(DeploymentProfileError, match="image is required on provider 'scaleway'"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def _ovhcloud(**spec: object) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"] |= {"provider": {"type": "ovhcloud", "region": "GRA11"}, **spec}
    return document


def test_an_ovhcloud_profile_without_a_storage_block_selects_the_default_adapters(tmp_path) -> None:
    document = _ovhcloud(query={"size": "small"})

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.provider == Provider.OVHCLOUD
    assert topology.region == "GRA11"
    adapters = json.loads(topology.render_json())["adapters"]
    assert (adapters["cluster"], adapters["storage"], adapters["state"]) == ("mks", "s3_compatible", "s3")
    assert not _schema_errors(document, tmp_path)


def test_a_cluster_adapter_of_another_provider_is_rejected_on_ovhcloud(tmp_path) -> None:
    document = _ovhcloud(cluster={"adapter": "kapsule"})

    with pytest.raises(DeploymentProfileError, match=r"spec\.cluster\.adapter"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_storage_size_is_rejected_on_ovhcloud_by_the_parser_and_the_schema(tmp_path) -> None:
    document = _ovhcloud(storage={"size": "small"})

    with pytest.raises(DeploymentProfileError, match="spec.storage is not available on provider 'ovhcloud'"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_an_ovhcloud_project_must_name_its_image_because_there_is_no_registry(tmp_path) -> None:
    document = _ovhcloud(project={"repository": "https://github.com/acme/x.git"})

    with pytest.raises(DeploymentProfileError, match="image is required on provider 'ovhcloud'"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_the_schema_agrees_with_the_parser_on_sizes(tmp_path) -> None:
    assert not _schema_errors(_with_sizes(query={"size": "small"}, storage={"size": "small"}), tmp_path)
    for rejected in (
        _with_sizes(query={"size": "huge"}),
        _with_sizes(storage={"size": "huge"}),
        _with_sizes(query={"size": "small", "workers": 4}),
        _with_sizes(_AWS, storage={"size": "small"}),
    ):
        assert _schema_errors(rejected, tmp_path)


def _with_source_egress(source_egress: object, stage: str = "dev") -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["stages"].setdefault(stage, {"enabled": True})["source_egress"] = source_egress
    return document


def test_source_egress_ports_resolve_per_stage_and_default_closed(tmp_path: Path) -> None:
    document = _with_source_egress({"ports": [5432, 443]})
    document["spec"]["stages"]["prod"] = {"enabled": True}

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.stage(StageName.DEV).source_egress_ports == (443, 5432)
    assert topology.stage(StageName.PROD).source_egress_ports == ()
    rendered = {s["name"]: s["source_egress"] for s in json.loads(topology.render_json())["stages"]}
    assert rendered["dev"] == {"ports": [443, 5432]} and rendered["prod"] == {"ports": []}
    assert _schema_errors(document, tmp_path) == []


def test_a_disabled_stage_opens_no_source_egress() -> None:
    document = _with_source_egress({"ports": [443]}, stage="uat")
    document["spec"]["stages"]["uat"]["enabled"] = False

    assert resolve_topology(validate_deployment_profile(document)).stage(StageName.UAT).source_egress_ports == ()


@pytest.mark.parametrize(
    "source_egress",
    [
        [443],
        {},
        {"ports": []},
        {"ports": [0]},
        {"ports": [65536]},
        {"ports": ["443"]},
        {"ports": [True]},
        {"ports": [443, 443]},
        {"ports": [443], "hosts": ["example.com"]},
    ],
)
def test_malformed_source_egress_is_rejected_by_the_validator_and_the_schema(source_egress, tmp_path) -> None:
    document = _with_source_egress(source_egress)

    with pytest.raises(DeploymentProfileError, match="source_egress"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path) != []


def test_the_local_provider_defaults_to_plain_http_and_the_clouds_keep_a_real_issuer() -> None:
    local = _load_fixture("valid_slim_local.yaml")
    local["spec"]["access"] = {}
    assert resolve_topology(validate_deployment_profile(local)).access.tls == "none"

    cloud = _load_fixture("valid_slim_local.yaml")
    cloud["spec"]["provider"] = {"type": "aws", "region": "eu-west-1"}
    cloud["spec"]["access"] = {}
    cloud["spec"]["identity"] = _github_identity()
    assert resolve_topology(validate_deployment_profile(cloud)).access.tls == "local-ca"


def _with_stage_query(**stage_sizes: str | None) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["stages"] = {
        name: {} if size is None else {"query": {"size": size}} for name, size in stage_sizes.items()
    }
    return document


def test_stage_query_size_inherits_spec_then_defaults_to_small() -> None:
    plain = _with_stage_query(dev=None, prod=None)
    assert {
        s.name.value: s.query_size for s in resolve_topology(validate_deployment_profile(plain)).stages if s.enabled
    } == {
        "dev": Size.SMALL,
        "prod": Size.SMALL,
    }

    plain["spec"]["query"] = {"size": "large"}
    topology = resolve_topology(validate_deployment_profile(plain))
    assert [s.query_size for s in topology.stages if s.enabled] == [Size.LARGE, Size.LARGE]


def test_stage_query_override_applies_to_that_stage_only() -> None:
    document = _with_stage_query(dev=None, prod="large")
    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.stage(StageName.DEV).query_size == Size.SMALL
    assert topology.stage(StageName.PROD).query_size == Size.LARGE
    assert topology.query_size == Size.LARGE  # the one shared Trino is fed the largest stage size


@pytest.mark.parametrize("size", ["huge", "xlarge"])
def test_stage_query_size_is_rejected_like_the_spec_level_one(size: str) -> None:
    with pytest.raises(DeploymentProfileError) as spec_exc:
        validate_deployment_profile(_with_sizes(query={"size": size}))
    with pytest.raises(DeploymentProfileError) as stage_exc:
        validate_deployment_profile(_with_stage_query(dev=size))

    assert str(stage_exc.value).replace("spec.stages.dev.query", "spec.query") == str(spec_exc.value)


def _observability_document(
    preset: str = "slim", enabled_stages: tuple[str, ...] = ("dev",), **observability: object
) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["preset"] = preset
    document["spec"]["stages"] = {name: {"enabled": True} for name in enabled_stages}
    if observability:
        document["spec"]["observability"] = observability
    return document


def _resolved_observability(document: dict) -> dict:
    return resolve_topology(validate_deployment_profile(document)).observability.as_dict()


_SLIM_OBSERVABILITY = {
    "logs": {"archive": {"retention_days": 30}, "search": {"enabled": False}},
    "metrics": {"enabled": False, "retention_days": 7},
    "grafana": {"enabled": False},
    "alerts": {"receivers": [], "platform_receivers": []},
}


def test_observability_defaults_differ_between_slim_and_full_only_in_metrics() -> None:
    slim = _resolved_observability(_observability_document("slim"))
    full = _resolved_observability(_observability_document("full"))

    assert slim == _SLIM_OBSERVABILITY
    assert full == _SLIM_OBSERVABILITY | {"metrics": {"enabled": True, "retention_days": 7}}


def test_an_empty_observability_block_resolves_like_an_omitted_one() -> None:
    empty = _observability_document()
    empty["spec"]["observability"] = {}

    assert _resolved_observability(empty) == _resolved_observability(_observability_document())


def test_observability_explicit_values_win_over_the_preset() -> None:
    assert _resolved_observability(_load_fixture("valid_full_metrics_off.yaml"))["metrics"]["enabled"] is False

    assert _resolved_observability(_load_fixture("valid_observability_overrides.yaml")) == {
        "logs": {"archive": {"retention_days": 90}, "search": {"enabled": True}},
        "metrics": {"enabled": True, "retention_days": 15},
        "grafana": {"enabled": True},
        "alerts": {
            "receivers": [
                {
                    "name": "on-call",
                    "type": "webhook",
                    "secret_ref": {"name": "alert-webhooks", "key": "webhook-url"},
                    "stages": ["dev"],
                }
            ],
            "platform_receivers": ["on-call"],
        },
    }


def _platform_receivers(platform: object = None) -> list[str]:
    alerts: dict[str, object] = {"receivers": [_RECEIVER, {**_RECEIVER, "name": "chat"}]}
    if platform is not None:
        alerts["platform_receivers"] = platform
    return _resolved_observability(_observability_document(alerts=alerts))["alerts"]["platform_receivers"]


def test_platform_receivers_omitted_means_every_receiver() -> None:
    assert _platform_receivers() == ["ops", "chat"]


def test_platform_receivers_keeps_the_receivers_it_names() -> None:
    assert _platform_receivers(["chat"]) == ["chat"]


@pytest.mark.parametrize(
    ("platform", "message"),
    [
        ([], "alerts.platform_receivers must be a non-empty list"),
        ("ops", "alerts.platform_receivers must be a non-empty list"),
        (["pager"], "alerts.platform_receivers[0] must name a declared receiver"),
        (["ops", "ops"], "alerts.platform_receivers must not repeat a receiver"),
    ],
)
def test_invalid_platform_receivers_fail_with_the_offending_path(platform: object, message: str) -> None:
    with pytest.raises(DeploymentProfileError) as exc:
        _platform_receivers(platform)

    assert message in str(exc.value)


@pytest.mark.parametrize("enabled", [True, False])
def test_the_removed_archive_enabled_field_fails_with_its_path(enabled: bool) -> None:
    document = _observability_document(logs={"archive": {"enabled": enabled}})

    with pytest.raises(DeploymentProfileError) as exc:
        validate_deployment_profile(document)

    assert "spec.observability.logs.archive.enabled was removed" in str(exc.value)


@pytest.mark.parametrize("receiver_type", ["email", "slack"])
def test_unknown_receiver_types_are_rejected(receiver_type: str) -> None:
    document = _observability_document(alerts={"receivers": [{**_RECEIVER, "type": receiver_type}]})

    with pytest.raises(DeploymentProfileError) as exc:
        validate_deployment_profile(document)

    assert "spec.observability.alerts.receivers[0].type must be one of ['webhook', 'github-discussions']" in str(
        exc.value
    )


_DISCUSSIONS = {
    "name": "team",
    "type": "github-discussions",
    "repository": "my-org/olf-alerts",
    "category": "Alerts",
}


def _discussions_document(*, github: bool = True, **receiver: object) -> dict:
    document = _observability_document(alerts={"receivers": [{**_DISCUSSIONS, **receiver}]})
    if github:
        document["spec"]["access"] = {}
        document["spec"]["identity"] = _github_identity()
    return document


def test_a_github_discussions_receiver_resolves_without_a_secret_reference() -> None:
    receiver = _resolved_observability(_discussions_document(stages=["dev"]))["alerts"]["receivers"][0]

    assert receiver == {**_DISCUSSIONS, "stages": ["dev"]}


def test_a_github_discussions_receiver_without_stages_resolves_to_every_enabled_stage() -> None:
    receiver = _resolved_observability(_discussions_document())["alerts"]["receivers"][0]

    assert receiver["stages"] == ["dev"]


@pytest.mark.parametrize(
    ("receiver", "path"),
    [
        ({"repository": None}, "alerts.receivers[0]: missing required field 'repository'"),
        ({"category": None}, "alerts.receivers[0]: missing required field 'category'"),
        ({"repository": "my-org"}, "alerts.receivers[0].repository"),
        ({"repository": "my-org/a/b"}, "alerts.receivers[0].repository"),
        ({"repository": "my org/alerts"}, "alerts.receivers[0].repository"),
        ({"repository": 7}, "alerts.receivers[0].repository"),
        ({"category": ""}, "alerts.receivers[0].category"),
        ({"category": "  "}, "alerts.receivers[0].category"),
        ({"category": 7}, "alerts.receivers[0].category"),
        ({"secret_ref": {"name": "a", "key": "k"}}, "alerts.receivers[0].secret_ref is not allowed"),
        ({"url": "https://example.test"}, "alerts.receivers[0]"),
    ],
)
def test_an_invalid_github_discussions_receiver_fails_with_the_offending_path(receiver: dict, path: str) -> None:
    document = _discussions_document()
    # None drops the field, so the cases cover a field that is missing as well as one that is wrong.
    entry = {**_DISCUSSIONS, **receiver}
    document["spec"]["observability"]["alerts"]["receivers"] = [
        {key: value for key, value in entry.items() if value is not None}
    ]

    with pytest.raises(DeploymentProfileError) as exc:
        validate_deployment_profile(document)

    assert path in str(exc.value)


@pytest.mark.parametrize(
    "receiver",
    [
        {},
        {"stages": ["dev"]},
        {"category": "Alerts "},
        {"repository": "my-org/olf.alerts_2"},
        {"secret_ref": {"name": "a", "key": "k"}},
        {"repository": None},
        {"category": None},
        {"category": ""},
        {"repository": "my-org"},
        {"repository": "my-org/a/b"},
        {"url": "https://example.test"},
    ],
)
def test_the_schema_agrees_with_the_parser_on_github_discussions_receivers(receiver: dict, tmp_path: Path) -> None:
    entry = {key: value for key, value in {**_DISCUSSIONS, **receiver}.items() if value is not None}
    document = _discussions_document()
    document["spec"]["observability"]["alerts"]["receivers"] = [entry]

    try:
        validate_deployment_profile(document)
    except DeploymentProfileError:
        parser_accepts = False
    else:
        parser_accepts = True

    assert (not _schema_errors(document, tmp_path)) == parser_accepts


def test_the_schema_rejects_receiver_fields_of_the_other_type(tmp_path: Path) -> None:
    document = _observability_document(alerts={"receivers": [{**_RECEIVER, "repository": "o/r"}]})

    assert _schema_errors(document, tmp_path)


def test_the_schema_agrees_with_the_parser_on_the_identity_a_github_discussions_receiver_needs(
    tmp_path: Path,
) -> None:
    external = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "groups",
        "role_mapping": {"platform-admin": ["olf-admins"]},
    }
    no_identity = _discussions_document(github=False)
    wrong_issuer = _discussions_document(github=False)
    wrong_issuer["spec"]["access"] = {}
    wrong_issuer["spec"]["identity"] = external

    for rejected in (no_identity, wrong_issuer):
        with pytest.raises(DeploymentProfileError):
            validate_deployment_profile(rejected)
        assert _schema_errors(rejected, tmp_path)

    valid = _discussions_document()
    validate_deployment_profile(valid)
    assert not _schema_errors(valid, tmp_path)


@pytest.mark.parametrize("field", ["repository", "category"])
def test_a_webhook_receiver_rejects_the_github_discussions_fields(field: str) -> None:
    document = _observability_document(alerts={"receivers": [{**_RECEIVER, field: "x/y"}]})

    with pytest.raises(DeploymentProfileError) as exc:
        validate_deployment_profile(document)

    assert f"alerts.receivers[0].{field} is not allowed on a 'webhook' receiver" in str(exc.value)


def test_a_github_discussions_receiver_requires_the_github_issuer() -> None:
    with pytest.raises(DeploymentProfileError) as exc:
        validate_deployment_profile(_discussions_document(github=False))

    message = str(exc.value)
    assert "alerts.receivers[0] ('team')" in message
    assert "spec.identity.issuer 'github'" in message


def test_a_github_discussions_receiver_rejects_an_external_issuer() -> None:
    document = _discussions_document(github=False)
    document["spec"]["access"] = {}
    document["spec"]["identity"] = {
        "issuer": "external",
        "issuer_url": "https://login.example.com/",
        "role_claim": "groups",
        "role_mapping": {"platform-admin": ["olf-admins"]},
    }

    with pytest.raises(DeploymentProfileError, match="requires spec.identity.issuer 'github'"):
        validate_deployment_profile(document)


_RECEIVER = {"name": "ops", "type": "webhook", "secret_ref": {"name": "alerts", "key": "url"}}


@pytest.mark.parametrize(
    ("observability", "path"),
    [
        ({"logs": {"archive": {"retention_days": 0}}}, "spec.observability.logs.archive.retention_days"),
        ({"logs": {"archive": {"retention_days": True}}}, "spec.observability.logs.archive.retention_days"),
        ({"metrics": {"retention_days": 3651}}, "spec.observability.metrics.retention_days"),
        ({"metrics": {"retention_days": "7"}}, "spec.observability.metrics.retention_days"),
        ({"metrics": {"enabled": "yes"}}, "spec.observability.metrics.enabled"),
        ({"grafana": {"enabled": 1}}, "spec.observability.grafana.enabled"),
        ({"logs": {"search": {"enabled": "no"}}}, "spec.observability.logs.search.enabled"),
        ({"logs": {"search": {"backend": "loki"}}}, "spec.observability.logs.search"),
        ({"prometheus": {}}, "spec.observability"),
        ({"alerts": {"receivers": "ops"}}, "spec.observability.alerts.receivers"),
        ({"alerts": {"receivers": [{**_RECEIVER, "type": "pagerduty"}]}}, "alerts.receivers[0].type"),
        ({"alerts": {"receivers": [{**_RECEIVER, "name": "Ops"}]}}, "alerts.receivers[0].name"),
        ({"alerts": {"receivers": [{**_RECEIVER, "url": "https://hooks.example/x"}]}}, "alerts.receivers[0]"),
        ({"alerts": {"receivers": [{"name": "ops", "type": "webhook"}]}}, "alerts.receivers[0]"),
        (
            {"alerts": {"receivers": [{**_RECEIVER, "secret_ref": {"name": "alerts"}}]}},
            "alerts.receivers[0].secret_ref",
        ),
        (
            {"alerts": {"receivers": [{**_RECEIVER, "secret_ref": {"name": "Alerts", "key": "url"}}]}},
            "alerts.receivers[0].secret_ref.name",
        ),
        ({"alerts": {"receivers": [_RECEIVER, _RECEIVER]}}, "alerts.receivers"),
    ],
)
def test_invalid_observability_fails_with_the_offending_path(observability: dict, path: str) -> None:
    with pytest.raises(DeploymentProfileError) as exc:
        validate_deployment_profile(_observability_document(**observability))

    assert path in str(exc.value)


def _receiver_stages(enabled_stages: tuple[str, ...], **receiver: object) -> list[str]:
    document = _observability_document(enabled_stages=enabled_stages, alerts={"receivers": [{**_RECEIVER, **receiver}]})
    return _resolved_observability(document)["alerts"]["receivers"][0]["stages"]


def test_a_receiver_without_stages_resolves_to_every_enabled_stage() -> None:
    assert _receiver_stages(("dev",)) == ["dev"]
    assert _receiver_stages(("dev", "prod")) == ["dev", "prod"]


def test_a_receiver_keeps_the_stages_it_lists() -> None:
    assert _receiver_stages(("dev", "uat", "prod"), stages=["prod"]) == ["prod"]


@pytest.mark.parametrize(
    "stages",
    [[], ["prod", "prod"], ["staging"], ["uat"], "prod"],
    ids=["empty", "duplicate", "unknown", "disabled", "not-a-list"],
)
def test_invalid_receiver_stages_fail_with_the_offending_path(stages: object) -> None:
    document = _observability_document(
        alerts={"receivers": [{**_RECEIVER, "stages": ["dev"]}, {**_RECEIVER, "name": "b", "stages": stages}]}
    )
    document["spec"]["stages"]["prod"] = {"enabled": True}

    with pytest.raises(DeploymentProfileError) as exc:
        validate_deployment_profile(document)

    assert "spec.observability.alerts.receivers[1].stages" in str(exc.value)


_CLOUD_REGIONS = {"aws": "eu-west-1", "azure": "westeurope", "scaleway": "fr-par", "ovhcloud": "GRA11"}


@pytest.mark.parametrize("provider", _CLOUD_REGIONS)
def test_every_cloud_provider_requires_a_region_and_resolves_to_it(provider: str, tmp_path) -> None:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider}
    example = _CLOUD_REGIONS[provider]

    message = rf"spec.provider.region is required for {provider} \(e.g. {example}\)"
    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)
    assert any("region" in error for error in _schema_errors(document, tmp_path))

    document["spec"]["provider"]["region"] = "somewhere-1"
    if provider in ("scaleway", "ovhcloud"):
        document["spec"]["project"] = {"image": {"repository": "registry.example/acme/x"}}
    assert resolve_topology(validate_deployment_profile(document)).region == "somewhere-1"


@pytest.mark.parametrize("engine", ["trino", "polars", "duckdb", "spark"])
def test_the_compute_engine_is_chosen_apart_from_the_query_engine(engine: str, tmp_path) -> None:
    document = _with_sizes(query={"engine": "trino", "size": "medium"}, compute={"engine": engine})

    topology = resolve_topology(validate_deployment_profile(document))

    rendered = json.loads(topology.render_json())
    assert rendered["query"] == {"engine": "trino", "size": "medium"}
    assert rendered["compute"] == {"engine": engine}
    assert not _schema_errors(document, tmp_path)


def test_a_profile_without_engines_uses_trino_for_both() -> None:
    topology = resolve_topology(validate_deployment_profile(_with_sizes()))

    assert (topology.query_engine, topology.compute_engine) == ("trino", "trino")


@pytest.mark.parametrize(
    ("blocks", "message"),
    [
        ({"query": {"engine": "polars"}}, r"spec.query.engine must be one of \['trino', 'duckdb'\]"),
        (
            {"compute": {"engine": "flink"}},
            r"spec.compute.engine must be one of \['trino', 'polars', 'duckdb', 'spark'\]",
        ),
        ({"compute": {"engine": ["polars"]}}, "spec.compute.engine must be one of"),
        ({"compute": "polars"}, "spec.compute must be an object"),
        ({"compute": {"size": "small"}}, "spec.compute"),
    ],
)
def test_an_unknown_engine_is_refused(blocks: dict, message: str, tmp_path) -> None:
    document = _with_sizes(**blocks)

    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_the_duckdb_query_engine_is_accepted_on_slim_local_and_onprem(tmp_path) -> None:
    for fixture in ("valid_slim_local.yaml", "valid_slim_onprem.yaml"):
        document = _with_sizes(fixture, query={"engine": "duckdb"})

        assert resolve_topology(validate_deployment_profile(document)).query_engine == "duckdb"
        assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    "document",
    [
        _with_sizes(_AWS, query={"engine": "duckdb"}),
        _scaleway(query={"engine": "duckdb"}, project={"image": {"repository": "registry.example/acme/x"}}),
        _with_sizes(preset="full", query={"engine": "duckdb"}),
    ],
    ids=["aws", "scaleway", "full-preset"],
)
def test_the_duckdb_query_engine_is_refused_off_slim_local_and_onprem(document: dict) -> None:
    with pytest.raises(DeploymentProfileError, match="spec.query.engine 'duckdb' is experimental and runs only on"):
        validate_deployment_profile(document)


def _without_trino():
    document = _with_sizes(query={"engine": "duckdb"}, compute={"engine": "polars"})
    return resolve_topology(validate_deployment_profile(document))


def test_a_slim_local_stack_with_no_trino_engine_needs_no_trino() -> None:
    assert not _without_trino().trino_required


def test_a_profile_with_default_engines_needs_trino() -> None:
    assert resolve_topology(validate_deployment_profile(_with_sizes())).trino_required


@pytest.mark.parametrize(
    "change",
    [
        {"preset": Preset.FULL},
        {"provider": Provider.AWS},
        {"query_engine": QueryEngine.TRINO},
        {"compute_engine": ComputeEngine.TRINO},
    ],
    ids=["full-preset", "cloud-provider", "trino-query", "trino-compute"],
)
def test_each_condition_of_the_no_trino_rule_keeps_trino_when_it_fails(change: dict) -> None:
    assert dataclasses.replace(_without_trino(), **change).trino_required


@pytest.mark.parametrize("capability", ["analytics", "governance"])
def test_an_enabled_capability_keeps_trino_because_it_reads_through_it(capability: str) -> None:
    topology = _without_trino()
    stages = tuple(
        dataclasses.replace(stage, capabilities=dataclasses.replace(stage.capabilities, **{capability: True}))
        for stage in topology.stages
    )

    assert dataclasses.replace(topology, stages=stages).trino_required


def test_full_with_duckdb_query_is_still_refused() -> None:
    with pytest.raises(DeploymentProfileError, match="spec.query.engine 'duckdb' is experimental"):
        validate_deployment_profile(_with_sizes(preset="full", query={"engine": "duckdb"}))


_EXAMPLE_IMAGE = {"image": {"repository": "registry.example/acme/x"}}


@pytest.mark.parametrize(
    ("document", "engine"),
    [
        (_with_sizes(), "bergman"),
        (_scaleway(project=_EXAMPLE_IMAGE), "bergman"),
        (_ovhcloud(project=_EXAMPLE_IMAGE), "bergman"),
        (_with_sizes(_AWS), "trino"),
        (_with_sizes(maintenance={"engine": "trino"}), "trino"),
        (_with_sizes(maintenance={"engine": "bergman"}), "bergman"),
        # DuckDB builds Gold, but Trino is deployed to answer the queries.
        (_with_sizes(compute={"engine": "duckdb"}, maintenance={"engine": "trino"}), "trino"),
    ],
)
def test_bergman_maintains_the_tables_by_default_where_polaris_catalogs_them(
    document: dict, engine: str, tmp_path
) -> None:
    topology = resolve_topology(validate_deployment_profile(document))

    assert json.loads(topology.render_json())["maintenance"] == {"engine": engine}
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize("maintenance", [{"engine": "floe"}, "trino", {"size": "small"}])
def test_an_unknown_maintenance_setting_is_refused(maintenance: object, tmp_path) -> None:
    document = _with_sizes(maintenance=maintenance)

    with pytest.raises(DeploymentProfileError, match="spec.maintenance"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_layer_settings_left_in_the_profile_are_refused_with_the_file_they_moved_to(tmp_path) -> None:
    document = _with_sizes(maintenance={"engine": "trino", "gold": {"older_than_days": 30}})

    with pytest.raises(DeploymentProfileError, match="no longer holds gold: move it.*lakehouse_code/maintenance.yml"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_bergman_is_refused_where_polaris_does_not_run_as_on_local() -> None:
    with pytest.raises(DeploymentProfileError, match="spec.maintenance.engine 'bergman' runs only on providers"):
        validate_deployment_profile(_with_sizes(_AWS, maintenance={"engine": "bergman"}))


def test_trino_maintenance_is_refused_on_a_stack_that_deploys_no_trino() -> None:
    engines = {"query": {"engine": "duckdb"}, "compute": {"engine": "polars"}}

    with pytest.raises(DeploymentProfileError, match="spec.maintenance.engine 'trino' reuses the stack's Trino"):
        resolve_topology(validate_deployment_profile(_with_sizes(**engines, maintenance={"engine": "trino"})))


def test_a_stage_has_no_engine_of_its_own() -> None:
    document = _with_sizes()
    document["spec"]["stages"]["dev"]["query"] = {"engine": "trino"}

    with pytest.raises(DeploymentProfileError, match="spec.stages.dev.query"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("engine", ["polars", "duckdb", "spark"])
def test_an_in_pod_engine_is_refused_where_gold_is_not_catalogued_in_polaris(engine: str) -> None:
    document = _with_sizes(_AWS, compute={"engine": engine})

    with pytest.raises(DeploymentProfileError, match=f"spec.compute.engine '{engine}' runs only on providers"):
        validate_deployment_profile(document)


@pytest.mark.parametrize("engine", ["polars", "duckdb", "spark"])
@pytest.mark.parametrize("build", [_scaleway, _ovhcloud])
def test_an_in_pod_engine_runs_where_polaris_vends_no_credentials(build, engine: str, tmp_path) -> None:
    # A store without STS: the build uses the stage's key (ADR 0019 D4).
    document = build(compute={"engine": engine}, project={"image": {"repository": "registry.example/acme/x"}})

    assert resolve_topology(validate_deployment_profile(document)).compute_engine == engine
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize("engine", ["polars", "duckdb", "spark"])
def test_an_in_pod_engine_runs_on_the_customers_own_store(engine: str) -> None:
    document = _onprem_store(endpoint="https://s3.example.internal:9000")
    document["spec"]["compute"] = {"engine": engine}

    assert resolve_topology(validate_deployment_profile(document)).compute_engine == engine


def test_the_portal_is_on_unless_the_profile_turns_it_off() -> None:
    for portal in (None, {}, {"enabled": True}):
        document = _access(tls="local-ca", **({} if portal is None else {"portal": portal}))
        assert validate_deployment_profile(document).access.portal_enabled is True
    off = validate_deployment_profile(_access(tls="local-ca", portal={"enabled": False}))
    assert off.access.portal_enabled is False


@pytest.mark.parametrize("portal", ["off", {"enabled": "no"}, {"theme": "dark"}])
def test_a_malformed_portal_block_is_rejected(portal: object, tmp_path: Path) -> None:
    with pytest.raises(DeploymentProfileError, match="spec.access.portal"):
        validate_deployment_profile(_access(tls="local-ca", portal=portal))
    assert _schema_errors(_access(tls="local-ca", portal=portal), tmp_path)


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
def test_turning_the_portal_off_is_accepted_on_the_cloud_roots(provider: str) -> None:
    document = _unpublished_cloud(provider, {"portal": {"enabled": False}})
    assert validate_deployment_profile(document).access.portal_enabled is False


def _account_document(provider: str, account: object) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider, "account": account}
    if provider != "local":
        document["spec"]["provider"]["region"] = "fr-par"
    return document


@pytest.mark.parametrize(
    ("provider", "account"), [("scaleway", {"project_id": "p-1"}), ("ovhcloud", {"service": "s-1"})]
)
def test_provider_account_is_parsed_resolved_and_in_the_schema(provider: str, account: dict, tmp_path: Path) -> None:
    document = _account_document(provider, account)

    profile = validate_deployment_profile(document)

    assert profile.provider.account == next(iter(account.values()))
    assert json.loads(resolve_topology(profile).render_json())["account"] == profile.provider.account
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("provider", "account"),
    [
        ("scaleway", {"service": "s-1"}),
        ("ovhcloud", {"project_id": "p-1"}),
        ("scaleway", {"project_id": "p-1", "extra": "x"}),
        ("scaleway", {"project_id": "p-1", "service": "s-1"}),
        ("ovhcloud", {"project_id": "p-1", "service": "s-1"}),
        ("scaleway", {"project_id": ""}),
        ("scaleway", "p-1"),
        ("local", {"project_id": "p-1"}),
        ("azure", {"project_id": "p-1"}),
        ("azure", {"resource_group": ""}),
        ("azure", {"create_resource_group": True}),
        ("azure", {"resource_group": "rg", "create_resource_group": "yes"}),
        ("scaleway", {"project_id": "p-1", "resource_group": "rg"}),
    ],
)
def test_provider_account_rejects_a_wrong_key_provider_or_shape(provider: str, account: object, tmp_path: Path) -> None:
    document = _account_document(provider, account)

    with pytest.raises(DeploymentProfileError, match="spec.provider.account"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("account", "create"),
    [({"resource_group": "rg-olf"}, False), ({"resource_group": "rg-olf", "create_resource_group": True}, True)],
)
def test_azure_account_names_the_resource_group_and_defaults_create_to_false(
    account: dict, create: bool, tmp_path: Path
) -> None:
    document = _account_document("azure", account)
    document["spec"]["provider"]["region"] = "northeurope"

    profile = validate_deployment_profile(document)

    assert (profile.provider.resource_group, profile.provider.create_resource_group) == ("rg-olf", create)
    rendered = json.loads(resolve_topology(profile).render_json())
    assert (rendered["resource_group"], rendered["create_resource_group"]) == ("rg-olf", create)
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize("version", ["0.9", "0.9.2", "0.9.0-beta.1"])
def test_platform_version_accepts_a_line_or_a_release(version: str) -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["platform"] = {"version": version}

    profile = validate_deployment_profile(document)

    assert profile.platform_version == version
    assert json.loads(resolve_topology(profile).render_json())["platform_version"] == version


@pytest.mark.parametrize(
    "platform", [{"version": "0"}, {"version": "v0.9"}, {"version": 0.9}, {}, {"line": "0.9"}, "0.9"]
)
def test_platform_version_rejects_anything_else(platform: object, tmp_path: Path) -> None:
    document = _load_fixture("valid_slim_onprem.yaml")
    document["spec"]["platform"] = platform

    with pytest.raises(DeploymentProfileError, match="spec.platform"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def _with_cluster(fixture: str, **cluster: object) -> dict:
    document = _load_fixture(fixture)
    document["spec"]["cluster"] = cluster
    return document


@pytest.mark.parametrize(("value", "expected"), [(None, "latest"), ("latest", "latest"), ("1.32", "1.32")])
def test_the_kubernetes_version_is_latest_or_a_minor_and_defaults_to_latest(value, expected, tmp_path: Path) -> None:
    document = _load_fixture(_AWS)
    if value is not None:
        document["spec"]["cluster"] = {"adapter": "eks", "kubernetes_version": value}

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.kubernetes_version == expected
    assert json.loads(topology.render_json())["cluster"] == {"kubernetes_version": expected}
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("1.32.1", "minor version like '1.32', not a patch"),
        ("newest", "must be 'latest' or a minor"),
        (1.32, "must be"),
    ],
)
def test_a_patch_or_malformed_kubernetes_version_is_refused(value, message, tmp_path: Path) -> None:
    document = _with_cluster(_AWS, kubernetes_version=value)

    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("fixture", "message"),
    [("valid_slim_local.yaml", "kind pins its node image"), ("valid_slim_onprem.yaml", "not olf's")],
)
def test_local_and_onprem_refuse_a_kubernetes_version(fixture, message, tmp_path: Path) -> None:
    document = _load_fixture(fixture)
    document["spec"]["cluster"] = {"kubernetes_version": "1.32"}

    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


_CIDR_PROVIDERS = ["aws", "azure", "scaleway", "ovhcloud"]


def _cidr_document(provider: str, cidrs: object) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider, "region": "fr-par"}
    document["spec"]["cluster"] = {"api_access_cidrs": cidrs}
    return document


@pytest.mark.parametrize("provider", _CIDR_PROVIDERS)
def test_api_access_cidrs_are_parsed_resolved_and_in_the_schema(provider: str, tmp_path: Path) -> None:
    document = _cidr_document(provider, ["203.0.113.0/24", "198.51.100.7/32"])

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.api_access_cidrs == ("203.0.113.0/24", "198.51.100.7/32")
    assert json.loads(topology.render_json())["cluster"]["api_access_cidrs"] == ["203.0.113.0/24", "198.51.100.7/32"]
    assert not _schema_errors(document, tmp_path)


def test_without_api_access_cidrs_the_resolved_json_has_no_key() -> None:
    topology = resolve_topology(validate_deployment_profile(_load_fixture(_AWS)))

    assert topology.api_access_cidrs == ()
    assert "api_access_cidrs" not in json.loads(topology.render_json())["cluster"]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (["not-a-cidr"], "must be CIDR blocks"),
        (["203.0.113.5/24"], "must be CIDR blocks"),
        ([7], "must be CIDR blocks"),
        (["0.0.0.0/0"], "may not allow every address"),
        (["::/0"], "may not allow every address"),
        (["2001:db8::/32"], "IPv4"),
        ([], "non-empty list"),
        ("203.0.113.0/24", "non-empty list"),
    ],
)
def test_a_bad_api_access_cidrs_entry_is_refused(value, message: str, tmp_path: Path) -> None:
    document = _cidr_document("aws", value)

    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)


@pytest.mark.parametrize("fixture", ["valid_slim_local.yaml", "valid_slim_onprem.yaml"])
def test_local_and_onprem_refuse_api_access_cidrs(fixture: str, tmp_path: Path) -> None:
    document = _load_fixture(fixture)
    document["spec"]["cluster"] = {"api_access_cidrs": ["203.0.113.0/24"]}

    with pytest.raises(DeploymentProfileError, match="not accepted on provider"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def _nodes_document(provider: str, nodes: object) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider, "region": "fr-par"}
    document["spec"]["cluster"] = {"nodes": nodes}
    return document


@pytest.mark.parametrize(
    ("provider", "nodes"),
    [
        ("scaleway", {"type": "PRO2-S", "count": 3, "disk_gb": 150}),
        ("ovhcloud", {"type": "b3-32", "count": 3}),
        ("azure", {"type": "Standard_D4s_v5", "count": 2, "disk_gb": 30}),
        ("aws", {"type": "m7i.xlarge", "count": 2, "disk_gb": 100}),
        ("aws", {"min": 2, "max": 5}),
    ],
)
def test_the_node_pool_keys_of_each_provider_are_parsed_and_in_the_schema(provider, nodes, tmp_path: Path) -> None:
    document = _nodes_document(provider, nodes)

    topology = resolve_topology(validate_deployment_profile(document))

    assert topology.nodes == NodesSpec(**nodes)
    assert not _schema_errors(document, tmp_path)


@pytest.mark.parametrize(
    ("provider", "nodes", "message"),
    [
        ("scaleway", {}, "non-empty object"),
        ("scaleway", None, "non-empty object"),
        ("scaleway", {"min": 1, "max": 2}, "max|min"),
        ("azure", {"max": 2}, "max"),
        ("ovhcloud", {"disk_gb": 100}, "the flavor fixes it"),
        ("aws", {"min": 2}, "together"),
        ("aws", {"count": 2, "min": 1, "max": 3}, "not both"),
        ("aws", {"min": 3, "max": 2}, "may not exceed"),
        ("aws", {"count": 0}, "at least 1"),
        ("aws", {"count": True}, "at least 1"),
        ("aws", {"count": "3"}, "at least 1"),
        ("azure", {"disk_gb": 29}, "at least 30"),
        ("scaleway", {"disk_gb": 19}, "at least 20"),
        ("azure", {"type": "Standard_D2s_v5"}, "release.node-sizes.yaml"),
        ("aws", {"size": "large"}, "size"),
        ("scaleway", {"type": "PRO2-HUGE"}, "release.node-sizes.yaml"),
        ("aws", {"type": "PRO2-S"}, "release.node-sizes.yaml"),
        ("aws", {"type": ["m7i.large"]}, "release.node-sizes.yaml"),
    ],
)
def test_a_bad_node_pool_is_refused(provider, nodes, message: str, tmp_path: Path) -> None:
    document = _nodes_document(provider, nodes)

    with pytest.raises(DeploymentProfileError, match=message):
        validate_deployment_profile(document)
    # The schema cannot know the type names: those live in release/node-sizes.yaml.
    if not (nodes and "type" in nodes) and not (nodes and nodes.get("min", 0) > nodes.get("max", 99)):
        assert _schema_errors(document, tmp_path)


@pytest.mark.parametrize("fixture", ["valid_slim_local.yaml", "valid_slim_onprem.yaml"])
def test_local_and_onprem_refuse_a_node_pool(fixture: str, tmp_path: Path) -> None:
    document = _load_fixture(fixture)
    document["spec"]["cluster"] = {**document["spec"].get("cluster", {}), "nodes": {"count": 1}}

    with pytest.raises(DeploymentProfileError, match=r"spec\.cluster\.nodes is not accepted"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def _tags_document(provider: str, tags: object) -> dict:
    document = _load_fixture("valid_slim_local.yaml")
    document["spec"]["provider"] = {"type": provider, "tags": tags}
    if provider == "onprem":
        document["spec"]["provider"]["cluster"] = {"context": "kind-x"}
    elif provider != "local":
        document["spec"]["provider"]["region"] = "fr-par"
    return document


@pytest.mark.parametrize("provider", ["aws", "azure", "scaleway", "ovhcloud"])
def test_provider_tags_are_parsed_resolved_and_in_the_schema(provider: str, tmp_path: Path) -> None:
    tags = {"owner": "data-platform", "cost-center": "4410"}
    document = _tags_document(provider, tags)

    profile = validate_deployment_profile(document)

    assert dict(profile.provider.tags) == tags
    assert json.loads(resolve_topology(profile).render_json())["tags"] == tags
    assert not _schema_errors(document, tmp_path)


def test_a_profile_without_tags_resolves_without_a_tags_key() -> None:
    profile = validate_deployment_profile(_load_fixture("valid_slim_local.yaml"))

    assert "tags" not in json.loads(resolve_topology(profile).render_json())


@pytest.mark.parametrize(
    ("provider", "tags"),
    [
        ("local", {"owner": "x"}),
        ("onprem", {"owner": "x"}),
        ("scaleway", {}),
        ("scaleway", ["owner=x"]),
        ("scaleway", {"cost-center": 4410}),
        ("scaleway", {"owner": ""}),
        ("scaleway", {"": "x"}),
        ("scaleway", {"a=b": "x"}),
        ("scaleway", {"a,b": "x"}),
        ("azure", {"a/b": "x"}),
        ("scaleway", {" owner": "x"}),
        ("aws", {"k" * 129: "x"}),
        ("aws", {"owner": "v" * 257}),
        ("aws", {"owner": "${var.x}"}),
        ("aws", {"owner": "%{if true}x%{endif}"}),
        ("aws", {"${x}": "y"}),
    ],
)
def test_provider_tags_reject_a_refused_provider_shape_key_or_value(
    provider: str, tags: object, tmp_path: Path
) -> None:
    document = _tags_document(provider, tags)

    with pytest.raises(DeploymentProfileError, match="spec.provider.tags"):
        validate_deployment_profile(document)
    assert _schema_errors(document, tmp_path)


def test_legacy_single_stage_topology_carries_the_azure_resource_group() -> None:
    topology = legacy_single_stage_topology(
        provider=Provider.AZURE,
        preset=Preset.SLIM,
        region="northeurope",
        resource_group="rg-olf",
        create_resource_group=True,
    )

    assert (topology.resource_group, topology.create_resource_group) == ("rg-olf", True)
