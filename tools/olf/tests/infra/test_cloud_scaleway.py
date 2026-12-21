from __future__ import annotations

import base64
import json
import stat
from pathlib import Path
from typing import Any

import pytest
import requests
import yaml
from _cloud_support import (
    SCALEWAY_ENV,
    published_access_config,
    scaleway_context,
    sized_cloud_config,
    unpublished_access_config,
    with_tags,
)
from _tooling_support import RecordingRunner
from botocore.exceptions import ClientError

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import Provider, resolve_topology, validate_deployment_profile
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud import scaleway
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.scaleway import OPERATOR_NAMESPACE, OPERATOR_SECRET_NAME, ScalewayBackend

_TOOLS = ("terraform", "docker", "kind", "kubectl", "helm", "aws", "az")
_CLUSTER_ID = "11111111-2222-3333-4444-555555555555"
_ENV = SCALEWAY_ENV
_SECRET = _ENV["SCW_SECRET_KEY"]
_FACTS = FoundationFacts(
    cluster_name="k8s-legacy",
    kube_context=f"k8s-legacy-{_CLUSTER_ID}",
    project_code_repository="",
    scaleway_region="fr-par",
)


class _Api:
    """`requests.get` stand-in: records each call and answers from a path-suffix table."""

    def __init__(self, answers: dict[str, requests.Response]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        self.calls.append((url, headers))
        for suffix, response in self.answers.items():
            if url.endswith(suffix):
                return response
        return _response(404)


def _response(status: int, body: Any = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body if body is not None else {}).encode()
    return response


def _config(tmp_path: Path, environ: dict[str, str] | None = None) -> CloudDeploymentConfig:
    return CloudDeploymentConfig.from_environment(
        {"PROJECT_CODE_IMAGE_REPOSITORY": "ghcr.io/acme/code"} if environ is None else environ,
        context=scaleway_context(tmp_path),
    )


def test_a_deployment_without_a_project_image_repository_stops_before_the_cluster(tmp_path: Path) -> None:
    with pytest.raises(DeploymentPreconditionError, match="spec.project.image.repository"):
        ScalewayBackend().foundation_apply_variables(_config(tmp_path, {}), SCALEWAY_ENV)
    # Teardown still works without one.
    assert ScalewayBackend().foundation_destroy_variables(_config(tmp_path, {}), SCALEWAY_ENV)["region"] == "fr-par"


def _toolkit(runner: RecordingRunner) -> Toolkit:
    from olf.common.tooling.docker import Docker
    from olf.common.tooling.helm import Helm
    from olf.common.tooling.kind import Kind
    from olf.common.tooling.kubectl import Kubectl
    from olf.common.tooling.terraform import Terraform

    resolver = PathExecutableResolver(overrides={t: Path(t) for t in _TOOLS})
    return Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )


def test_preflight_names_every_missing_credential_variable(tmp_path: Path) -> None:
    env = {name: value for name, value in _ENV.items() if name not in ("SCW_SECRET_KEY", "SCW_DEFAULT_ORGANIZATION_ID")}

    with pytest.raises(DeploymentPreconditionError) as excinfo:
        ScalewayBackend().preflight(_toolkit(RecordingRunner()), env=env)

    assert "SCW_SECRET_KEY" in str(excinfo.value)
    assert "SCW_DEFAULT_ORGANIZATION_ID" in str(excinfo.value)
    assert "SCW_ACCESS_KEY" not in str(excinfo.value)


