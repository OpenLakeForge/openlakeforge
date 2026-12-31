from __future__ import annotations

import base64
import json
import stat
from pathlib import Path
from typing import Any

import pytest
import requests
from _cloud_support import (
    OVHCLOUD_ENV,
    published_access_config,
    sized_cloud_config,
    unpublished_access_config,
    with_tags,
)
from _tooling_support import RecordingRunner, _toolkit
from botocore.exceptions import ClientError

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import Provider
from olf.common.tooling.process import CommandResult
from olf.infra.deployment.cloud import ovhcloud
from olf.infra.deployment.cloud.aws import AwsBackend
from olf.infra.deployment.cloud.azure import AzureBackend
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.ovhcloud import OPERATOR_SECRET_NAME, OvhcloudBackend
from olf.infra.deployment.cloud.s3_cloud import OPERATOR_NAMESPACE
from olf.infra.deployment.cloud.scaleway import ScalewayBackend

_ENV = OVHCLOUD_ENV
_SECRET = _ENV["OVH_CLIENT_SECRET"]
_KUBECONFIG = "apiVersion: v1\nkind: Config\nusers:\n- name: admin\n  user: {token: cluster-token}\n"
_FACTS = FoundationFacts(
    cluster_name="k8s-legacy",
    kube_context="kubernetes-admin@k8s-legacy",
    project_code_repository="",
    kubeconfig=_KUBECONFIG,
)


def _response(status: int, body: Any = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body if body is not None else {}).encode()
    return response


def _config(tmp_path: Path, region: str | None = "GRA11") -> CloudDeploymentConfig:
    from olf.common.profile import resolve_topology, validate_deployment_profile

    profile = validate_deployment_profile(
        {
            "apiVersion": "openlakeforge.io/v1beta1",
            "kind": "DeploymentProfile",
            "metadata": {"name": "legacy"},
            "spec": {
                "provider": {"type": "ovhcloud", **({"region": region} if region else {})},
                "preset": "slim",
                "stages": {"dev": {"enabled": True}},
                "project": {"image": {"repository": "ghcr.io/acme/code"}},
            },
        }
    )
    context = DeploymentContext.ovhcloud(repo_root=tmp_path, topology=resolve_topology(profile))
    return CloudDeploymentConfig.from_environment({}, context=context)


def test_preflight_names_every_missing_variable_and_no_value() -> None:
    env = {name: value for name, value in _ENV.items() if name not in ("OVH_CLIENT_SECRET", "OVH_S3_ACCESS_KEY")}

    with pytest.raises(DeploymentPreconditionError) as excinfo:
        OvhcloudBackend().preflight(_toolkit(RecordingRunner()), env=env)

    message = str(excinfo.value)
    assert "OVH_CLIENT_SECRET" in message and "OVH_S3_ACCESS_KEY" in message
    assert "OVH_CLIENT_ID" not in message
    assert all(value not in message for value in env.values())


def test_preflight_takes_a_token_then_reads_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    posts: list[tuple[str, dict[str, str]]] = []
    gets: list[tuple[str, dict[str, str]]] = []
    monkeypatch.setattr(
        requests,
        "post",
        lambda url, *, data, timeout: posts.append((url, data)) or _response(200, {"access_token": "tok"}),
    )
    monkeypatch.setattr(requests, "get", lambda url, *, headers, timeout: gets.append((url, headers)) or _response(200))

    OvhcloudBackend().preflight(_toolkit(RecordingRunner()), env=_ENV)

    assert posts == [
        (
            "https://www.ovh.com/auth/oauth2/token",
            {
                "grant_type": "client_credentials",
                "client_id": _ENV["OVH_CLIENT_ID"],
                "client_secret": _SECRET,
                "scope": "all",
            },
        )
    ]
    assert gets == [
        (
            f"https://eu.api.ovh.com/1.0/cloud/project/{_ENV['OVH_CLOUD_PROJECT_SERVICE']}",
            {"Authorization": "Bearer tok"},
        )
    ]


def test_preflight_reports_a_rejected_service_account_without_its_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(requests, "post", lambda url, *, data, timeout: _response(401))

    with pytest.raises(DeploymentPreconditionError, match="OVH_CLIENT_ID") as excinfo:
        OvhcloudBackend().preflight(_toolkit(RecordingRunner()), env=_ENV)

    assert _SECRET not in str(excinfo.value)


def test_foundation_variables_default_to_the_profile_region(tmp_path: Path) -> None:
    variables = OvhcloudBackend().foundation_apply_variables(_config(tmp_path), _ENV)

    assert variables == {
        "ovh_endpoint": "ovh-eu",
        "service_name": _ENV["OVH_CLOUD_PROJECT_SERVICE"],
        "region": "GRA11",
        "cluster_name": "k8s-legacy",
        "flavor_name": "b3-16",
        "node_count": "2",
    }
    assert OvhcloudBackend().foundation_destroy_variables(_config(tmp_path), _ENV) == variables