def test_preflight_verifies_the_key_with_the_iam_api(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Api({f"/api-keys/{_ENV['SCW_ACCESS_KEY']}": _response(200)})
    monkeypatch.setattr(requests, "get", api)

    ScalewayBackend().preflight(_toolkit(RecordingRunner()), env=_ENV)

    assert api.calls == [
        (f"https://api.scaleway.com/iam/v1alpha1/api-keys/{_ENV['SCW_ACCESS_KEY']}", {"X-Auth-Token": _SECRET})
    ]


def test_preflight_reports_a_key_scaleway_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(requests, "get", _Api({"": _response(403)}))

    with pytest.raises(DeploymentPreconditionError, match="did not accept") as excinfo:
        ScalewayBackend().preflight(_toolkit(RecordingRunner()), env=_ENV)

    assert _SECRET not in str(excinfo.value)


def test_foundation_variables_default_to_the_profile_region_and_the_cheapest_kapsule_node(tmp_path: Path) -> None:
    variables = ScalewayBackend().foundation_apply_variables(_config(tmp_path), _ENV)

    assert variables == {
        "region": "fr-par",
        "project_id": _ENV["SCW_DEFAULT_PROJECT_ID"],
        "cluster_name": "k8s-legacy",
        "private_network_name": "pn-legacy",
        "node_type": "DEV1-XL",
        "node_count": "2",
    }
    assert ScalewayBackend().foundation_destroy_variables(_config(tmp_path), _ENV) == variables


def test_scw_root_volume_gb_reaches_the_foundation_variables(tmp_path: Path) -> None:
    variables = ScalewayBackend().foundation_apply_variables(_config(tmp_path), {**_ENV, "SCW_ROOT_VOLUME_GB": "150"})

    assert variables["root_volume_size_gb"] == "150"
    assert "root_volume_size_gb" not in ScalewayBackend().foundation_apply_variables(_config(tmp_path), _ENV)


@pytest.mark.parametrize("value", ["19", "abc", "1.5"])
def test_scw_root_volume_gb_below_the_kapsule_minimum_is_refused(tmp_path: Path, value: str) -> None:
    with pytest.raises(DeploymentPreconditionError, match="SCW_ROOT_VOLUME_GB"):
        ScalewayBackend().foundation_apply_variables(_config(tmp_path), {**_ENV, "SCW_ROOT_VOLUME_GB": value})


@pytest.mark.parametrize(
    ("sizes", "pool"),
    [
        ({"dev": "small"}, ("DEV1-XL", "2")),
        ({"dev": "medium"}, ("DEV1-XL", "3")),
        ({"dev": "large"}, ("PRO2-S", "3")),
        # The shared Trino runs at the largest enabled stage's size, so the pool follows it.
        ({"dev": "small", "uat": "large"}, ("PRO2-S", "3")),
    ],
)
def test_node_pool_follows_the_largest_stage_query_size(
    tmp_path: Path, sizes: dict[str, str], pool: tuple[str, str]
) -> None:
    config = sized_cloud_config(tmp_path, Provider.SCALEWAY, **sizes)
    variables = ScalewayBackend().foundation_apply_variables(config, _ENV)

    assert (variables["node_type"], variables["node_count"]) == pool


def test_node_sizing_environment_variables_are_ignored(tmp_path: Path) -> None:
    environ = {**_ENV, "SCW_NODE_TYPE": "PRO2-S", "SCW_NODE_COUNT": "9"}

    variables = ScalewayBackend().foundation_apply_variables(_config(tmp_path), environ)

    assert (variables["node_type"], variables["node_count"]) == ("DEV1-XL", "2")


def test_foundation_facts_come_from_the_foundation_outputs(tmp_path: Path) -> None:
    contract = {"region": "nl-ams", "project_id": "x"}

    class _Runner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            super().run(command, **kwargs)
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            name = argv[-1]
            stdout = {
                "cluster_name": "k8s-legacy",
                "kube_context": _FACTS.kube_context,
                "foundation_contract": json.dumps(contract),
            }[name]
            return CommandResult(argv=tuple(argv), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)

    facts = ScalewayBackend().resolve_foundation_facts(_toolkit(_Runner()), foundation_terraform_dir=tmp_path, env=_ENV)

    assert facts == FoundationFacts("k8s-legacy", _FACTS.kube_context, "", scaleway_region="nl-ams")


def _kubeconfig() -> str:
    document = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "admin@k8s-legacy",
        "contexts": [{"name": "admin@k8s-legacy", "context": {"cluster": "k8s-legacy", "user": "admin"}}],
        "clusters": [{"name": "k8s-legacy", "cluster": {"server": "https://example.invalid"}}],
        "users": [{"name": "admin", "user": {"token": "cluster-token"}}],
    }
    return base64.b64encode(yaml.safe_dump(document).encode()).decode()


def test_the_kubeconfig_is_written_owner_only_under_the_foundations_context_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _Api({f"/clusters/{_CLUSTER_ID}/kubeconfig": _response(200, {"content": _kubeconfig()})})
    monkeypatch.setattr(requests, "get", api)
    path = tmp_path / "kubeconfigs" / "scaleway.yaml"
    path.parent.mkdir()
    path.write_text("stale")
    path.chmod(0o644)

    ScalewayBackend().update_kubeconfig(_toolkit(RecordingRunner()), _FACTS, kubeconfig_path=path, env=_ENV)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    written = yaml.safe_load(path.read_text())
    assert written["current-context"] == _FACTS.kube_context
    assert [context["name"] for context in written["contexts"]] == [_FACTS.kube_context]
    assert api.calls[0][0] == f"https://api.scaleway.com/k8s/v1/regions/fr-par/clusters/{_CLUSTER_ID}/kubeconfig"


@pytest.mark.parametrize(("status", "reachable"), [(200, True), (404, False)])
def test_a_cluster_is_reachable_when_the_api_still_knows_it(
    monkeypatch: pytest.MonkeyPatch, status: int, reachable: bool
) -> None:
    monkeypatch.setattr(requests, "get", _Api({f"/clusters/{_CLUSTER_ID}": _response(status)}))

    assert ScalewayBackend().cluster_reachable(_toolkit(RecordingRunner()), _FACTS, env=_ENV) is reachable


def test_the_operator_key_reaches_the_cluster_on_stdin_never_in_argv(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner()

    ScalewayBackend().before_platform_apply(config, _toolkit(runner), _FACTS, env=_ENV)

    (call,) = runner.calls
    assert call.argv[-2:] == ["-f", "-"]
    assert all(_SECRET not in part for part in call.argv)
    items = {item["kind"]: item for item in json.loads(call.kwargs["input_text"])["items"]}
    assert items["Secret"]["metadata"] == {"name": OPERATOR_SECRET_NAME, "namespace": OPERATOR_NAMESPACE}
    assert items["Secret"]["stringData"] == {"SCW_SECRET_KEY": _SECRET}


def test_platform_variables_fill_the_root_and_carry_no_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scaleway, "scaleway_key_principal", lambda environ: "user_id:abc")
    config = _config(tmp_path)
    backend = ScalewayBackend(_ENV)

    variables = backend.platform_apply_variables(config, _FACTS)

    state_bucket = variables["foundation_state_bucket"]
    assert state_bucket.startswith("legacy-tfstate-")
    assert variables["foundation_state_key"] == "openlakeforge/legacy/foundation.tfstate"
    assert variables["foundation_state_region"] == "fr-par"
    assert variables["cloud_provider"] == "scaleway"
    assert variables["organization_id"] == _ENV["SCW_DEFAULT_ORGANIZATION_ID"]
    assert variables["admin_principal"] == "user_id:abc"
    assert variables["operator_secret_name"] == OPERATOR_SECRET_NAME
    assert variables["operator_secret_namespace"] == OPERATOR_NAMESPACE
    assert json.loads(variables["bucket_names"])["dev"]["bronze"] == "legacy-dev-bronze"
    assert variables["ops_bucket_name"] == "legacy-ops"
    # Sizes the metrics volume; a managed store has none to size.
    assert variables["storage_size"] == "small"
    assert json.loads(variables["query_sizing"])["size"] == "small"
    assert variables["stage_source_egress_ports"] == "{}"
    assert {"trino_chart_package_path", "dagster_chart_package_path", "polaris_chart_package_path"} <= set(variables)
    assert all(_SECRET not in value and _ENV["SCW_ACCESS_KEY"] not in value for value in variables.values())
    assert backend.platform_destroy_variables(config, _FACTS) == variables