@pytest.mark.parametrize(
    ("sizes", "pool"),
    [
        ({"dev": "small"}, ("b3-16", "2")),
        ({"dev": "medium"}, ("b3-16", "3")),
        ({"dev": "large"}, ("b3-32", "3")),
        # The shared Trino runs at the largest enabled stage's size, so the pool follows it.
        ({"dev": "small", "uat": "large"}, ("b3-32", "3")),
    ],
)
def test_node_pool_follows_the_largest_stage_query_size(
    tmp_path: Path, sizes: dict[str, str], pool: tuple[str, str]
) -> None:
    config = sized_cloud_config(tmp_path, Provider.OVHCLOUD, **sizes)
    variables = OvhcloudBackend().foundation_apply_variables(config, _ENV)

    assert (variables["flavor_name"], variables["node_count"]) == pool


def test_node_sizing_environment_variables_are_ignored(tmp_path: Path) -> None:
    environ = {**_ENV, "OVH_FLAVOR": "b3-8", "OVH_NODE_COUNT": "9"}

    variables = OvhcloudBackend().foundation_apply_variables(_config(tmp_path), environ)

    assert (variables["flavor_name"], variables["node_count"]) == ("b3-16", "2")


def test_an_ovhcloud_profile_without_a_region_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(Exception, match=r"provider\.region is required for ovhcloud \(e\.g\. GRA11\)"):
        _config(tmp_path, region=None)


@pytest.mark.parametrize("endpoint", ["ovh-ca", "ovh-us"])
def test_preflight_rejects_an_endpoint_other_than_ovh_eu(endpoint: str) -> None:
    with pytest.raises(DeploymentPreconditionError, match="only ovh-eu is supported"):
        OvhcloudBackend().preflight(_toolkit(RecordingRunner()), env={**_ENV, "OVH_ENDPOINT": endpoint})


def test_foundation_facts_carry_the_sensitive_kubeconfig_out_of_the_repr(tmp_path: Path) -> None:
    outputs = {"cluster_name": "k8s-legacy", "kube_context": _FACTS.kube_context, "kubeconfig": _KUBECONFIG}

    class _Runner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            super().run(command, **kwargs)
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            return CommandResult(
                argv=tuple(argv), returncode=0, stdout=outputs[argv[-1]], stderr="", duration_seconds=0.0
            )

    facts = OvhcloudBackend().resolve_foundation_facts(_toolkit(_Runner()), foundation_terraform_dir=tmp_path, env=_ENV)

    assert facts == _FACTS
    assert "cluster-token" not in repr(facts)


def test_the_kubeconfig_is_written_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "ovhcloud.yaml"
    path.write_text("stale")
    path.chmod(0o644)

    OvhcloudBackend().update_kubeconfig(_toolkit(RecordingRunner()), _FACTS, kubeconfig_path=path, env=_ENV)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == _KUBECONFIG


def test_an_empty_kubeconfig_output_fails_closed(tmp_path: Path) -> None:
    facts = FoundationFacts("k8s-legacy", _FACTS.kube_context, "")
    path = tmp_path / "ovhcloud.yaml"

    with pytest.raises(DeploymentPreconditionError, match="kubeconfig"):
        OvhcloudBackend().update_kubeconfig(_toolkit(RecordingRunner()), facts, kubeconfig_path=path, env=_ENV)

    assert not path.exists()


def test_the_api_credentials_reach_the_cluster_on_stdin_in_an_operator_namespace(tmp_path: Path) -> None:
    runner = RecordingRunner()

    OvhcloudBackend().before_platform_apply(_config(tmp_path), _toolkit(runner), _FACTS, env=_ENV)

    (call,) = runner.calls
    assert call.argv[-2:] == ["-f", "-"]
    assert all(_SECRET not in part for part in call.argv)
    items = {item["kind"]: item for item in json.loads(call.kwargs["input_text"])["items"]}
    assert items["Namespace"]["metadata"] == {"name": OPERATOR_NAMESPACE}
    assert items["Secret"]["metadata"] == {"name": OPERATOR_SECRET_NAME, "namespace": OPERATOR_NAMESPACE}
    assert items["Secret"]["stringData"] == {"OVH_CLIENT_ID": _ENV["OVH_CLIENT_ID"], "OVH_CLIENT_SECRET": _SECRET}
    # Never the namespace the platform root creates.
    assert OPERATOR_NAMESPACE != _config(tmp_path).context.shared_namespace