def test_platform_variables_carry_the_access_inputs_only_with_spec_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scaleway, "scaleway_key_principal", lambda environ: "user_id:abc")
    backend = ScalewayBackend(_ENV | {"PLATFORM_API_IMAGE": "ghcr.io/acme/api:1"})

    with_access = backend._platform_variables(unpublished_access_config(tmp_path, Provider.SCALEWAY), _FACTS)
    without = backend._platform_variables(_config(tmp_path), _FACTS)

    assert with_access["access_base_domain"] == "olf.localhost"
    assert with_access["access_tls"] == "none"
    assert with_access["platform_api_image"] == "ghcr.io/acme/api:1"
    assert "traefik_chart_package_path" in with_access
    # The image rides without spec.access: the alert evaluator runs from it.
    assert not {"access_base_domain", "access_tls", "traefik_chart_package_path"} & set(without)


def test_an_image_the_profile_declares_is_the_project_repository(tmp_path: Path) -> None:
    profile = validate_deployment_profile(
        {
            "apiVersion": "openlakeforge.io/v1beta1",
            "kind": "DeploymentProfile",
            "metadata": {"name": "acme"},
            "spec": {
                "provider": {"type": "scaleway", "region": "fr-par"},
                "preset": "slim",
                "stages": {"dev": {"enabled": True}},
                "project": {"image": {"repository": "ghcr.io/acme/code"}},
            },
        }
    )
    context = DeploymentContext.scaleway(repo_root=tmp_path, topology=resolve_topology(profile))

    config = CloudDeploymentConfig.from_environment({}, context=context)

    assert config.images.project_code_repository == "ghcr.io/acme/code"
    assert context.topology.region == "fr-par"
    # The profile also wins over an environment override, as activation's pull Secret follows the profile.
    overridden = CloudDeploymentConfig.from_environment(
        {"PROJECT_CODE_IMAGE_REPOSITORY": "ghcr.io/other/code"}, context=context
    )
    assert overridden.images.project_code_repository == "ghcr.io/acme/code"


def test_the_commands_environment_maps_scaleway_keys_to_the_state_backends_names(tmp_path: Path) -> None:
    context = DeploymentContext.scaleway(repo_root=tmp_path)

    env = context.command_env(base=_ENV)

    assert env["AWS_SECRET_ACCESS_KEY"] == _SECRET
    assert env["AWS_ACCESS_KEY_ID"].startswith(_ENV["SCW_ACCESS_KEY"])


def test_scaleway_pulls_from_ghcr_and_forwards_trino_only(tmp_path: Path) -> None:
    backend = ScalewayBackend()

    assert backend.artifact_transport() == "direct"
    assert backend.cleanup_polaris_jobs_before_apply() is False
    assert [target.label for target in backend.forward_base_targets()] == ["trino"]
    assert backend.foundation_tfvars_file({}, repo_root=tmp_path, foundation_terraform_dir=tmp_path) is None


def test_a_bucket_missing_from_state_but_present_in_scaleway_is_adopted_by_the_apply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prefix = 'module.scaleway_object_storage[0].scaleway_object_bucket.this["{}"]'
    in_state = {prefix.format("tracked")}
    in_scaleway = {"tracked", "orphaned", "ops"}
    monkeypatch.setattr(scaleway, "s3_client", lambda *args, **kwargs: None)
    monkeypatch.setattr(scaleway, "state_has_resource", lambda terraform, directory, addr, env=None: addr in in_state)
    monkeypatch.setattr(scaleway, "bucket_exists", lambda client, bucket: bucket in in_scaleway)
    runner = RecordingRunner()

    adopt = ScalewayBackend().before_platform_apply_attempt(
        _config(tmp_path),
        _toolkit(runner),
        _FACTS,
        platform_dir=tmp_path,
        var_files=(),
        variables={
            "bucket_names": json.dumps({"dev": {"bronze": "tracked", "silver": "orphaned"}}),
            "ops_bucket_name": "ops",
        },
        env=_ENV,
    )

    project = _ENV["SCW_DEFAULT_PROJECT_ID"]
    assert adopt is not None
    assert json.loads(adopt["adopt_scaleway_buckets"]) == {b: f"fr-par/{b}@{project}" for b in ("orphaned", "ops")}
    # No CLI import: it cannot plan the root's apply-time for_each keys on a fresh stack.
    assert not [call for call in runner.calls if "import" in call.argv]


class _S3:
    """HeadBucket answers 404 `hidden` times for a bucket created here, then 200; `create_error` fails the create."""

    def __init__(self, existing: set[str], *, hidden: int = 0, create_error: str | None = None) -> None:
        self.buckets = set(existing)
        self.hidden = hidden
        self.create_error = create_error
        self.created: list[str] = []
        self.heads: list[str] = []

    def create_bucket(self, Bucket: str) -> None:  # noqa: N803 - boto3 keyword
        if self.create_error:
            raise ClientError({"Error": {"Code": self.create_error}}, "CreateBucket")
        self.created.append(Bucket)

    def head_bucket(self, Bucket: str) -> None:  # noqa: N803 - boto3 keyword
        self.heads.append(Bucket)
        if Bucket in self.buckets:
            return
        if Bucket in self.created:
            if self.hidden <= 0:
                return
            self.hidden -= 1
        raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")


def _prepare_buckets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, client: _S3) -> dict[str, str]:
    monkeypatch.setattr(scaleway, "s3_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(scaleway, "state_has_resource", lambda terraform, directory, addr, env=None: False)
    monkeypatch.setattr(scaleway.time, "sleep", lambda seconds: None)
    adopt = ScalewayBackend().before_platform_apply_attempt(
        _config(tmp_path),
        _toolkit(RecordingRunner()),
        _FACTS,
        platform_dir=tmp_path,
        var_files=(),
        variables={"bucket_names": json.dumps({"dev": {"bronze": "fresh"}}), "ops_bucket_name": "ops"},
        env=_ENV,
    )
    assert adopt is not None
    return json.loads(adopt["adopt_scaleway_buckets"])


def test_a_missing_bucket_is_created_and_polled_until_three_head_bucket_successes_then_adopted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _S3({"ops"}, hidden=2)

    adopted = _prepare_buckets(monkeypatch, tmp_path, client)

    assert client.created == ["fresh"]  # the existing ops bucket is not re-created
    assert client.heads.count("fresh") == 1 + 2 + 3  # the existence check, two 404s, three 200s
    assert adopted == {b: f"fr-par/{b}@{_ENV['SCW_DEFAULT_PROJECT_ID']}" for b in ("fresh", "ops")}


def test_a_bucket_that_never_becomes_visible_fails_naming_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(DeploymentPreconditionError, match=r"'fresh'.*#1707"):
        _prepare_buckets(monkeypatch, tmp_path, _S3({"ops"}, hidden=10**6))


def test_a_bucket_name_owned_by_another_account_fails_instead_of_being_imported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(DeploymentPreconditionError, match="another Scaleway account"):
        _prepare_buckets(monkeypatch, tmp_path, _S3({"ops"}, create_error="BucketAlreadyExists"))


class _Versions:
    """ListObjectVersions: `Versions` and `DeleteMarkers` per bucket, in two pages; records the buckets read."""

    def __init__(self, held: dict[str, tuple[int, int]]) -> None:
        self.held = held
        self.listed: list[str] = []

    def head_bucket(self, Bucket: str) -> None:  # noqa: N803 - boto3 keyword
        if Bucket not in self.held:
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")

    def get_paginator(self, operation: str) -> _Versions:
        assert operation == "list_object_versions"
        return self

    def paginate(self, Bucket: str) -> list[dict[str, list[dict[str, str]]]]:  # noqa: N803 - boto3 keyword
        self.listed.append(Bucket)
        versions, markers = self.held[Bucket]
        return [{"Versions": [{}] * versions}, {"DeleteMarkers": [{}] * markers}]


def test_bucket_counts_cover_versions_and_markers_of_existing_buckets_and_never_the_state_bucket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _Versions({"legacy-dev-bronze": (3, 2), "legacy-ops": (0, 0)})  # the other layer buckets do not exist
    monkeypatch.setattr(scaleway, "s3_client", lambda *args, **kwargs: client)

    counts = ScalewayBackend(_ENV).bucket_object_counts(
        _config(tmp_path), _toolkit(RecordingRunner()), _FACTS, env=_ENV
    )

    assert counts == {"legacy-dev-bronze": 5, "legacy-ops": 0}
    assert not any("tfstate" in bucket for bucket in client.listed)


def test_emptying_runs_a_targeted_apply_with_force_destroy_and_hands_the_variable_to_the_destroy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(scaleway, "scaleway_key_principal", lambda environ: "user_id:abc")
    monkeypatch.setattr(scaleway, "init_terraform", lambda *args, **kwargs: None)
    runner = RecordingRunner()
    backend = ScalewayBackend(_ENV)
    config, tools = _config(tmp_path), _toolkit(runner)

    assert backend.before_platform_destroy(config, tools, _FACTS, empty_buckets=False, env=_ENV) is None
    assert runner.calls == []  # a destroy that empties nothing never touches force_destroy

    extra = backend.before_platform_destroy(config, tools, _FACTS, empty_buckets=True, env=_ENV)

    (apply,) = runner.calls
    assert apply.argv[2] == "apply"
    assert "-var=empty_buckets_on_destroy=true" in apply.argv
    assert "-target=module.scaleway_object_storage[0].scaleway_object_bucket.this" in apply.argv
    assert extra == {"empty_buckets_on_destroy": "true"}
    # Deploy never sets it: only the destroy path adds it.
    assert "empty_buckets_on_destroy" not in backend.platform_apply_variables(config, _FACTS)


def test_a_published_domain_passes_acme_and_the_issuer_to_the_root_and_an_unpublished_one_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scaleway, "scaleway_key_principal", lambda environ: "user_id:abc")
    backend = ScalewayBackend(_ENV | {"PLATFORM_API_IMAGE": "ghcr.io/acme/api:1"})

    published = backend._platform_variables(published_access_config(tmp_path, Provider.SCALEWAY), _FACTS)
    unpublished = backend._platform_variables(unpublished_access_config(tmp_path, Provider.SCALEWAY), _FACTS)

    assert (published["access_base_domain"], published["access_tls"]) == ("data.example.com", "acme")
    assert published["access_acme_email"] == "ops@example.com"
    assert published["identity_issuer"] == "github"
    assert json.loads(published["identity_github"])["oauth_app_secret_ref"]["name"] == "github-oauth-app"
    assert "access_acme_dns01" not in published  # HTTP-01 stays the default
    assert not {"access_acme_email", "identity_issuer", "identity_github"} & set(unpublished)