class _Kube:
    """requests stand-in for the token and the MKS listing: cluster IDs, then one record per ID."""

    def __init__(self, clusters: dict[str, str], status: int = 200) -> None:
        self.clusters, self.status = clusters, status

    def post(self, url: str, *, data: dict[str, str], timeout: float) -> requests.Response:
        return _response(200, {"access_token": "tok"})

    def get(self, url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        base = f"https://eu.api.ovh.com/1.0/cloud/project/{_ENV['OVH_CLOUD_PROJECT_SERVICE']}/kube"
        if url == base:
            return _response(self.status, list(self.clusters))
        return _response(200, {"name": self.clusters[url.removeprefix(base + "/")]})


def test_a_cluster_the_mks_listing_names_is_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Kube({"id-1": "other", "id-2": "k8s-legacy"})
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(requests, "get", fake.get)

    assert OvhcloudBackend().cluster_reachable(_toolkit(RecordingRunner()), _FACTS, env=_ENV) is True


@pytest.mark.parametrize(("clusters", "status"), [({"id-1": "other"}, 200), ({}, 200), ({"id-2": "k8s-legacy"}, 403)])
def test_a_cluster_the_listing_lacks_or_refuses_is_not_reachable(
    monkeypatch: pytest.MonkeyPatch, clusters: dict[str, str], status: int
) -> None:
    fake = _Kube(clusters, status)
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(requests, "get", fake.get)

    assert OvhcloudBackend().cluster_reachable(_toolkit(RecordingRunner()), _FACTS, env=_ENV) is False


def test_a_network_error_makes_the_cluster_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(*args: object, **kwargs: object) -> requests.Response:
        raise requests.ConnectionError("down")

    monkeypatch.setattr(requests, "post", _down)

    assert OvhcloudBackend().cluster_reachable(_toolkit(RecordingRunner()), _FACTS, env=_ENV) is False


def test_platform_variables_carry_the_access_inputs_only_with_spec_access(tmp_path: Path) -> None:
    backend = OvhcloudBackend(_ENV | {"PLATFORM_API_IMAGE": "ghcr.io/acme/api:1"})
    config = unpublished_access_config(tmp_path, Provider.OVHCLOUD)

    with_access = backend._platform_variables(config, _FACTS)
    without = backend._platform_variables(_config(tmp_path), _FACTS)

    assert with_access["access_base_domain"] == "olf.localhost"
    assert with_access["access_tls"] == "none"
    assert with_access["platform_api_image"] == "ghcr.io/acme/api:1"
    assert "traefik_chart_package_path" in with_access
    # The image rides without spec.access: the alert evaluator runs from it.
    assert not {"access_base_domain", "access_tls", "traefik_chart_package_path"} & set(without)


def test_platform_variables_name_the_provider_and_nothing_scaleway_only(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = OvhcloudBackend(_ENV)

    variables = backend.platform_apply_variables(config, _FACTS)

    assert variables["cloud_provider"] == "ovhcloud"
    assert variables["foundation_state_region"] == "gra"
    assert variables["foundation_state_key"] == "openlakeforge/legacy/foundation.tfstate"
    assert variables["foundation_state_bucket"].startswith("legacy-tfstate-")
    assert variables["kubeconfig_path"] == str(config.paths.kubeconfig_path)
    assert variables["operator_secret_name"] == OPERATOR_SECRET_NAME
    assert variables["operator_secret_namespace"] == OPERATOR_NAMESPACE
    assert not {"organization_id", "admin_principal", "ovhcloud_api_credentials_secret_name"} & set(variables)
    assert all(_SECRET not in value and _ENV["OVH_S3_SECRET_KEY"] not in value for value in variables.values())
    assert backend.platform_destroy_variables(config, _FACTS) == variables


def test_the_state_backend_uses_the_s3_region_endpoint(tmp_path: Path) -> None:
    from olf.infra.deployment.cloud.state import deployment_state_backend

    state = deployment_state_backend("ovhcloud", "legacy", "GRA11", _ENV)

    assert state.endpoint == "https://s3.gra.io.cloud.ovh.net"


def test_the_commands_environment_maps_ovhcloud_keys_to_the_state_backends_names(tmp_path: Path) -> None:
    env = DeploymentContext.ovhcloud(repo_root=tmp_path).command_env(base=_ENV)

    assert env["AWS_ACCESS_KEY_ID"] == _ENV["OVH_S3_ACCESS_KEY"]
    assert env["AWS_SECRET_ACCESS_KEY"] == _ENV["OVH_S3_SECRET_KEY"]


def test_ovhcloud_pulls_from_ghcr_and_forwards_trino_only(tmp_path: Path) -> None:
    backend = OvhcloudBackend()

    assert backend.artifact_transport() == "direct"
    assert backend.cleanup_polaris_jobs_before_apply() is False
    assert [target.label for target in backend.forward_base_targets()] == ["trino"]


class _Installing(_Kube):
    """The MKS API as it behaves while a cluster installs: a record answers 500 until it is READY."""

    def __init__(self, clusters: dict[str, str], answers: dict[str, list[int | str]]) -> None:
        super().__init__(clusters)
        self.answers = answers  # per id: 500 or a status string, one per read, the last one repeating

    def get(self, url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        base = f"https://eu.api.ovh.com/1.0/cloud/project/{_ENV['OVH_CLOUD_PROJECT_SERVICE']}/kube"
        cluster_id = url.removeprefix(base + "/")
        if url == base or cluster_id not in self.answers:
            return super().get(url, headers=headers, timeout=timeout)
        queue = self.answers[cluster_id]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if answer == 500:
            return _response(500)
        return _response(200, {"name": self.clusters[cluster_id], "status": answer})


class _StateRunner(RecordingRunner):
    """`terraform state show` finds nothing, or the cluster; everything else succeeds."""

    def __init__(self, *, in_state: bool) -> None:
        super().__init__()
        self.in_state = in_state

    def run(self, command, **kwargs):  # type: ignore[override]
        result = super().run(command, **kwargs)
        if self.last_call.argv[2:4] == ["state", "show"] and not self.in_state:
            return CommandResult(result.argv, 1, "", "No state file was found!", 0.0)
        return result


def _adopt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake: _Kube,
    *,
    in_state: bool = False,
) -> tuple[bool, _StateRunner]:
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr("olf.infra.deployment.cloud.ovhcloud._sleep", lambda seconds: None)
    runner = _StateRunner(in_state=in_state)
    adopted = OvhcloudBackend().adopt_untracked_foundation(_config(tmp_path), _toolkit(runner), env=_ENV)
    return adopted, runner


def _imports(runner: RecordingRunner) -> list[list[str]]:
    return [call.argv for call in runner.calls if call.argv[2:3] == ["import"]]


def test_a_cluster_already_in_state_is_left_alone_and_the_api_is_not_called(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _no_api(*args: object, **kwargs: object) -> requests.Response:
        raise AssertionError("the OVHcloud API must not be called")

    fake = _Kube({})
    fake.post = fake.get = _no_api  # type: ignore[method-assign,assignment]

    adopted, runner = _adopt(monkeypatch, tmp_path, fake, in_state=True)

    assert adopted is False
    assert _imports(runner) == []


def test_an_installing_cluster_is_waited_for_then_imported_under_its_service_and_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Installing({"id-1": "other", "id-2": "k8s-legacy"}, {"id-2": [500, 500, "INSTALLING", "READY"]})

    adopted, runner = _adopt(monkeypatch, tmp_path, fake)

    assert adopted is True
    (argv,) = _imports(runner)
    assert argv[-2:] == ["ovh_cloud_project_kube.this", f"{_ENV['OVH_CLOUD_PROJECT_SERVICE']}/id-2"]
    assert "-var=cluster_name=k8s-legacy" in argv


def test_a_failed_listing_is_asked_again_rather_than_taken_for_an_empty_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Installing({"id-2": "k8s-legacy"}, {"id-2": ["READY"]})
    listing = fake.get
    answers = [503]

    def flaky(url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        if url.endswith("/kube") and answers:
            return _response(answers.pop())
        return listing(url, headers=headers, timeout=timeout)

    fake.get = flaky  # type: ignore[method-assign]

    adopted, runner = _adopt(monkeypatch, tmp_path, fake)

    assert adopted is True
    assert len(_imports(runner)) == 1


def test_an_unreadable_cluster_is_waited_for_until_its_name_shows_it_is_another_profiles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Installing({"id-1": "k8s-other"}, {"id-1": [500, "READY"]})

    adopted, runner = _adopt(monkeypatch, tmp_path, fake)

    assert adopted is False
    assert _imports(runner) == []


def test_another_profiles_cluster_is_not_adopted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    adopted, runner = _adopt(monkeypatch, tmp_path, _Kube({"id-1": "k8s-other"}))

    assert adopted is False
    assert _imports(runner) == []


def test_a_cluster_that_never_becomes_ready_is_reported_by_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = _Installing({"id-2": "k8s-legacy"}, {"id-2": ["INSTALLING"]})

    with pytest.raises(DeploymentPreconditionError, match="id-2"):
        _adopt(monkeypatch, tmp_path, fake)


def test_a_listing_that_never_answers_is_reported_as_such(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = _Kube({"id-2": "k8s-legacy"}, status=503)

    with pytest.raises(DeploymentPreconditionError, match="listing kept failing"):
        _adopt(monkeypatch, tmp_path, fake)


def test_a_later_record_that_fails_to_read_does_not_hide_the_match(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Kube({"id-2": "k8s-legacy", "id-3": "other"})
    listing = fake.get

    def flaky(url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        if url.endswith("/id-3"):
            raise requests.ConnectionError("reset")
        return listing(url, headers=headers, timeout=timeout)

    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(requests, "get", flaky)

    assert OvhcloudBackend().cluster_reachable(_toolkit(RecordingRunner()), _FACTS, env=_ENV) is True


class _PoolStateRunner(RecordingRunner):
    """The state an apply leaves when it gives up on the node pool: cluster id-2 is recorded, the pool is not."""

    def run(self, command, **kwargs):  # type: ignore[override]
        result = super().run(command, **kwargs)
        argv = self.last_call.argv
        if argv[2:4] == ["state", "show"] and argv[-1] == "ovh_cloud_project_kube_nodepool.this":
            return CommandResult(result.argv, 1, "", "No instance found for the given address!", 0.0)
        if argv[2:4] == ["state", "pull"]:
            cluster = {"type": "ovh_cloud_project_kube", "name": "this", "instances": [{"attributes": {"id": "id-2"}}]}
            return CommandResult(result.argv, 0, json.dumps({"resources": [cluster]}), "", 0.0)
        return result


def _adopt_pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answers: list[requests.Response]
) -> tuple[bool, RecordingRunner]:
    """`answers` are the recorded cluster's node pool listings, one per read, the last one repeating."""
    pools = f"https://eu.api.ovh.com/1.0/cloud/project/{_ENV['OVH_CLOUD_PROJECT_SERVICE']}/kube/id-2/nodepool"

    def get(url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        assert url == pools, "only the recorded cluster's node pools may be read"
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(requests, "post", _Kube({}).post)
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(ovhcloud, "_sleep", lambda seconds: None)
    runner = _PoolStateRunner()
    adopted = OvhcloudBackend().adopt_untracked_foundation(_config(tmp_path), _toolkit(runner), env=_ENV)
    return adopted, runner


def _pool(status: str, name: str = "default") -> dict[str, str]:
    return {"id": f"pool-{name}", "name": name, "status": status}


def test_an_unrecorded_node_pool_is_waited_for_then_imported_under_its_cluster(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers = [
        _response(500),
        _response(200, [_pool("READY", "batch"), _pool("INSTALLING")]),
        _response(200, [_pool("READY", "batch"), _pool("READY")]),
    ]

    adopted, runner = _adopt_pool(monkeypatch, tmp_path, answers)

    assert adopted is True
    (argv,) = _imports(runner)
    assert argv[-2:] == [
        "ovh_cloud_project_kube_nodepool.this",
        f"{_ENV['OVH_CLOUD_PROJECT_SERVICE']}/id-2/pool-default",
    ]


@pytest.mark.parametrize(
    ("status", "pools"), [(200, []), (200, [_pool("READY", "batch")]), (404, {"message": "no such cluster"})]
)
def test_without_a_pool_of_the_roots_name_terraform_is_left_to_create_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, pools: Any
) -> None:
    adopted, runner = _adopt_pool(monkeypatch, tmp_path, [_response(status, pools)])

    assert adopted is False
    assert _imports(runner) == []


@pytest.mark.parametrize(
    ("answer", "message"),
    [(_response(200, [_pool("ERROR")]), "pool-default is ERROR"), (_response(503), "could not be listed")],
)
def test_a_node_pool_that_cannot_be_adopted_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: requests.Response, message: str
) -> None:
    with pytest.raises(DeploymentPreconditionError, match=message):
        _adopt_pool(monkeypatch, tmp_path, [answer])


class _Destroy:
    """The Job's leftovers: the S3 client and the users API, recording what is deleted in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, objects: dict[str, int]) -> None:
        self.objects = objects  # versions per bucket; the first of them is a delete marker
        self.rejected: str | None = None
        self.gone: set[str] = set()  # buckets that answer NoSuchBucket
        self.deleted: list[str] = []
        monkeypatch.setattr(ovhcloud, "_s3_client", lambda keys, region: self)
        monkeypatch.setattr(requests, "post", lambda url, *, data, timeout: _response(200, {"access_token": "tok"}))
        users = [
            {"id": "u1", "description": "openlakeforge:legacy:platform"},
            {"id": "u2", "description": "openlakeforge:other:platform"},
        ]
        self.users = users
        self.remote = list(objects)  # the containers the API lists
        monkeypatch.setattr(
            requests,
            "get",
            lambda url, *, headers, timeout: _response(
                200, [{"name": n} for n in self.remote] if url.endswith("/storage") else self.users
            ),
        )
        monkeypatch.setattr(
            requests,
            "delete",
            lambda url, *, headers, timeout: self.deleted.append("user " + url.rsplit("/", 1)[1]) or _response(200),
        )

    def list_buckets(self) -> dict[str, Any]:
        if self.rejected is not None:
            raise ClientError({"Error": {"Code": self.rejected}}, "ListBuckets")
        return {"Buckets": [{"Name": name} for name in self.objects]}

    def get_paginator(self, operation: str) -> _Destroy:
        assert operation == "list_object_versions"
        return self

    def paginate(self, Bucket: str) -> list[dict[str, Any]]:
        entries = [{"Key": f"k{i}", "VersionId": f"v{i}"} for i in range(self.objects[Bucket])]
        return [{"Versions": entries[1:], "DeleteMarkers": entries[:1]}]

    def delete_objects(self, Bucket: str, Delete: dict[str, Any]) -> None:
        assert all(o["VersionId"] for o in Delete["Objects"])  # a version, not the bare key a marker would hide behind
        self.deleted.append(f"objects {Bucket} x{len(Delete['Objects'])}")
        self.objects[Bucket] = 0

    def delete_bucket(self, Bucket: str) -> None:
        if Bucket in self.gone:
            raise ClientError({"Error": {"Code": "NoSuchBucket"}}, "DeleteBucket")
        if self.objects[Bucket]:
            raise ClientError({"Error": {"Code": "BucketNotEmpty"}}, "DeleteBucket")
        self.deleted.append("bucket " + Bucket)


def _destroy(tmp_path: Path, secret_exists: bool = True, *, empty_buckets: bool = True) -> dict[str, int]:
    """What destroy does with the Job's leftovers: count them, then (after the platform destroy) remove them."""
    stdout = base64.b64encode(b"k").decode() if secret_exists else ""
    runner = RecordingRunner(CommandResult(argv=(), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0))
    backend, config, tools = OvhcloudBackend(), _config(tmp_path), _toolkit(runner)
    counts = backend.bucket_object_counts(config, tools, _FACTS, env=_ENV)
    backend.before_platform_destroy(config, tools, _FACTS, empty_buckets=empty_buckets, env=_ENV)
    backend.after_platform_destroy(config, tools, _FACTS, empty_buckets=empty_buckets, env=_ENV)
    return counts


_BUCKETS = {
    "legacy-dev-bronze": 0,
    "legacy-ops": 0,
    "legacy-tfstate-gra": 5,
    "legacy-x-dev-gold": 3,
    "other-dev-gold": 3,
}


def test_the_count_covers_versions_and_markers_of_this_profiles_buckets_in_every_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A stage no longer enabled still counts: deleting the platform user would leave its bucket with no reader.
    fake = _Destroy(monkeypatch, _BUCKETS | {"legacy-dev-silver": 3, "legacy-prod-gold": 1})

    counts = _destroy(tmp_path)

    # The state bucket, another profile's bucket, and a profile named `legacy-x`'s bucket are never counted, let alone
    # touched.
    assert counts == {"legacy-ops": 0, "legacy-dev-bronze": 0, "legacy-dev-silver": 3, "legacy-prod-gold": 1}
    assert not {"legacy-tfstate-gra", "legacy-x-dev-gold", "other-dev-gold"} & {
        entry.split()[1] for entry in fake.deleted if entry.startswith(("bucket", "objects"))
    }


def test_destroy_never_deletes_objects_the_operator_did_not_confirm_emptying(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Destroy(monkeypatch, _BUCKETS | {"legacy-dev-silver": 3})

    with pytest.raises(ClientError, match="BucketNotEmpty"):
        _destroy(tmp_path, empty_buckets=False)  # teardown refuses first; were it reached, no object would go

    assert not any(entry.startswith("objects") for entry in fake.deleted)


def test_destroy_deletes_every_version_then_the_buckets_then_only_this_profiles_users(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Destroy(monkeypatch, _BUCKETS | {"legacy-dev-silver": 3})

    _destroy(tmp_path)

    assert fake.deleted == [
        "bucket legacy-ops",
        "bucket legacy-dev-bronze",
        "objects legacy-dev-silver x3",  # the marker with the two versions: one delete of explicit versions
        "bucket legacy-dev-silver",
        "user u1",
    ]
    assert fake.objects["legacy-tfstate-gra"] == 5 and fake.objects["legacy-x-dev-gold"] == 3


def test_destroy_goes_on_when_the_platform_key_belongs_to_a_deleted_user(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _Destroy(monkeypatch, _BUCKETS)
    fake.rejected = "InvalidAccessKeyId"

    assert _destroy(tmp_path) == {}

    assert fake.deleted == []
    assert "by hand" in capsys.readouterr().err


def test_destroy_stops_when_the_bucket_listing_fails_for_another_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Destroy(monkeypatch, _BUCKETS)
    fake.rejected = "ServiceUnavailable"

    with pytest.raises(ClientError):
        _destroy(tmp_path)

    assert fake.deleted == []


def test_destroy_goes_on_past_a_bucket_that_is_already_gone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = _Destroy(monkeypatch, _BUCKETS | {"legacy-dev-silver": 3})
    fake.gone = {"legacy-dev-bronze"}  # a destroy that stopped here before

    _destroy(tmp_path)

    assert fake.deleted == [
        "bucket legacy-ops",
        "objects legacy-dev-silver x3",
        "bucket legacy-dev-silver",
        "user u1",
    ]


def test_destroy_stops_before_the_foundation_when_the_platform_secret_is_gone_and_things_are_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Destroy(monkeypatch, _BUCKETS)

    with pytest.raises(DeploymentPreconditionError) as raised:
        _destroy(tmp_path, secret_exists=False)

    message = str(raised.value)
    assert "legacy-dev-bronze" in message and "openlakeforge:legacy:platform" in message
    assert "other" not in message.split("still there:")[1]  # another deployment's leftovers are not named
    assert fake.deleted == []


def test_destroy_goes_on_when_the_platform_secret_is_gone_and_nothing_is_left(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Destroy(monkeypatch, _BUCKETS)
    fake.remote = ["other-dev-gold", "legacy-tfstate-gra"]
    fake.users = [{"id": "u2", "description": "openlakeforge:other:platform"}]

    assert _destroy(tmp_path, secret_exists=False) == {}

    assert fake.deleted == []


def test_a_published_domain_passes_acme_and_the_issuer_to_the_root_and_an_unpublished_one_does_not(
    tmp_path: Path,
) -> None:
    backend = OvhcloudBackend(_ENV)

    published = backend._platform_variables(published_access_config(tmp_path, Provider.OVHCLOUD), _FACTS)
    unpublished = backend._platform_variables(unpublished_access_config(tmp_path, Provider.OVHCLOUD), _FACTS)

    assert (published["access_base_domain"], published["access_tls"]) == ("data.example.com", "acme")
    assert published["access_acme_email"] == "ops@example.com"
    assert published["identity_issuer"] == "github"
    assert json.loads(published["identity_github"])["oauth_app_secret_ref"]["name"] == "github-oauth-app"
    assert "access_acme_dns01" not in published  # HTTP-01 stays the default
    assert not {"access_acme_email", "identity_issuer", "identity_github"} & set(unpublished)


class _Gateways(_Kube):
    """The MKS listing, then the region's gateways and the project's private networks: one each per cluster, named
    `k8s-cluster-<cluster id>`."""

    def __init__(
        self,
        clusters: dict[str, str],
        gateways: dict[str, str],
        polls_until_gone: int = 1,
        networks: dict[str, str] | None = None,
    ) -> None:
        super().__init__(clusters)
        self.gateways, self.polls_until_gone, self.networks = gateways, polls_until_gone, networks or {}
        self.deleted: list[str] = []
        project = f"https://eu.api.ovh.com/1.0/cloud/project/{_ENV['OVH_CLOUD_PROJECT_SERVICE']}"
        self.base, self.network_base = f"{project}/region/GRA11/gateway", f"{project}/network/private"

    def get(self, url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        if url == self.base:
            return _response(200, [{"id": key, "name": name} for key, name in self.gateways.items()])
        if url.startswith(self.base + "/"):
            self.polls_until_gone -= 1
            return _response(404 if self.polls_until_gone <= 0 else 200, {})
        if url == self.network_base:
            return _response(200, [{"id": key, "name": name} for key, name in self.networks.items()])
        return super().get(url, headers=headers, timeout=timeout)

    def delete(self, url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        self.deleted.append(url.removeprefix(self.base + "/").removeprefix(self.network_base + "/"))
        return _response(200, {})


def _destroy_foundation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake: _Gateways) -> None:
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "delete", fake.delete)
    monkeypatch.setattr(ovhcloud, "_sleep", lambda _seconds: None)
    backend = OvhcloudBackend()
    # The foundation destroy reads the cluster before Terraform deletes it, then cleans up after.
    backend.cluster_reachable(_toolkit(RecordingRunner()), _FACTS, env=_ENV)
    fake.clusters = {}
    backend.after_foundation_destroy(_config(tmp_path), env=_ENV)


def test_the_destroyed_clusters_gateway_then_its_network_and_only_those_are_deleted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Gateways(
        {"id-1": "other", "id-2": "k8s-legacy"},
        {"gw-a": "k8s-cluster-id-1", "gw-b": "k8s-cluster-id-2", "gw-c": "my-own-gateway"},
        polls_until_gone=3,
        networks={"pn-1": "k8s-cluster-id-1", "pn-2": "k8s-cluster-id-2", "pn-3": "my-own-network"},
    )

    _destroy_foundation(monkeypatch, tmp_path, fake)

    assert fake.deleted == ["gw-b", "pn-2"]
    assert fake.polls_until_gone == 0  # polled until the API answered 404


def test_no_gateway_is_deleted_when_the_cluster_was_already_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _Gateways({"id-1": "other"}, {"gw-a": "k8s-cluster-id-1"})

    _destroy_foundation(monkeypatch, tmp_path, fake)

    assert fake.deleted == []


def test_the_provider_resolves_the_profile_project_once_for_every_backend_read(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.infra.deployment.engine import build_provider

    context = _config(tmp_path).context
    context = replace(context, topology=replace(context.topology, account="abcdef0123456789"))
    shell = {k: v for k, v in _ENV.items() if k != "OVH_CLOUD_PROJECT_SERVICE"}
    provider = build_provider(context, environ=shell)

    destroy = provider.backend.foundation_destroy_variables(provider.config, provider._environ)
    platform = provider.backend._platform_variables(provider.config, _FACTS)

    assert destroy["service_name"] == "abcdef0123456789"
    assert platform["foundation_state_bucket"] == "legacy-tfstate-abcdef01"


def test_profile_tags_add_no_foundation_variable_because_the_cluster_takes_none(tmp_path: Path) -> None:
    plain = _config(tmp_path)
    tagged = with_tags(plain, {"owner": "data-platform"})

    assert OvhcloudBackend().foundation_apply_variables(tagged, _ENV) == OvhcloudBackend().foundation_apply_variables(
        plain, _ENV
    )


def _node(name: str, *, ready: bool = True, tainted: bool = False) -> dict[str, Any]:
    taints = [{"key": ovhcloud.UNINITIALIZED_TAINT}] if tainted else []
    conditions = [{"type": "Ready", "status": "True" if ready else "Unknown"}]
    return {"metadata": {"name": name}, "spec": {"taints": taints}, "status": {"conditions": conditions}}


class _NodesRunner(RecordingRunner):
    """`kubectl get nodes` answers one listing per call, the last one repeating."""

    def __init__(self, *listings: list[dict[str, Any]]) -> None:
        super().__init__()
        self.listings = list(listings)

    def run(self, command, **kwargs):  # type: ignore[override]
        result = super().run(command, **kwargs)
        listing = self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
        return CommandResult(result.argv, 0, json.dumps({"items": listing}), "", 0.0)


def _wait_for_nodes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: _NodesRunner) -> None:
    monkeypatch.setattr(ovhcloud, "_sleep", lambda seconds: None)
    OvhcloudBackend().require_nodes_schedulable(_config(tmp_path), _toolkit(runner), _FACTS, env=_ENV)


@pytest.mark.parametrize(
    ("nodes", "said", "taint_command"),
    [
        ([_node("ok"), _node("stuck", tainted=True)], "stuck: tainted", True),
        ([_node("ok"), _node("stuck", ready=False)], "stuck: not Ready", False),
        ([], "no node has joined", False),
    ],
)
def test_a_node_that_cannot_take_pods_stops_the_deploy_and_is_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, nodes: list[dict[str, Any]], said: str, taint_command: bool
) -> None:
    with pytest.raises(DeploymentPreconditionError, match=said) as excinfo:
        _wait_for_nodes(monkeypatch, tmp_path, _NodesRunner(nodes))

    message = str(excinfo.value)
    assert "keeps billing" in message
    assert "ok:" not in message
    assert (f"taint nodes stuck {ovhcloud.UNINITIALIZED_TAINT}-" in message) is taint_command


def test_a_node_that_recovers_while_waiting_lets_the_deploy_go_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _NodesRunner([], [_node("a", ready=False, tainted=True)], [_node("a")])

    _wait_for_nodes(monkeypatch, tmp_path, runner)

    assert len(runner.calls) == 3


class _Instances(_Kube):
    """The cluster's node listing, then the project's instance listing."""

    def __init__(self, instances: list[dict[str, str]], *, failing: str = "") -> None:
        super().__init__({"id-1": "k8s-legacy"})
        self.instances, self.failing = instances, failing

    def get(self, url: str, *, headers: dict[str, str], timeout: float) -> requests.Response:
        project = f"https://eu.api.ovh.com/1.0/cloud/project/{_ENV['OVH_CLOUD_PROJECT_SERVICE']}"
        if self.failing and url.endswith(self.failing):
            return _response(500)
        if url == f"{project}/kube/id-1/node":
            return _response(200, [{"id": "n1", "name": "default-node-a", "instanceId": "inst-a"}])
        if url == f"{project}/instance":
            return _response(200, self.instances)
        return super().get(url, headers=headers, timeout=timeout)


def _leftovers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake: _Instances) -> None:
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(ovhcloud, "_sleep", lambda seconds: None)
    backend, config = OvhcloudBackend(), _config(tmp_path)
    backend.cluster_reachable(_toolkit(RecordingRunner()), _FACTS, env=_ENV)
    backend.before_foundation_destroy(config, env=_ENV)
    backend.report_foundation_leftovers(config, env=_ENV)


def _instance(instance_id: str, name: str, status: str = "ERROR") -> dict[str, str]:
    return {"id": instance_id, "name": name, "status": status, "region": "GRA11"}


@pytest.mark.parametrize("left", [_instance("inst-a", "renamed"), _instance("other-id", "default-node-a")])
def test_a_nodes_instance_left_behind_is_named_and_no_other_instance_is(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    left: dict[str, str],
) -> None:
    _leftovers(monkeypatch, tmp_path, _Instances([left, _instance("unrelated-id", "my-own-vm")]))

    warned = capsys.readouterr().err
    assert f"{left['name']} (id {left['id']}, status ERROR, region GRA11)" in warned
    assert "my-own-vm" not in warned and "unrelated-id" not in warned


def test_an_instance_on_its_way_out_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _leftovers(monkeypatch, tmp_path, _Instances([_instance("inst-a", "default-node-a", "DELETING")]))

    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("failing", ["/node", "/instance"])
def test_a_listing_that_fails_only_warns_that_nothing_was_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], failing: str
) -> None:
    _leftovers(monkeypatch, tmp_path, _Instances([], failing=failing))

    assert "were not checked" in capsys.readouterr().err


@pytest.mark.parametrize("backend_type", [AwsBackend, AzureBackend, ScalewayBackend])
def test_other_clouds_neither_wait_for_nodes_nor_look_for_leftovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend_type: type
) -> None:
    def _no_api(*args: object, **kwargs: object) -> requests.Response:
        raise AssertionError("no provider API call")

    monkeypatch.setattr(requests, "get", _no_api)
    monkeypatch.setattr(requests, "post", _no_api)
    backend, config, runner = backend_type(), _config(tmp_path), RecordingRunner()

    backend.require_nodes_schedulable(config, _toolkit(runner), _FACTS, env={})
    backend.before_foundation_destroy(config, env={})
    backend.report_foundation_leftovers(config, env={})

    assert runner.calls == []