def test_a_scaleway_foundation_with_empty_outputs_is_refreshed_before_a_destroy(tmp_path: Path) -> None:
    from _cloud_support import FoundationStateRunner

    from olf.infra.deployment.cloud import foundation

    backend = ScalewayBackend()
    runner = FoundationStateRunner([backend.foundation_state_resource_addr(), "scaleway_vpc_private_network.this"])

    restored = foundation.restore_foundation_outputs(
        _config(tmp_path), _toolkit(runner), backend, environ=_ENV, env=_ENV
    )

    assert restored
    (refresh,) = [c for c in runner.calls if "-refresh-only" in c.argv]
    # The destroy variables: the apply ones need a project image, which a destroy does not have.
    assert any(arg.startswith("-var=cluster_name=") for arg in refresh.argv)


def _pinned_context(tmp_path: Path, project: str) -> DeploymentContext:
    topology = resolve_topology(
        validate_deployment_profile(
            {
                "apiVersion": "openlakeforge.io/v1beta1",
                "kind": "DeploymentProfile",
                "metadata": {"name": "legacy"},
                "spec": {
                    "provider": {"type": "scaleway", "region": "fr-par", "account": {"project_id": project}},
                    "preset": "slim",
                    "stages": {"dev": {"enabled": True}},
                },
            }
        )
    )
    return DeploymentContext.scaleway(repo_root=tmp_path, topology=topology)


def test_the_profile_project_replaces_the_environment_variable_everywhere(tmp_path: Path) -> None:
    context = _pinned_context(tmp_path, "profile-project")
    shell = {k: v for k, v in _ENV.items() if k != "SCW_DEFAULT_PROJECT_ID"}

    env = context.command_env(base=shell)
    config = CloudDeploymentConfig.from_environment(
        {"PROJECT_CODE_IMAGE_REPOSITORY": "ghcr.io/acme/code"}, context=context
    )

    assert env["SCW_DEFAULT_PROJECT_ID"] == "profile-project"
    assert ScalewayBackend().foundation_apply_variables(config, env)["project_id"] == "profile-project"
    assert context.command_env(base=_ENV | {"SCW_DEFAULT_PROJECT_ID": "profile-project"})  # same value is fine


def test_a_shell_project_other_than_the_profile_is_refused_before_any_cloud_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _Api({})
    monkeypatch.setattr(requests, "get", api)

    with pytest.raises(DeploymentPreconditionError) as excinfo:
        _pinned_context(tmp_path, "profile-project").command_env(base=_ENV)

    assert _ENV["SCW_DEFAULT_PROJECT_ID"] in str(excinfo.value)
    assert "profile-project" in str(excinfo.value)
    assert api.calls == []


def test_the_provider_resolves_the_profile_project_once_for_every_backend_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.infra.deployment.engine import build_provider

    monkeypatch.setattr(scaleway, "scaleway_key_principal", lambda environ: "user_id:abc")
    shell = {k: v for k, v in _ENV.items() if k != "SCW_DEFAULT_PROJECT_ID"}
    provider = build_provider(_pinned_context(tmp_path, "1a2b3c4d-1111"), environ=shell)

    destroy = provider.backend.foundation_destroy_variables(provider.config, provider._environ)
    platform = provider.backend._platform_variables(provider.config, _FACTS)

    assert destroy["project_id"] == "1a2b3c4d-1111"
    assert platform["foundation_state_bucket"] == "legacy-tfstate-1a2b3c4d"


def test_the_legacy_profile_shorthand_keeps_the_pinned_project_and_its_mismatch_check(tmp_path: Path) -> None:
    from olf.common.profile import Preset, legacy_single_stage_topology

    topology = legacy_single_stage_topology(
        provider=Provider.SCALEWAY, preset=Preset.SLIM, region="fr-par", account="profile-project"
    )
    context = DeploymentContext.scaleway(repo_root=tmp_path, topology=topology)

    assert context.command_env(base={})["SCW_DEFAULT_PROJECT_ID"] == "profile-project"
    with pytest.raises(DeploymentPreconditionError, match="profile-project"):
        context.command_env(base=_ENV)


def test_profile_tags_reach_the_foundation_as_key_value_strings_and_the_buckets_as_a_map(tmp_path: Path) -> None:
    plain = _config(tmp_path)
    tagged = with_tags(plain, {"owner": "data-platform", "cost-center": "4410"})

    assert "tags" not in ScalewayBackend().foundation_apply_variables(plain, _ENV)
    foundation = ScalewayBackend().foundation_apply_variables(tagged, _ENV)
    assert json.loads(foundation["tags"]) == ["owner=data-platform", "cost-center=4410"]
