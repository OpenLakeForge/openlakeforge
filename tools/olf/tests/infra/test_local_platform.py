from __future__ import annotations

import base64
import io
import json
import re
import socket
import tarfile
from pathlib import Path

import pytest
from _local_support import _topology
from _tooling_support import RecordedCall, RecordingRunner, _fail, _ok, _toolkit

from olf.common.deployment.charts import TERRAFORM_VARIABLE_KEY
from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.profile import Provider
from olf.common.tooling.process import CommandResult
from olf.infra.deployment.local import platform


@pytest.fixture(autouse=True)
def _amd64_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The catalog pin is deployed on an amd64 host only; the arm64 fallback has its own test."""
    monkeypatch.setattr("platform.machine", lambda: "x86_64")


def _config(
    tmp_path: Path,
    *,
    profile: Profile = Profile.FULL,
    topology=None,
    allow_stage_removal: bool = False,
    allow_platform_reset: bool = False,
) -> LocalDeploymentConfig:
    from dataclasses import replace

    context = DeploymentContext.local(
        repo_root=tmp_path, profile=profile, topology=topology, allow_stage_removal=allow_stage_removal
    )
    context = replace(context, allow_platform_reset=allow_platform_reset)
    return LocalDeploymentConfig.from_environment({}, context=context)


def _not_found() -> CommandResult:
    stderr = "Error from server (NotFound): namespaces not found"
    return CommandResult(argv=(), returncode=1, stdout="", stderr=stderr, duration_seconds=0.0)


def _not_in_state() -> CommandResult:
    return CommandResult(
        argv=(), returncode=1, stdout="", stderr="Error: No instance found for the given address!", duration_seconds=0.0
    )


def _fake_dagster_archive_bytes() -> bytes:
    """A minimal real gzip tarball shaped like `helm pull`'s Dagster output -
    see `test_deployment_charts.py`'s identical helper for why the schema-
    stripping repack needs a real archive rather than a `RecordingRunner`
    stub, even for a chart source mode never digest-verifies."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, content in (
            (b"dagster/Chart.yaml", b"name: dagster\n"),
            (b"dagster/values.schema.json", b"{}"),
        ):
            info = tarfile.TarInfo(name.decode())
            info.size = len(content)
            bundle.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def test_platform_apply_variables_cover_every_root_input(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _pin_platform_api(tmp_path)

    variables = platform.platform_apply_variables(config)

    assert set(variables) == {
        "profile_name",
        "observability",
        "bucket_names",
        "ops_bucket_name",
        "shared_namespace",
        "stage_source_egress_ports",
        "stages",
        "query_sizing",
        "job_sizing",
        "storage_size",
        "kube_context",
        "kubeconfig_path",
        "helm_repository_cache_path",
        "helm_repository_config_path",
        "foundation_state_path",
        "project_code_image_repository",
        "project_code_image_tag",
        "project_code_image_pull_policy",
        "project_code_image_revision",
        "trino_chart_package_path",
        "dagster_chart_package_path",
        "seaweedfs_chart_package_path",
        "polaris_chart_package_path",
        "openmetadata_chart_package_path",
        "openmetadata_deps_chart_package_path",
        "superset_chart_package_path",
        "traefik_chart_package_path",
        "cert_manager_chart_package_path",
        # The default Full topology has governance, whose quality reconciler runs this image (ADR 0007).
        "platform_api_image",
    }


def test_a_named_storage_class_reaches_the_root_and_none_leaves_the_variable_out(tmp_path: Path) -> None:
    from dataclasses import replace

    assert "storage_class_name" not in platform.platform_apply_variables(_config(tmp_path))
    named = replace(_topology(), storage_class="olf-test")
    assert platform.platform_apply_variables(_config(tmp_path, topology=named))["storage_class_name"] == "olf-test"


def test_access_and_identity_blocks_are_the_switches_for_the_ingress_and_the_issuer(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec

    assert "identity_issuer" not in platform.platform_apply_variables(
        _config(tmp_path, topology=replace(_topology(), access=AccessSpec()))
    )
    secured = replace(_github_config(tmp_path).context.topology, access=AccessSpec())
    variables = platform.platform_apply_variables(_config(tmp_path, topology=secured))
    assert (variables["access_base_domain"], variables["access_tls"]) == ("olf.localhost", "none")
    assert variables["identity_issuer"] == "github"
    assert "identity_external" not in variables


def test_tls_external_carries_the_profiles_trusted_proxies_and_only_the_e2e_deploys_an_edge(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec

    access = AccessSpec(
        base_domain="olf.example.test", tls="external", trusted_proxies=("203.0.113.0/24", "198.51.100.7/32")
    )
    config = _config(tmp_path, topology=replace(_topology(), access=access))

    default = platform.access_variables(config, {})
    assert json.loads(default["access_trusted_proxies"]) == ["203.0.113.0/24", "198.51.100.7/32"]
    assert default["access_test_edge"] == "false"
    assert platform.access_variables(config, {platform.TEST_EDGE_ENV: "1"})["access_test_edge"] == "true"


def test_a_tls_none_or_local_ca_root_gets_no_edge_inputs(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec

    topology = replace(_topology(), access=AccessSpec(tls="local-ca"))
    variables = platform.access_variables(_config(tmp_path, topology=topology), {platform.TEST_EDGE_ENV: "1"})
    assert "access_trusted_proxies" not in variables and "access_test_edge" not in variables


def test_an_external_issuer_carries_its_claim_mapping_into_the_root(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.common.profile import IdentitySpec

    external = IdentitySpec(
        issuer="external",
        issuer_url="https://idp.example.com/realms/acme",
        role_claim="roles",
        role_mapping={"platform-admin": ("olf-admins",), "viewer": ("olf-viewers",)},
    )
    topology = replace(_topology(), identity=external)

    variables = platform.platform_apply_variables(_config(tmp_path, topology=topology))

    assert variables["identity_issuer"] == "external"
    assert json.loads(variables["identity_external"]) == {
        "issuer_url": "https://idp.example.com/realms/acme",
        "role_claim": "roles",
        "role_mapping": {"platform-admin": ["olf-admins"], "viewer": ["olf-viewers"]},
        "client_ids": {},
    }


def test_platform_apply_variables_carry_the_resolved_topology(tmp_path: Path) -> None:
    config = _config(tmp_path)

    variables = platform.platform_apply_variables(config)

    assert variables["shared_namespace"] == "olf-system"
    assert json.loads(variables["stages"]) == {
        "dev": {"analytics": True, "enabled": True, "governance": True},
        "prod": {"analytics": False, "enabled": False, "governance": False},
        "uat": {"analytics": False, "enabled": False, "governance": False},
    }


def test_a_disabled_stage_is_still_reported_so_removal_is_visible(tmp_path: Path) -> None:
    """A stage the user turned off must stay in the map with `enabled: false`
    rather than disappearing: the root and the removal guard both need to see
    the difference between "never existed" and "was switched off"."""
    config = _config(tmp_path, topology=_topology(dev=True, prod=True))

    stages = json.loads(platform.platform_apply_variables(config)["stages"])

    assert stages["prod"]["enabled"] is True
    assert stages["uat"]["enabled"] is False


def test_platform_apply_variables_slim_profile_omits_disabled_layer_charts(tmp_path: Path) -> None:
    """Nothing fetches a chart a disabled layer will never install, and with
    no archive in the cache there is no path to pass for one either."""
    config = _config(tmp_path, profile=Profile.SLIM)

    variables = platform.platform_apply_variables(config)

    assert [setting.name for setting in config.charts.values()] == [
        "trino",
        "dagster",
        "seaweedfs",
        "polaris",
        "traefik",
        "cert-manager",
    ]
    assert "openmetadata_chart_package_path" not in variables
    assert "openmetadata_deps_chart_package_path" not in variables
    assert "superset_chart_package_path" not in variables
    assert "trino_chart_package_path" in variables
    assert "dagster_chart_package_path" in variables
    assert "seaweedfs_chart_package_path" in variables
    assert "polaris_chart_package_path" in variables


def test_apply_passes_cached_archives_for_optional_releases_the_topology_disabled(tmp_path: Path) -> None:
    """Turning off the last analytics stage is the apply that destroys
    Superset, and the capability gate no longer selects its chart. Without the
    cached archive the provider would fetch the repository index to remove the
    release, so stage removal would need the network."""
    config = _config(tmp_path, profile=Profile.SLIM)
    superset = config.charts["superset"]
    superset.package_path.parent.mkdir(parents=True, exist_ok=True)
    superset.package_path.write_bytes(b"chart archive")

    variables = platform.platform_apply_variables(config)

    assert (
        variables["superset_chart_package_path"] == f"../../../../.tmp/helm/local/charts/{superset.package_path.name}"
    )


def test_platform_destroy_variables_are_the_four_var_subset(tmp_path: Path) -> None:
    config = _config(tmp_path)

    variables = platform.platform_destroy_variables(config)

    assert set(variables) == {
        "profile_name",
        "bucket_names",
        "ops_bucket_name",
        "shared_namespace",
        "stages",
        "kube_context",
        "kubeconfig_path",
        "helm_repository_cache_path",
        "helm_repository_config_path",
        "foundation_state_path",
    }


def test_destroy_reuses_cached_chart_archives(tmp_path: Path) -> None:
    """Destroy must not need the chart repositories: a `helm_release` whose
    chart is a repository name makes the provider fetch that repo's index even
    to remove the release."""
    config = _config(tmp_path)
    cached = next(iter(config.charts.values()))
    cached.package_path.parent.mkdir(parents=True, exist_ok=True)
    cached.package_path.write_bytes(b"chart archive")

    variables = platform.platform_destroy_variables(config)

    assert (
        variables[TERRAFORM_VARIABLE_KEY[cached.name]]
        == f"../../../../.tmp/helm/local/charts/{cached.package_path.name}"
    )


def _chart_variables(config: LocalDeploymentConfig) -> dict[str, str]:
    return {k: v for k, v in platform.platform_apply_variables(config).items() if k.endswith("_chart_package_path")}


def test_chart_variables_do_not_depend_on_where_the_clone_lives(tmp_path: Path) -> None:
    """Terraform stores `chart`; a plan from another clone of the same layout must see the same string."""
    (tmp_path / "olf-a").mkdir()
    (tmp_path / "olf-b").mkdir()

    assert _chart_variables(_config(tmp_path / "olf-a")) == _chart_variables(_config(tmp_path / "olf-b"))


def test_installed_chart_variables_do_not_depend_on_olf_home(tmp_path: Path) -> None:
    def installed(home: Path) -> LocalDeploymentConfig:
        context = DeploymentContext.local(
            repo_root=tmp_path,
            distribution_root=home / "distributions" / "1.0.0" / "sha" / "payload",
            state_root=home / "state",
            work_root=home / "work",
            cache_root=home / "cache",
        )
        return LocalDeploymentConfig.from_environment({}, context=context)

    assert _chart_variables(installed(tmp_path / "home-a")) == _chart_variables(installed(tmp_path / "home-b"))


def test_chart_variable_changes_with_the_chart_version(tmp_path: Path) -> None:
    from dataclasses import replace

    config = _config(tmp_path)
    trino = config.charts["trino"]
    bumped = replace(trino, package_path=trino.package_path.with_name("trino-9.9.9.tgz"))

    assert platform.chart_path_variable(config, bumped) != platform.chart_path_variable(config, trino)


def test_an_archive_outside_the_chart_cache_keeps_its_absolute_path(tmp_path: Path) -> None:
    from dataclasses import replace

    config = _config(tmp_path)
    elsewhere = tmp_path / "elsewhere" / "trino.tgz"
    setting = replace(config.charts["trino"], package_path=elsewhere)

    assert platform.chart_path_variable(config, setting) == str(elsewhere)


def test_destroy_omits_chart_archives_that_are_not_cached(tmp_path: Path) -> None:
    """A path the provider cannot open is worse than none: it rejects the
    missing file outright instead of falling back to the repository."""
    config = _config(tmp_path)

    variables = platform.platform_destroy_variables(config)

    assert not any(key.endswith("_chart_package_path") for key in variables)


def test_platform_var_files_are_only_ever_the_user_s_own(tmp_path: Path) -> None:
    """No preset selects a platform-owned var file any more: capabilities
    reach the root through the resolved topology."""
    full_config = _config(tmp_path, profile=Profile.FULL)
    slim_config = _config(tmp_path, profile=Profile.SLIM)
    user_config = LocalDeploymentConfig.from_environment(
        {"LOCAL_TFVARS_FILE": "custom.tfvars"}, context=DeploymentContext.local(repo_root=tmp_path)
    )

    assert platform.platform_var_files(full_config) == ()
    assert platform.platform_var_files(slim_config) == ()
    assert platform.platform_var_files(user_config) == (str(tmp_path / "custom.tfvars"),)


def test_platform_up_raises_when_foundation_state_missing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    tools = _toolkit(RecordingRunner(_ok()))

    with pytest.raises(DeploymentPreconditionError, match="foundation Terraform state is missing"):
        platform.platform_up(config, tools, env={})


class _PlatformScriptedRunner(RecordingRunner):
    def __init__(
        self,
        *,
        namespace_exists: bool = False,
        legacy_namespace_exists: bool = False,
        seaweedfs_in_state: bool = True,
        apply_failures: int = 0,
    ) -> None:
        super().__init__()
        self._namespace_exists = namespace_exists
        self._legacy_namespace_exists = legacy_namespace_exists
        self._seaweedfs_in_state = seaweedfs_in_state
        self._apply_failures = apply_failures
        self._apply_attempts = 0

    def run(self, command, **kwargs):  # type: ignore[override]
        from olf.common.deployment.errors import CommandExecutionError

        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))

        if "provider_contracts" in argv:
            return _ok("{}")
        if "stage_names" in argv:
            # An applied root answers with its stage list; the removal guard
            # only treats an explicit "no such output" as "never applied".
            return _ok('["dev"]')

        if argv[0] == "kubectl" and "get-contexts" in argv:
            return _ok("kind-openlakeforge-local\n")
        if argv[0] == "kubectl" and "namespace" in argv and "get" in argv and "jsonpath" not in " ".join(argv):
            if "lakehouse" in argv:
                return _ok() if self._legacy_namespace_exists else _not_found()
            return _ok() if self._namespace_exists else _not_found()
        if argv[0] == "terraform" and "state" in argv and "module.seaweedfs[0].helm_release.seaweedfs" in argv:
            return _ok() if self._seaweedfs_in_state else _not_in_state()
        if argv[0] == "terraform" and "state" in argv and "kubernetes_namespace_v1.shared" in argv:
            # Lost state has neither; a state that kept the namespace is only behind.
            return _ok() if self._seaweedfs_in_state else _not_in_state()
        if argv[0] == "terraform" and "apply" in argv:
            self._apply_attempts += 1
            if self._apply_attempts <= self._apply_failures:
                raise CommandExecutionError(argv, 1, stderr="apply failed")
            return _ok()
        if argv[0] == "helm" and "list" in argv:
            return _ok(
                '[{"name":"stuck","status":"failed"},{"name":"half","status":"pending-install"},'
                '{"name":"ok","status":"deployed"},{"name":"openlakeforge-project","status":"failed"}]'
            )
        if argv[0] == "helm" and "show" in argv:
            return CommandResult(argv=(), returncode=1, stdout="", stderr="", duration_seconds=0.0)
        if argv[0] == "helm" and "pull" in argv and "dagster/dagster" in argv:
            destination = Path(argv[argv.index("--destination") + 1])
            version = argv[argv.index("--version") + 1]
            destination.mkdir(parents=True, exist_ok=True)
            (destination / f"dagster-{version}.tgz").write_bytes(_fake_dagster_archive_bytes())
        if argv[0] == "helm" and "package" in argv:
            destination = Path(argv[argv.index("--destination") + 1])
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "dagster-1.13.31.tgz").write_bytes(b"fake-repacked-chart")
        return _ok()


@pytest.mark.parametrize("with_access", [True, False])
def test_platform_up_happy_path_applies_terraform(
    tmp_path: Path, with_access: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec
    from olf.infra.deployment.local import images

    # spec.access deploys the platform API (ADR 0021, decision 8); its build is test_local_images.py's.
    monkeypatch.setattr(images, "prepare_source_image", lambda *_, **__: None)

    topology = replace(_topology(analytics=False), access=AccessSpec(tls="local-ca")) if with_access else None
    config = _config(tmp_path, profile=Profile.SLIM, topology=topology)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    runner = _PlatformScriptedRunner(namespace_exists=False, seaweedfs_in_state=True)
    tools = _toolkit(runner)

    platform.platform_up(config, tools, env={})

    apply_calls = [c for c in runner.calls if c.argv[0] == "terraform" and "apply" in c.argv]
    assert len(apply_calls) == 1
    # With an ingress, the apply is not done until the local CA has signed a
    # certificate; a quickstart deploys no local CA to wait for.
    waited = any("wait" in c.argv and "certificate/local-ca-probe" in c.argv for c in runner.calls)
    assert waited is with_access
    # Dropping spec.access destroys the module that owns the Corefile key.
    restored = any("patch" in c.argv and "coredns" in c.argv for c in runner.calls)
    assert restored is not with_access


def _onprem_config(tmp_path: Path, *, environ: dict[str, str] | None = None) -> LocalDeploymentConfig:
    context = DeploymentContext.onprem(
        repo_root=tmp_path, profile=Profile.SLIM, kube_context="kind-openlakeforge-local"
    )
    return LocalDeploymentConfig.from_environment(environ or {}, context=context)


def _canary_result(monkeypatch: pytest.MonkeyPatch, error: Exception | None = None) -> None:
    """The canary's own behaviour is test_network_canary.py's; here only what platform_up does with its verdict."""

    def verdict(*_args: object, **_kwargs: object) -> None:
        if error is not None:
            raise error

    monkeypatch.setattr("olf.infra.deployment.local.network_canary.require_policy_enforcement", verdict)


def test_platform_up_on_an_unreachable_onprem_context_probes_no_kind_cluster(tmp_path: Path) -> None:
    context = DeploymentContext.onprem(repo_root=tmp_path, profile=Profile.SLIM, kube_context="k3d-absent")
    config = LocalDeploymentConfig.from_environment({}, context=context)
    runner = _PlatformScriptedRunner()

    with pytest.raises(DeploymentPreconditionError, match="k3d-absent") as raised:
        platform.platform_up(config, _toolkit(runner), env={})

    assert "foundation" not in str(raised.value)
    assert not any(c.argv[0] == "kind" for c in runner.calls)


def test_platform_up_on_an_onprem_cluster_refuses_when_policy_is_not_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.infra.deployment.local.network_canary import PolicyNotEnforcedError

    _canary_result(monkeypatch, PolicyNotEnforcedError("the cluster does not enforce NetworkPolicy"))
    runner = _PlatformScriptedRunner()

    with pytest.raises(PolicyNotEnforcedError):
        platform.platform_up(_onprem_config(tmp_path), _toolkit(runner), env={})

    assert not any(c.argv[0] in ("terraform", "kind") for c in runner.calls)


def test_platform_up_on_an_onprem_cluster_changes_nothing_olf_does_not_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _canary_result(monkeypatch)
    runner = _PlatformScriptedRunner(namespace_exists=False, seaweedfs_in_state=True)

    platform.platform_up(_onprem_config(tmp_path), _toolkit(runner), env={})

    assert any(c.argv[0] == "terraform" and "apply" in c.argv for c in runner.calls)
    assert not any(c.argv[0] in ("kind", "docker") for c in runner.calls)
    assert not any("patch" in c.argv and "coredns" in c.argv for c in runner.calls)


def test_platform_up_on_an_onprem_cluster_refuses_to_adopt_an_unlabelled_namespace(tmp_path: Path) -> None:
    runner = _PlatformScriptedRunner(namespace_exists=True)

    with pytest.raises(DeploymentPreconditionError, match="without olf's labels"):
        platform.platform_up(_onprem_config(tmp_path), _toolkit(runner), env={})

    assert not any(c.argv[0] == "terraform" and ("apply" in c.argv or "import" in c.argv) for c in runner.calls)


def test_platform_up_on_an_onprem_cluster_refuses_an_image_olf_would_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _canary_result(monkeypatch)
    runner = _PlatformScriptedRunner()
    config = _onprem_config(tmp_path, environ={"BUILD_SUPERSET_IMAGE": "true"})

    with pytest.raises(DeploymentPreconditionError, match="BUILD_SUPERSET_IMAGE"):
        platform.platform_up(config, _toolkit(runner), env={})

    assert not any(c.argv[0] == "terraform" and "apply" in c.argv for c in runner.calls)


def test_platform_up_recovers_from_drifted_state_when_allowed(tmp_path: Path) -> None:
    config = _config(tmp_path, profile=Profile.SLIM, allow_platform_reset=True)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    runner = _PlatformScriptedRunner(namespace_exists=True, seaweedfs_in_state=False)
    tools = _toolkit(runner)

    platform.platform_up(config, tools, env={})

    destroy_calls = [c for c in runner.calls if c.argv[0] == "terraform" and "destroy" in c.argv]
    assert len(destroy_calls) == 1  # teardown ran as part of drift recovery
    init_calls = [c for c in runner.calls if c.argv[0] == "terraform" and "init" in c.argv]
    assert len(init_calls) >= 2  # once up front, once after the drift-triggered teardown


def test_platform_up_retries_apply_and_cleans_up_polaris_jobs_each_attempt(tmp_path: Path) -> None:
    context = DeploymentContext.local(repo_root=tmp_path, profile=Profile.SLIM)
    config = LocalDeploymentConfig.from_environment(
        {"LOCAL_UP_RETRY_ATTEMPTS": "3", "LOCAL_UP_RETRY_DELAY_SECONDS": "0"}, context=context
    )
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    runner = _PlatformScriptedRunner(namespace_exists=False, seaweedfs_in_state=True, apply_failures=1)
    tools = _toolkit(runner)

    platform.platform_up(config, tools, env={})

    apply_calls = [c for c in runner.calls if c.argv[0] == "terraform" and "apply" in c.argv]
    assert len(apply_calls) == 2  # first attempt failed, second succeeded


_NULL_IDENTITY = {"api_version": None, "kind": None, "name": None, "namespace": None}
_PORTAL = "module.portal[0].kubernetes_deployment_v1.portal"


def _deployment_state(
    identity: dict | None, *, index_key: object = 0, kind: str = "kubernetes_deployment_v1", tainted: bool = False
) -> dict:
    instance: dict = {
        "index_key": index_key,
        "attributes": {"id": "olf-system/portal", "metadata": [{"name": "portal", "namespace": "olf-system"}]},
    }
    if index_key is None:
        instance.pop("index_key")
    if identity is not None:
        instance["identity"] = identity
    if tainted:
        instance["status"] = "tainted"
    return {
        "resources": [
            {"module": "module.portal[0]", "mode": "managed", "type": kind, "name": "portal", "instances": [instance]}
        ]
    }


def test_an_instance_left_with_a_null_identity_is_found_with_its_import_id() -> None:
    found = platform.null_identity_instances(_deployment_state(_NULL_IDENTITY, tainted=True))

    assert found == [platform.NullIdentityInstance(f"{_PORTAL}[0]", "olf-system/portal", tainted=True)]


def test_a_string_index_key_is_quoted_in_the_address() -> None:
    found = platform.null_identity_instances(_deployment_state(_NULL_IDENTITY, index_key="dev"))

    assert found[0].address == f'{_PORTAL}["dev"]'


@pytest.mark.parametrize(
    "identity",
    [None, {"api_version": "apps/v1", "kind": "Deployment", "name": "portal", "namespace": "olf-system"}],
)
def test_a_stored_or_absent_identity_is_left_alone(identity: dict | None) -> None:
    assert platform.null_identity_instances(_deployment_state(identity)) == []


def test_a_helm_release_is_left_alone_because_its_import_id_is_not_its_stored_id() -> None:
    assert platform.null_identity_instances(_deployment_state(_NULL_IDENTITY, kind="helm_release")) == []


class _StateRunner(_PlatformScriptedRunner):
    """`state rm` empties the state file; `import` fails with `import_error` when it is set."""

    def __init__(self, state_path: Path, *, import_error: str = "") -> None:
        super().__init__(namespace_exists=False, seaweedfs_in_state=True)
        self._state_path, self._import_error = state_path, import_error

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        if argv[0] == "terraform" and argv[2:4] == ["state", "rm"]:
            self._state_path.write_text('{"resources": []}')
        if argv[0] == "terraform" and "import" in argv and self._import_error:
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            raise CommandExecutionError(argv, 1, stderr=self._import_error)
        return super().run(command, **kwargs)


def _with_platform_state(tmp_path: Path, state: dict) -> LocalDeploymentConfig:
    config = _config(tmp_path, profile=Profile.SLIM)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    config.paths.platform_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.platform_state_path.write_text(json.dumps(state))
    return config


def _terraform_calls(runner: RecordingRunner) -> list[list[str]]:
    return [c.argv for c in runner.calls if c.argv[0] == "terraform"]


def test_platform_up_reimports_a_null_identity_instance_before_applying(tmp_path: Path) -> None:
    config = _with_platform_state(tmp_path, _deployment_state(_NULL_IDENTITY, index_key=None))
    runner = _StateRunner(config.paths.platform_state_path)

    platform.platform_up(config, _toolkit(runner), env={})

    terraform = _terraform_calls(runner)
    removed = next(i for i, argv in enumerate(terraform) if argv[2:4] == ["state", "rm"] and _PORTAL in argv)
    imported = next(
        i for i, argv in enumerate(terraform) if "import" in argv and argv[-2:] == [_PORTAL, "olf-system/portal"]
    )
    applied = max(i for i, argv in enumerate(terraform) if "apply" in argv)
    assert removed < imported < applied
    assert not any("taint" in argv for argv in terraform)


def test_the_kubernetes_backend_reads_the_state_through_terraform_and_still_reimports(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.common.profile import Preset, legacy_single_stage_topology

    topology = replace(
        legacy_single_stage_topology(provider=Provider.ONPREM, preset=Preset.SLIM, cluster_context="k3d-x"),
        state_namespace="olf-state",
    )
    config = LocalDeploymentConfig.from_environment(
        {}, context=DeploymentContext.onprem(repo_root=tmp_path, topology=topology)
    )
    assert not config.paths.platform_state_path.exists()
    pulled = json.dumps(_deployment_state(_NULL_IDENTITY, index_key=None))

    class _PullRunner(_PlatformScriptedRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            if argv[0] == "terraform" and argv[2:4] == ["state", "pull"]:
                self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
                return CommandResult(argv=tuple(argv), returncode=0, stdout=pulled, stderr="", duration_seconds=0.0)
            return super().run(command, **kwargs)

    runner = _PullRunner(namespace_exists=False, seaweedfs_in_state=True)

    platform.reimport_null_identity_instances(config, _toolkit(runner), var_files=(), variables={}, env={})

    terraform = _terraform_calls(runner)
    assert any(argv[2:4] == ["state", "pull"] for argv in terraform)
    assert any(argv[2:4] == ["state", "rm"] and _PORTAL in argv for argv in terraform)
    assert any("import" in argv and argv[-2:] == [_PORTAL, "olf-system/portal"] for argv in terraform)


def test_a_failed_import_on_the_kubernetes_backend_pushes_the_snapshot_one_serial_past_the_current_state(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from olf.common.profile import Preset, legacy_single_stage_topology

    topology = replace(
        legacy_single_stage_topology(provider=Provider.ONPREM, preset=Preset.SLIM, cluster_context="k3d-x"),
        state_namespace="olf-state",
    )
    config = LocalDeploymentConfig.from_environment(
        {}, context=DeploymentContext.onprem(repo_root=tmp_path, topology=topology)
    )
    snapshot = {**_deployment_state(_NULL_IDENTITY, index_key=None), "lineage": "abc", "serial": 4}
    pushed: list[dict] = []

    class _RemoteRunner(_PlatformScriptedRunner):
        remote_serial = 4

        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            ok = CommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="", duration_seconds=0.0)
            if argv[0] == "terraform" and argv[2:4] == ["state", "pull"]:
                body = json.dumps({**snapshot, "serial": self.remote_serial})
                return CommandResult(argv=tuple(argv), returncode=0, stdout=body, stderr="", duration_seconds=0.0)
            if argv[0] == "terraform" and argv[2:4] == ["state", "rm"]:
                self.remote_serial += 1
                return ok
            if argv[0] == "terraform" and "import" in argv:
                raise CommandExecutionError(argv, 1, stderr="Error: connection refused")
            if argv[0] == "terraform" and argv[2:4] == ["state", "push"]:
                pushed.append(json.loads(Path(argv[4]).read_text()))
                return ok
            return super().run(command, **kwargs)

    runner = _RemoteRunner(namespace_exists=False, seaweedfs_in_state=True)

    with pytest.raises(CommandExecutionError, match="connection refused|command failed"):
        platform.reimport_null_identity_instances(config, _toolkit(runner), var_files=(), variables={}, env={})

    assert [(state["lineage"], state["serial"]) for state in pushed] == [("abc", 6)]


def test_a_tainted_instance_is_tainted_again_after_its_import(tmp_path: Path) -> None:
    config = _with_platform_state(tmp_path, _deployment_state(_NULL_IDENTITY, index_key=None, tainted=True))
    runner = _StateRunner(config.paths.platform_state_path)

    platform.reimport_null_identity_instances(config, _toolkit(runner), var_files=(), variables={}, env={})

    terraform = _terraform_calls(runner)
    imported = next(i for i, argv in enumerate(terraform) if "import" in argv)
    tainted = next(i for i, argv in enumerate(terraform) if argv[2:3] == ["taint"] and argv[-1] == _PORTAL)
    assert imported < tainted


def test_a_failed_import_puts_the_instance_back_in_state(tmp_path: Path) -> None:
    state = _deployment_state(_NULL_IDENTITY, index_key=None)
    config = _with_platform_state(tmp_path, state)
    runner = _StateRunner(config.paths.platform_state_path, import_error="Error: connection refused")

    with pytest.raises(CommandExecutionError):
        platform.reimport_null_identity_instances(config, _toolkit(runner), var_files=(), variables={}, env={})

    assert json.loads(config.paths.platform_state_path.read_text()) == state


def test_an_object_that_is_gone_stays_out_of_state_for_the_apply_to_create(tmp_path: Path) -> None:
    config = _with_platform_state(tmp_path, _deployment_state(_NULL_IDENTITY, index_key=None, tainted=True))
    runner = _StateRunner(
        config.paths.platform_state_path, import_error="Error: Cannot import non-existent remote object"
    )

    platform.reimport_null_identity_instances(config, _toolkit(runner), var_files=(), variables={}, env={})

    assert json.loads(config.paths.platform_state_path.read_text()) == {"resources": []}
    assert not any("taint" in argv for argv in _terraform_calls(runner))


def test_an_instance_without_an_import_id_is_skipped(tmp_path: Path) -> None:
    state = _deployment_state(_NULL_IDENTITY, index_key=None)
    state["resources"][0]["instances"][0]["attributes"] = {}
    config = _with_platform_state(tmp_path, state)
    runner = _StateRunner(config.paths.platform_state_path)

    platform.reimport_null_identity_instances(config, _toolkit(runner), var_files=(), variables={}, env={})

    assert not any("state" in argv or "import" in argv for argv in _terraform_calls(runner))


def _legacy_namespace_runner(*, legacy_namespace_exists: bool) -> RecordingRunner:
    """A runner whose `kubectl get namespace lakehouse` answers found/not-found."""

    class _Runner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            if "get" in argv and "namespace" in argv and "lakehouse" in argv:
                return _ok() if legacy_namespace_exists else _fail()
            return _ok()

    return _Runner()


def test_shared_namespace_replacement_fails_closed_when_the_legacy_namespace_exists(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_legacy_namespace_runner(legacy_namespace_exists=True))

    with pytest.raises(DeploymentPreconditionError, match="lakehouse"):
        platform.require_no_shared_namespace_replacement(config, tools, kube_context=config.kube_context, env={})


def test_shared_namespace_replacement_is_allowed_with_the_explicit_opt_in(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True), allow_stage_removal=True)
    tools = _toolkit(_legacy_namespace_runner(legacy_namespace_exists=True))

    platform.require_no_shared_namespace_replacement(config, tools, kube_context=config.kube_context, env={})


def test_shared_namespace_replacement_is_a_no_op_on_a_fresh_cluster(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_legacy_namespace_runner(legacy_namespace_exists=False))

    platform.require_no_shared_namespace_replacement(config, tools, kube_context=config.kube_context, env={})


def _postgres_runner(deployed_image: str, *, ok: bool = True) -> RecordingRunner:
    """A runner whose `kubectl get statefulset postgresql` answers the deployed container image."""

    class _Runner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            if "get" in argv and "statefulset" in argv and "postgresql" in argv:
                return _ok(deployed_image) if ok else _fail()
            return _ok()

    return _Runner()


def _write_catalog(root: Path, postgres: str) -> None:
    (root / "release").mkdir(parents=True, exist_ok=True)
    (root / "release" / "component-catalog.yaml").write_text(
        "kind: ComponentCatalog\ndistribution:\n  version: 0.7.0-beta.1\n"
        f"components:\n  images:\n    postgres: {postgres}\n"
    )


def test_postgres_major_change_fails_closed_on_a_data_directory_of_another_major(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    _write_catalog(
        tmp_path, "postgres:18.7-alpine@sha256:" + "a" * 64
    )  # after the config, which reads chart pins from a catalog on disk
    tools = _toolkit(_postgres_runner("postgres:16-alpine@sha256:" + "b" * 64))

    with pytest.raises(
        DeploymentPreconditionError, match=r"runs PostgreSQL 16.*deploys PostgreSQL 18.*olf infra destroy"
    ):
        platform.require_no_postgres_major_change(config, tools, kube_context=config.kube_context, env={})


def test_postgres_major_change_allows_a_minor_or_digest_change(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    _write_catalog(
        tmp_path, "postgres:18.7-alpine@sha256:" + "a" * 64
    )  # after the config, which reads chart pins from a catalog on disk
    tools = _toolkit(_postgres_runner("docker.io/library/postgres:18.6-alpine@sha256:" + "b" * 64))

    platform.require_no_postgres_major_change(config, tools, kube_context=config.kube_context, env={})


def test_postgres_major_change_is_a_no_op_on_a_fresh_cluster(tmp_path: Path) -> None:
    # No catalog on disk: a cluster without the StatefulSet never reads it.
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_postgres_runner(""))

    platform.require_no_postgres_major_change(config, tools, kube_context=config.kube_context, env={})


def test_postgres_major_change_fails_closed_when_the_statefulset_cannot_be_read(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_postgres_runner("", ok=False))

    with pytest.raises(DeploymentPreconditionError, match="could not read the deployed PostgreSQL StatefulSet"):
        platform.require_no_postgres_major_change(config, tools, kube_context=config.kube_context, env={})


def _stage_names_runner(applied: str | None, *, labelled_namespaces: str = "") -> RecordingRunner:
    """A runner whose `terraform output -json stage_names` answers `applied`,
    or fails the way an unapplied root does, and whose namespace label query
    answers `labelled_namespaces`."""

    class _Runner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            if "stage_names" in argv:
                if applied is None:
                    raise CommandExecutionError(argv, 1, stderr="No outputs found")
                return _ok(applied)
            if "namespace" in argv and "-l" in argv:
                return _ok(labelled_namespaces)
            return _ok()

    return _Runner()


def test_removing_an_applied_stage_fails_closed(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_stage_names_runner('["dev", "prod"]'))

    with pytest.raises(DeploymentPreconditionError, match="prod"):
        platform.require_no_stage_removal(config, tools, kube_context=config.kube_context, env={})


def test_removing_an_applied_stage_is_allowed_with_the_explicit_opt_in(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True), allow_stage_removal=True)
    tools = _toolkit(_stage_names_runner('["dev", "prod"]'))

    platform.require_no_stage_removal(config, tools, kube_context=config.kube_context, env={})


def test_an_unapplied_root_has_no_stage_to_remove(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_stage_names_runner(None))

    platform.require_no_stage_removal(config, tools, kube_context=config.kube_context, env={})


def test_adding_a_stage_is_not_a_removal(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True, prod=True))
    tools = _toolkit(_stage_names_runner('["dev"]'))

    platform.require_no_stage_removal(config, tools, kube_context=config.kube_context, env={})


def test_an_unreadable_state_does_not_read_as_no_stages(tmp_path: Path) -> None:
    """A guard that treats any `terraform output` failure as "no stages
    applied" waves through the very apply it exists to stop."""
    config = _config(tmp_path, topology=_topology(dev=True))

    class _Runner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            if "stage_names" in argv:
                raise CommandExecutionError(argv, 1, stderr="Failed to load state: unable to open statefile")
            return _ok()

    with pytest.raises(CommandExecutionError):
        platform.require_no_stage_removal(config, _toolkit(_Runner()), kube_context=config.kube_context, env={})


def test_a_dropped_stage_still_in_the_cluster_fails_closed_without_state(tmp_path: Path) -> None:
    """The drift path: state is missing, so `stage_names` reads as no applied
    stages, and `platform_up` would go straight to a reset whose teardown
    deletes by label -- taking a stage the profile dropped with it, under a
    guard that had nothing to read."""
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_stage_names_runner(None, labelled_namespaces="olf-system\nolf-dev\nolf-prod\n"))

    with pytest.raises(DeploymentPreconditionError, match="prod"):
        platform.require_no_stage_removal(config, tools, kube_context=config.kube_context, env={})


def test_a_dropped_stage_in_the_cluster_is_allowed_with_the_explicit_opt_in(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True), allow_stage_removal=True)
    tools = _toolkit(_stage_names_runner(None, labelled_namespaces="olf-system\nolf-dev\nolf-prod\n"))

    platform.require_no_stage_removal(config, tools, kube_context=config.kube_context, env={})


def _contracts_runner(applied: dict | None) -> RecordingRunner:
    """A runner whose `terraform output -json provider_contracts` answers `applied`, or fails the way an
    unapplied root does."""
    import json as _json

    class _Runner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            if "provider_contracts" in argv:
                if applied is None:
                    raise CommandExecutionError(argv, 1, stderr="No outputs found")
                return _ok(_json.dumps(applied))
            return _ok()

    return _Runner()


def _applied_contract(prefix: str, *, ops: str | None = None) -> dict:
    return {
        "shared": {"ops_storage": {"bucket_name": ops or f"{prefix}-ops"}},
        "stages": {
            "dev": {
                "storage": {layer: {"bucket_name": f"{prefix}-dev-{layer}"} for layer in ("bronze", "silver", "gold")}
            }
        },
    }


def test_deployed_lakehouse_named_buckets_are_refused_before_they_are_renamed(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_contracts_runner(_applied_contract("lakehouse", ops="openlakeforge-ops")))

    with pytest.raises(DeploymentPreconditionError, match="lakehouse-dev-bronze -> .*-dev-bronze") as raised:
        platform.require_no_bucket_rename(config, tools, env={})

    assert "olf infra destroy" in str(raised.value)
    assert "openlakeforge-ops ->" in str(raised.value)


def test_a_bucket_rename_is_allowed_with_the_explicit_opt_in(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True), allow_stage_removal=True)
    tools = _toolkit(_contracts_runner(_applied_contract("lakehouse", ops="openlakeforge-ops")))

    platform.require_no_bucket_rename(config, tools, env={})


def test_buckets_already_named_by_the_rule_are_not_a_rename(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    prefix = config.context.topology.profile_name
    tools = _toolkit(_contracts_runner(_applied_contract(prefix)))

    platform.require_no_bucket_rename(config, tools, env={})


def test_an_unapplied_root_has_no_bucket_to_rename(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))

    platform.require_no_bucket_rename(config, _toolkit(_contracts_runner(None)), env={})


def test_the_cluster_namespaces_of_enabled_stages_are_not_removals(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True, prod=True))
    tools = _toolkit(_stage_names_runner('["dev", "prod"]', labelled_namespaces="olf-system\nolf-dev\nolf-prod\n"))

    platform.require_no_stage_removal(config, tools, kube_context=config.kube_context, env={})


def test_the_duckdb_engines_namespaces_are_not_removals(tmp_path: Path) -> None:
    engine = "olf-dev-query\nolf-prod-query\nagent-sandbox-system\n"
    both = _toolkit(
        _stage_names_runner('["dev", "prod"]', labelled_namespaces=f"olf-system\nolf-dev\nolf-prod\n{engine}")
    )
    config = _config(tmp_path, topology=_topology(dev=True, prod=True))
    platform.require_no_stage_removal(config, both, kube_context=config.kube_context, env={})

    # State lost and PROD disabled: PROD is still reported, through its own namespace.
    lost = _toolkit(_stage_names_runner(None, labelled_namespaces=f"olf-system\nolf-dev\nolf-prod\n{engine}"))
    config = _config(tmp_path, topology=_topology(dev=True))
    assert platform.deployed_stages_the_topology_dropped(config, lost, kube_context=config.kube_context, env={}) == (
        "prod",
    )


def test_a_stage_named_by_both_signals_is_reported_once(tmp_path: Path) -> None:
    config = _config(tmp_path, topology=_topology(dev=True))
    tools = _toolkit(_stage_names_runner('["dev", "prod"]', labelled_namespaces="olf-system\nolf-dev\nolf-prod\n"))

    assert platform.deployed_stages_the_topology_dropped(config, tools, kube_context=config.kube_context, env={}) == (
        "prod",
    )


class _SecretRunner(RecordingRunner):
    def __init__(self, *, namespace: bool = True, keys: str | None = "username\npassword\n", stderr: str = "") -> None:
        super().__init__()
        self._namespace, self._keys, self._stderr = namespace, keys, stderr

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if "namespace" in argv:
            return _ok() if self._namespace else _fail()
        if "secret" in argv:
            if self._keys is None:
                return CommandResult(argv=(), returncode=1, stdout="", stderr=self._stderr, duration_seconds=0.0)
            return _ok(self._keys)
        return _ok()


def _github_config(tmp_path: Path):
    from dataclasses import replace

    from olf.common.profile import GitHubOAuthRef, GitHubSpec, IdentitySpec

    github = GitHubSpec(
        organization="openlakeforge",
        teams={"platform-admin": ("olf-admins",), "viewer": ("olf-viewers", "olf-guests")},
        oauth_app_secret_ref=GitHubOAuthRef(name="github-oauth-app", client_id_key="id", client_secret_key="secret"),
    )
    return _config(tmp_path, topology=replace(_topology(), identity=IdentitySpec(issuer="github", github=github)))


def test_github_reaches_the_root_as_team_slugs_and_secret_names_only(tmp_path: Path) -> None:
    variables = platform.platform_apply_variables(_github_config(tmp_path))

    assert variables["identity_issuer"] == "github"
    assert json.loads(variables["identity_github"]) == {
        "organization": "openlakeforge",
        "teams": {"platform-admin": ["olf-admins"], "viewer": ["olf-viewers", "olf-guests"]},
        "oauth_app_secret_ref": {"name": "github-oauth-app", "client_id_key": "id", "client_secret_key": "secret"},
    }
    assert "identity_github" not in platform.platform_apply_variables(_config(tmp_path))


def _require_github(tmp_path: Path, runner: RecordingRunner, made: list[str]) -> None:
    platform.require_github_oauth_secret(
        _github_config(tmp_path), _toolkit(runner), env={}, create_namespace=lambda: made.append("namespace")
    )


def test_a_complete_github_oauth_secret_passes(tmp_path: Path) -> None:
    made: list[str] = []
    _require_github(tmp_path, _SecretRunner(keys="id\nsecret\n"), made)
    assert made == []


@pytest.mark.parametrize(
    ("runner", "match", "made"),
    [
        (_SecretRunner(keys=None, stderr="NotFound"), "could not read it: NotFound", []),
        (_SecretRunner(keys="id\n"), r"lacks key\(s\) \['secret'\]", []),
        (_SecretRunner(namespace=False, keys=None), "could not read it", ["namespace"]),
    ],
)
def test_a_missing_github_oauth_secret_fails_before_deploy_with_the_create_command(
    tmp_path: Path, runner: RecordingRunner, match: str, made: list[str]
) -> None:
    got: list[str] = []
    with pytest.raises(DeploymentPreconditionError, match=match) as error:
        _require_github(tmp_path, runner, got)

    assert got == made  # the shared namespace is made first, so the Secret has somewhere to go
    assert 'create secret generic github-oauth-app --from-literal=id="$GITHUB_CLIENT_ID"' in str(error.value)
    assert "olf infra github connect" in str(error.value)


def test_no_github_means_no_oauth_secret_check(tmp_path: Path) -> None:
    runner = _SecretRunner(namespace=False)
    platform.require_github_oauth_secret(_config(tmp_path), _toolkit(runner), env={}, create_namespace=lambda: None)
    assert runner.calls == []


def _interactive(monkeypatch: pytest.MonkeyPatch, *, tty: bool = True, ci: str = "") -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: tty, raising=False)
    monkeypatch.setenv("CI", ci)


def _needed(tmp_path: Path, runner: RecordingRunner, *, cluster: bool, flag: bool = True) -> bool:
    from dataclasses import replace

    config = _github_config(tmp_path)
    config = replace(config, context=replace(config.context, github_connect=flag))
    tools = _toolkit(runner)
    tools.kind.get_clusters = lambda **_k: [config.cluster.name] if cluster else []  # type: ignore[method-assign]
    return platform.github_connect_needed(config, tools, env={})


@pytest.mark.parametrize(
    ("cluster", "runner", "tty", "ci", "flag", "expected"),
    [
        (False, _SecretRunner(keys=None), True, "", True, True),  # no cluster yet: it cannot hold the Secret
        (True, _SecretRunner(keys=None, stderr="NotFound"), True, "", True, True),
        (True, _SecretRunner(keys="id\nsecret\n"), True, "", True, False),  # already there: ask nothing
        (False, _SecretRunner(keys=None), False, "", True, False),
        (False, _SecretRunner(keys=None), True, "1", True, False),
        (False, _SecretRunner(keys=None), True, "", False, False),
    ],
    ids=["no-cluster", "no-secret", "secret", "piped", "ci", "flag"],
)
def test_github_connect_is_needed_only_when_interactive_and_the_secret_is_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cluster,
    runner,
    tty,
    ci,
    flag,
    expected,
) -> None:
    _interactive(monkeypatch, tty=tty, ci=ci)
    assert _needed(tmp_path, runner, cluster=cluster, flag=flag) is expected


def test_a_github_app_created_before_the_foundation_is_stored_once_the_namespace_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.infra.github_app import GitHubApp

    stored: list[GitHubApp] = []
    monkeypatch.setattr(platform, "store_app", lambda _ctx, app, _kubectl: stored.append(app))

    class Runner(_SecretRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(getattr(command, "argv", command))
            if stored and "secret" in argv:
                return _ok("id\nsecret\n")  # the Secret now exists
            return super().run(command, **kwargs)

    app = GitHubApp(7, "olf", "cid", "csecret", "pem")
    platform.require_github_oauth_secret(
        _github_config(tmp_path),
        _toolkit(Runner(keys=None, stderr="NotFound")),
        env={},
        create_namespace=lambda: None,
        github_app=app,
    )
    assert stored == [app]


def test_the_app_secret_is_read_back_from_kubectl_json_and_empty_without_an_app_id(tmp_path: Path) -> None:
    def enc(value: str) -> str:
        return base64.b64encode(value.encode()).decode()

    data = {"app-id": enc("7"), "app-slug": enc("olf"), "private-key": enc("pem"), "client-id": enc("cid")}
    out = json.dumps({"kind": "Secret", "data": data})
    read = platform.read_github_app_secret(_github_config(tmp_path), _toolkit(_SecretRunner(keys=out)), env={})
    assert read == {"app-id": "7", "app-slug": "olf", "private-key": "pem"}

    legacy = json.dumps({"data": {"client-id": enc("cid")}})
    assert platform.read_github_app_secret(_github_config(tmp_path), _toolkit(_SecretRunner(keys=legacy)), env={}) == {}


def test_a_present_github_secret_is_never_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from olf.infra import github_app

    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(platform, "store_app", lambda *a: pytest.fail("stored"))
    runner = _SecretRunner(keys="id\nsecret\n")
    platform.require_github_oauth_secret(
        _github_config(tmp_path),
        _toolkit(runner),
        env={},
        create_namespace=lambda: None,
        github_app=github_app.GitHubApp(7, "olf", "cid", "csecret", "pem"),
    )


@pytest.mark.parametrize("declared", [False, True])
def test_status_renders_certificates_only_when_access_is_declared(
    declared: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from olf.common.profile import AccessSpec
    from olf.infra.deployment.local.provider import LocalProvider

    topology = replace(_topology(), access=AccessSpec() if declared else None)
    context = SimpleNamespace(
        topology=topology, shared_namespace="olf-system", namespace_for=lambda stage: "olf-dev", enabled_stages=()
    )
    seen: dict[str, object] = {}
    monkeypatch.setattr("olf.infra.deployment.status.collect_status", lambda *_a, **kw: seen.update(kw))
    fake = SimpleNamespace(
        _contracts=lambda: None,
        context=context,
        config=SimpleNamespace(
            kube_context="c",
            paths=SimpleNamespace(kubeconfig_path="k"),
            features=SimpleNamespace(governance_enabled=False),
        ),
        tools=SimpleNamespace(kubectl=None),
        env={},
    )

    LocalProvider.status(fake)  # type: ignore[arg-type]

    assert seen["certificates"] is declared


class _StateShowRunner(RecordingRunner):
    """Answers `terraform state show` as Terraform does: `state` None is no state file, `error` any other failure."""

    def __init__(self, state: set[str] | None, *, error: str | None = None) -> None:
        super().__init__()
        self._state = state
        self._error = error

    def run(self, command, **kwargs):  # type: ignore[override]
        result = super().run(command, **kwargs)
        argv = self.last_call.argv
        if argv[0] != "terraform" or "state" not in argv or "show" not in argv:
            return result
        if self._error is not None:
            return CommandResult(argv=tuple(argv), returncode=1, stdout="", stderr=self._error, duration_seconds=0.0)
        if self._state is None:
            stderr = "Error: No state file was found!\n\nState management commands require a state file."
        elif argv[-1] in self._state:
            return _ok(f"# {argv[-1]}:")
        else:
            stderr = "Error: No instance found for the given address!\n\nThis command requires that the address ..."
        return CommandResult(argv=tuple(argv), returncode=1, stdout="", stderr=stderr, duration_seconds=0.0)


def _reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner: RecordingRunner,
    *,
    allow_platform_reset: bool = False,
    torn_down: list[bool] | None = None,
) -> tuple[bool, list[bool]]:
    from olf.infra.deployment import kube_ops
    from olf.infra.deployment.local import teardown

    torn_down = [] if torn_down is None else torn_down
    monkeypatch.setattr(kube_ops, "namespace_exists", lambda *_a, **_k: True)
    monkeypatch.setattr(teardown, "platform_down", lambda *_a, **_k: torn_down.append(True))
    config = _config(tmp_path, allow_platform_reset=allow_platform_reset)
    return platform.reset_drifted_platform_if_needed(config, _toolkit(runner), env={}), torn_down


def test_a_state_holding_the_shared_namespace_is_resumed_not_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A first apply that stopped at the GitHub Secret preflight leaves only the namespace in state; resetting
    # would delete the namespace and the Secret created in it before the second apply.
    reset, torn_down = _reset(tmp_path, monkeypatch, _StateShowRunner({"kubernetes_namespace_v1.shared"}))

    assert (reset, torn_down) == (False, [])


@pytest.mark.parametrize("state", [None, set()], ids=["no-state-file", "empty-state"])
def test_a_platform_the_state_does_not_hold_is_not_reset_without_the_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: set[str] | None
) -> None:
    # Another checkout, the other run mode or `git clean -fdx` each leave a running platform with no state here;
    # deleting every owned namespace, PVCs included, is not a recovery the deploy may choose on its own.
    torn_down: list[bool] = []
    with pytest.raises(DeploymentPreconditionError, match="--allow-platform-reset") as caught:
        _reset(tmp_path, monkeypatch, _StateShowRunner(state), torn_down=torn_down)

    assert str(_config(tmp_path).paths.platform_state_path) in str(caught.value)
    assert torn_down == []


@pytest.mark.parametrize("state", [None, set()], ids=["no-state-file", "empty-state"])
def test_the_opt_in_resets_a_platform_the_state_does_not_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: set[str] | None
) -> None:
    reset, torn_down = _reset(tmp_path, monkeypatch, _StateShowRunner(state), allow_platform_reset=True)

    assert (reset, torn_down) == (True, [True])


def test_a_state_terraform_cannot_read_stops_the_deploy_even_with_the_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unreadable is not empty: the state may well hold the platform, so neither answer is safe to act on.
    runner = _StateShowRunner(None, error="Error: Unsupported state file format")
    torn_down: list[bool] = []

    with pytest.raises(CommandExecutionError, match="Unsupported state file format"):
        _reset(tmp_path, monkeypatch, runner, allow_platform_reset=True, torn_down=torn_down)

    assert torn_down == []


def test_platform_up_uninstalls_failed_and_pending_releases_before_each_apply(tmp_path: Path) -> None:
    context = DeploymentContext.local(repo_root=tmp_path, profile=Profile.SLIM)
    config = LocalDeploymentConfig.from_environment(
        {"LOCAL_UP_RETRY_ATTEMPTS": "3", "LOCAL_UP_RETRY_DELAY_SECONDS": "0"}, context=context
    )
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    runner = _PlatformScriptedRunner(apply_failures=1)
    tools = _toolkit(runner)

    platform.platform_up(config, tools, env={})

    uninstalled = [
        (c.argv[c.argv.index("uninstall") + 1], c.argv[c.argv.index("-n") + 1])
        for c in runner.calls
        if "uninstall" in c.argv
    ]
    namespaces = config.context.owned_namespaces
    expected = [(r, ns) for _ in range(2) for ns in namespaces for r in ("stuck", "half")]
    assert sorted(uninstalled) == sorted(expected)


@pytest.mark.parametrize("with_access", [True, False])
def test_platform_up_deploys_the_platform_api_with_access_issuer_or_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_access: bool
) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec
    from olf.infra.deployment.local import images

    built: list[LocalDeploymentConfig] = []

    def prepare(_name: str, config: LocalDeploymentConfig, *_args: object, **_kwargs: object) -> None:
        built.append(config)

    monkeypatch.setattr(images, "prepare_source_image", prepare)
    # No spec.identity either way: with access the API serves callers anonymously (ADR 0021, decision 8).
    topology = replace(_topology(analytics=False), access=AccessSpec() if with_access else None)
    config = _config(tmp_path, profile=Profile.SLIM, topology=topology)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    _pin_platform_api(tmp_path)
    runner = _PlatformScriptedRunner(namespace_exists=False, seaweedfs_in_state=True)

    platform.platform_up(config, _toolkit(runner), env={})

    apply = next(c for c in runner.calls if c.argv[0] == "terraform" and "apply" in c.argv)
    reference = _PINNED_API
    assert (f"-var=platform_api_image={reference}" in apply.argv) is with_access
    assert bool(built) is with_access
    # `olf infra plan` passes platform_apply_variables alone; it must name the image the apply loads, or a plan
    # after a deploy would show the API being destroyed.
    assert (platform.platform_apply_variables(config).get("platform_api_image") == reference) is with_access


def test_source_egress_reaches_the_root_only_for_enabled_stages_that_declare_ports(tmp_path: Path) -> None:
    from dataclasses import replace

    topology = _topology(dev=True, prod=True)
    assert (
        json.loads(platform.platform_apply_variables(_config(tmp_path, topology=topology))["stage_source_egress_ports"])
        == {}
    )

    stages = tuple(
        replace(stage, source_egress_ports=(443, 5432)) if stage.name.value in {"dev", "uat"} else stage
        for stage in topology.stages
    )
    variables = platform.platform_apply_variables(_config(tmp_path, topology=replace(topology, stages=stages)))

    # uat is disabled in this topology, so its ports never reach the root.
    assert json.loads(variables["stage_source_egress_ports"]) == {"dev": [443, 5432]}


def _receivers_config(tmp_path: Path, *refs: tuple[str, str, str]):
    from dataclasses import replace

    from olf.common.profile import AlertReceiver, ResolvedObservability, SecretRef

    receivers = tuple(
        AlertReceiver(name=name, type="webhook", secret_ref=SecretRef(name=secret, key=key))
        for name, secret, key in refs
    )
    topology = _topology(analytics=False)
    observability = ResolvedObservability(
        alert_receivers=receivers, alert_platform_receivers=tuple(r.name for r in receivers)
    )
    return _config(tmp_path, topology=replace(topology, observability=observability))


def test_receivers_deploy_the_platform_api_image_without_an_issuer(tmp_path: Path) -> None:

    config = _receivers_config(tmp_path, ("ops", "ops-webhook", "url"))
    _pin_platform_api(tmp_path)

    assert platform.platform_api_variables(config) == {"platform_api_image": _PINNED_API}
    assert json.loads(platform.platform_apply_variables(config)["alert_receiver_secrets"]) == {
        "ops": {"secret_name": "ops-webhook", "key": "url", "platform": True}
    }
    slim = _config(tmp_path / "slim", topology=_topology(analytics=False))
    assert platform.platform_api_variables(slim) == {}
    assert "alert_receiver_secrets" not in platform.platform_apply_variables(slim)


def test_governance_deploys_the_platform_api_image_for_the_quality_reconciler_and_slim_does_not(tmp_path: Path) -> None:

    full = _config(tmp_path)
    _pin_platform_api(tmp_path)
    assert platform.platform_api_variables(full) == {"platform_api_image": _PINNED_API}

    # Slim has no governance, no receiver and no issuer: no image is deployed and nothing runs it.
    assert platform.platform_api_variables(_config(tmp_path / "slim", topology=_topology(analytics=False))) == {}


def test_complete_receiver_secrets_pass_and_one_read_serves_a_shared_secret(tmp_path: Path) -> None:
    config = _receivers_config(tmp_path, ("ops", "hooks", "ops-url"), ("sec", "hooks", "sec-url"))
    runner = _SecretRunner(keys="ops-url\nsec-url\n")

    platform.require_alert_receiver_secrets(config, _toolkit(runner), env={}, create_namespace=lambda: None)

    assert sum("secret" in call.argv for call in runner.calls) == 1


@pytest.mark.parametrize(
    ("runner", "match", "made"),
    [
        (_SecretRunner(keys=None, stderr="NotFound"), "Secret 'ops-webhook' is not readable", []),
        (_SecretRunner(keys="other\n"), r"lacks key 'url' \(it has \['other'\]\)", []),
        (_SecretRunner(namespace=False, keys=None), "is not readable", ["namespace"]),
    ],
)
def test_a_missing_receiver_secret_or_key_fails_the_deploy_before_apply(
    tmp_path: Path, runner: RecordingRunner, match: str, made: list[str]
) -> None:
    config = _receivers_config(tmp_path, ("ops", "ops-webhook", "url"))
    got: list[str] = []

    with pytest.raises(DeploymentPreconditionError, match=match) as error:
        platform.require_alert_receiver_secrets(
            config, _toolkit(runner), env={}, create_namespace=lambda: got.append("namespace")
        )

    assert got == made
    assert "olf infra alerts bind ops -f <profile>" in str(error.value)
    assert "kubectl" not in str(error.value)


def _discussions_config(tmp_path: Path, *webhooks: tuple[str, str, str]):
    from dataclasses import replace

    from olf.common.profile import (
        AlertReceiver,
        GitHubOAuthRef,
        GitHubSpec,
        IdentitySpec,
        ResolvedObservability,
        SecretRef,
    )

    receivers = (
        *(
            AlertReceiver(name=name, type="webhook", secret_ref=SecretRef(name=secret, key=key))
            for name, secret, key in webhooks
        ),
        AlertReceiver(name="team", type="github-discussions", repository="my-org/olf-alerts", category="Alerts"),
    )
    github = GitHubSpec(
        organization="my-org",
        teams={"platform-admin": ("olf-admins",)},
        oauth_app_secret_ref=GitHubOAuthRef(name="github-oauth-app", client_id_key="id", client_secret_key="secret"),
    )
    topology = replace(
        _topology(analytics=False),
        identity=IdentitySpec(issuer="github", github=github),
        observability=ResolvedObservability(
            alert_receivers=receivers, alert_platform_receivers=tuple(r.name for r in receivers)
        ),
    )
    return _config(tmp_path, topology=topology)


def test_a_github_discussions_receiver_with_the_app_keys_passes_the_check(tmp_path: Path) -> None:
    runner = _SecretRunner(keys="app-id\napp-slug\nprivate-key\nid\nsecret\n")

    platform.require_alert_receiver_secrets(
        _discussions_config(tmp_path), _toolkit(runner), env={}, create_namespace=lambda: None
    )


@pytest.mark.parametrize(
    ("runner", "cause"),
    [
        (_SecretRunner(keys="id\nsecret\n"), r"lacks key\(s\) \['app-id', 'private-key'\]"),
        (_SecretRunner(keys="app-id\n"), r"lacks key\(s\) \['private-key'\]"),
        (_SecretRunner(keys=None, stderr="NotFound"), "Secret 'github-oauth-app' is not readable"),
    ],
)
def test_a_github_discussions_receiver_needs_the_github_app_secret_keys(
    tmp_path: Path, runner: RecordingRunner, cause: str
) -> None:
    with pytest.raises(DeploymentPreconditionError) as error:
        platform.require_alert_receiver_secrets(
            _discussions_config(tmp_path), _toolkit(runner), env={}, create_namespace=lambda: None
        )

    message = str(error.value)
    assert "receiver 'team': a github-discussions receiver needs the GitHub App" in message
    assert re.search(cause, message)
    assert "olf infra github connect" in message


def test_a_webhook_secret_problem_is_reported_before_a_github_discussions_receiver(tmp_path: Path) -> None:
    config = _discussions_config(tmp_path, ("ops", "ops-webhook", "url"))

    with pytest.raises(DeploymentPreconditionError, match="olf infra alerts bind ops -f <profile>"):
        platform.require_alert_receiver_secrets(
            config, _toolkit(_SecretRunner(keys="app-id\nprivate-key\n")), env={}, create_namespace=lambda: None
        )


def test_a_github_discussions_receiver_reaches_the_secret_variable_with_the_app_secret(tmp_path: Path) -> None:
    variables = platform.platform_apply_variables(_discussions_config(tmp_path, ("ops", "ops-webhook", "url")))

    assert json.loads(variables["alert_receiver_secrets"]) == {
        "ops": {"secret_name": "ops-webhook", "key": "url", "platform": True},
        "team": {
            "secret_name": "github-oauth-app",
            "repository": "my-org/olf-alerts",
            "category": "Alerts",
            "api_url": "https://api.github.com",
            "platform": True,
        },
    }


def test_no_receivers_means_no_secret_check(tmp_path: Path) -> None:
    runner = _SecretRunner(namespace=False)
    platform.require_alert_receiver_secrets(_config(tmp_path), _toolkit(runner), env={}, create_namespace=lambda: None)
    assert runner.calls == []


def _kind_kubeconfig(port: int, *, cluster: str = "openlakeforge-local") -> str:
    name = f"kind-{cluster}"
    return (
        "apiVersion: v1\nkind: Config\n"
        f"clusters:\n- name: {name}\n  cluster:\n    server: https://127.0.0.1:{port}\n"
        f"contexts:\n- name: {name}\n  context:\n    cluster: {name}\n    user: {name}\n"
        f"current-context: {name}\n"
    )


class _UnreachableRunner(RecordingRunner):
    """The kubeconfig has no usable context; kind reports the cluster on `live_port`, or none."""

    def __init__(self, live_port: int | None) -> None:
        super().__init__()
        self._live_port = live_port

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if argv[:3] == ["kind", "get", "kubeconfig"]:
            return _fail() if self._live_port is None else _ok(_kind_kubeconfig(self._live_port))
        return _ok()


def _deploy_unreachable_message(config: LocalDeploymentConfig, runner: RecordingRunner) -> str:
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    with pytest.raises(DeploymentPreconditionError) as raised:
        platform.platform_up(config, _toolkit(runner), env={})
    return str(raised.value)


def test_deploy_names_the_kubeconfig_and_state_root_it_read_when_the_context_is_unreachable(tmp_path: Path) -> None:
    config = _config(tmp_path)

    message = _deploy_unreachable_message(config, _UnreachableRunner(live_port=None))

    assert str(config.paths.kubeconfig_path) in message
    assert str(tmp_path / ".tmp") in message
    assert str(config.paths.foundation_state_path) in message
    assert "Run the foundation phase before applying the local platform." in message
    assert "No kind cluster named 'openlakeforge-local' is running" in message


def test_source_deploy_points_at_the_installed_state_that_owns_the_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "olf-home"
    monkeypatch.setenv("OLF_HOME", str(home))
    installed_kubeconfig = home / "state" / "local" / "kubeconfig.yaml"
    installed_kubeconfig.parent.mkdir(parents=True)
    installed_kubeconfig.write_text(_kind_kubeconfig(43175))
    config = _config(tmp_path / "repo")
    config.paths.kubeconfig_path.parent.mkdir(parents=True)
    config.paths.kubeconfig_path.write_text(_kind_kubeconfig(34243))

    message = _deploy_unreachable_message(config, _UnreachableRunner(live_port=43175))

    assert "running at https://127.0.0.1:43175" in message
    assert "points at https://127.0.0.1:34243" in message
    assert f"installed olf kubeconfig {installed_kubeconfig} matches the running cluster" in message
    assert "deploy with the mode that deployed it: olf infra deploy (the installed olf" in message


def test_installed_deploy_points_at_the_source_tree_state_that_owns_the_cluster(tmp_path: Path) -> None:
    project = tmp_path / "project"
    context = DeploymentContext.local(repo_root=project, state_root=tmp_path / "olf-home" / "state")
    config = LocalDeploymentConfig.from_environment({}, context=context)
    source_kubeconfig = project / ".tmp" / "kubeconfigs" / "local.yaml"
    source_kubeconfig.parent.mkdir(parents=True)
    source_kubeconfig.write_text(_kind_kubeconfig(34243))

    message = _deploy_unreachable_message(config, _UnreachableRunner(live_port=34243))

    assert f"installed olf state root {tmp_path / 'olf-home' / 'state' / 'local'}" in message
    assert f"source-tree olf kubeconfig {source_kubeconfig} matches the running cluster" in message
    assert "uv run --project tools/olf --locked olf infra deploy (from the repository root)" in message
    assert "infra destroy" not in message


# The customer's own S3 store on onprem (#1697).
_STORE_KEYS = {"ONPREM_S3_ACCESS_KEY_ID": "AKIA-test-key", "ONPREM_S3_SECRET_ACCESS_KEY": "test-secret-value"}
_ALL_BUCKETS = ("acme-data-dev-bronze", "acme-data-dev-silver", "acme-data-dev-gold", "acme-data-ops")


def _external_config(tmp_path: Path) -> LocalDeploymentConfig:
    from _local_config_support import external_store_topology

    context = DeploymentContext.onprem(
        repo_root=tmp_path,
        profile=Profile.SLIM,
        kube_context="kind-openlakeforge-local",
        topology=external_store_topology(),
    )
    return LocalDeploymentConfig.from_environment({}, context=context)


class _Store:
    def __init__(self, buckets: set[str]) -> None:
        self.buckets = buckets

    def head_bucket(self, *, Bucket: str) -> None:  # noqa: N803
        from botocore.exceptions import ClientError

        if Bucket not in self.buckets:
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")


def _the_store_holds(monkeypatch: pytest.MonkeyPatch, *buckets: str) -> None:
    monkeypatch.setattr("olf.infra.deployment.local.external_store.s3_client", lambda *_, **__: _Store(set(buckets)))


def _the_host_resolves_to(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_, **__: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 9000)) for a in addresses],
    )


def test_the_store_addresses_reach_terraform_as_host_cidrs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _the_host_resolves_to(monkeypatch, "203.0.113.9", "203.0.113.5")

    variables = platform.platform_apply_variables(_external_config(tmp_path))

    assert json.loads(variables["storage_egress_cidrs"]) == ["203.0.113.5/32", "203.0.113.9/32"]
    assert "storage_egress_cidrs" not in platform.platform_destroy_variables(_external_config(tmp_path))


def test_a_store_host_that_does_not_resolve_fails_the_deploy_before_any_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    _canary_result(monkeypatch, AssertionError("the canary ran before the store was checked"))
    for name, value in _STORE_KEYS.items():
        monkeypatch.setenv(name, value)
    _the_store_holds(monkeypatch, *_ALL_BUCKETS)
    runner = _PlatformScriptedRunner()

    with pytest.raises(DeploymentPreconditionError, match="cannot resolve the S3 store host 's3.customer.test'"):
        platform.platform_up(_external_config(tmp_path), _toolkit(runner), env={})

    assert runner.calls == []


class _KeyChangeRunner(_PlatformScriptedRunner):
    """Polaris, a code server and one already-rolled reader read the key; Dex does not."""

    def run(self, command, **kwargs):  # type: ignore[override]
        import hashlib

        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        if argv[0] == "kubectl" and "get" in argv and "deployments,daemonsets,statefulsets" in argv:
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            digest = hashlib.sha256(json.dumps(list(_STORE_KEYS.values())).encode()).hexdigest()
            env = [{"name": "K", "valueFrom": {"secretKeyRef": {"name": "external-s3-creds", "key": "k"}}}]
            reader = {"kind": "Deployment", "metadata": {"name": "polaris"}}
            other = {"kind": "Deployment", "metadata": {"name": "dex"}}
            rolled = {"kind": "StatefulSet", "metadata": {"name": "collector"}}

            def pod(e, annotations=None):
                template = {"metadata": {"annotations": annotations or {}}, "spec": {"containers": [{"env": e}]}}
                return {"spec": {"template": template}}

            code_server = {
                "kind": "Deployment",
                "metadata": {
                    "name": "dagster-code",
                    "annotations": {"meta.helm.sh/release-name": "openlakeforge-project"},
                },
            }
            matching = {"openlakeforge.io/s3-credentials-digest": digest}
            items = [reader | pod(env), other | pod([]), code_server | pod(env), rolled | pod(env, matching)]
            return _ok(json.dumps({"items": items}))
        return super().run(command, **kwargs)


def test_a_failed_listing_of_the_readers_fails_the_rotation_instead_of_passing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ListingFails(_PlatformScriptedRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            if argv[0] == "kubectl" and "deployments,daemonsets,statefulsets" in argv:
                raise CommandExecutionError(argv, 1, stderr="connection refused")
            return super().run(command, **kwargs)

    _canary_result(monkeypatch)
    _the_host_resolves_to(monkeypatch, "203.0.113.5")
    for name, value in _STORE_KEYS.items():
        monkeypatch.setenv(name, value)
    _the_store_holds(monkeypatch, *_ALL_BUCKETS)

    with pytest.raises(DeploymentPreconditionError, match="Run the deploy again to finish the rotation"):
        platform.platform_up(_external_config(tmp_path), _toolkit(_ListingFails()), env={})


def test_replacing_the_key_restarts_only_the_workloads_that_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _canary_result(monkeypatch)
    _the_host_resolves_to(monkeypatch, "203.0.113.5")
    for name, value in _STORE_KEYS.items():
        monkeypatch.setenv(name, value)
    _the_store_holds(monkeypatch, *_ALL_BUCKETS)
    runner = _KeyChangeRunner()

    platform.platform_up(_external_config(tmp_path), _toolkit(runner), env={})

    patched = {c.argv[c.argv.index("patch") + 2] for c in runner.calls if c.argv[0] == "kubectl" and "patch" in c.argv}
    waited = {c.argv[c.argv.index("status") + 1] for c in runner.calls if "rollout" in c.argv and "status" in c.argv}
    # A reader already on this key is not patched again but is still waited on; the artifact-owned code server rolls
    # without being waited on.
    assert patched == {"polaris", "dagster-code"}
    # The waits come after the platform apply, which repairs what a failed run left unhealthy.
    last_apply = max(i for i, c in enumerate(runner.calls) if c.argv[0] == "terraform" and "apply" in c.argv)
    first_wait = min(i for i, c in enumerate(runner.calls) if "rollout" in c.argv and "status" in c.argv)
    assert first_wait > last_apply
    assert waited == {"deployment/polaris", "statefulset/collector"}
    assert not any(value in " ".join(c.argv) for c in runner.calls for value in _STORE_KEYS.values())


def test_a_rerun_waits_for_the_stage_readers_only_once_the_bootstraps_wrote_their_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first deploy that stopped before the OpenMetadata bootstrap left Dagster without its bot Secret."""
    from olf.infra.deployment.engine import DeploymentEngine, DeploymentPhase
    from olf.infra.deployment.local.provider import LocalProvider

    events: list[str] = []

    class _StageBlockedUntilBootstrap(_KeyChangeRunner):
        stale_verdicts = 1

        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            if "rollout" in argv and "olf-dev" in argv:
                if "openmetadata" not in events:
                    raise CommandExecutionError(argv, 1, stderr="error: timed out waiting for the condition")
                if self.stale_verdicts:
                    self.stale_verdicts -= 1
                    raise CommandExecutionError(argv, 1, stderr='error: deployment "x" exceeded its progress deadline')
            if "rollout" in argv:
                events.append(f"{argv[argv.index('-n') + 1]} {argv[argv.index('status') + 1]}")
            return super().run(command, **kwargs)

    _canary_result(monkeypatch)
    _the_host_resolves_to(monkeypatch, "203.0.113.5")
    for name, value in _STORE_KEYS.items():
        monkeypatch.setenv(name, value)
    _the_store_holds(monkeypatch, *_ALL_BUCKETS)
    monkeypatch.setattr("olf.common.tooling.retry.time.sleep", lambda _seconds: None)
    governance = "olf.infra.deployment.governance"
    monkeypatch.setattr(f"{governance}.bootstrap_polaris", lambda _provider: events.append("polaris"))
    monkeypatch.setattr(f"{governance}.bootstrap_openmetadata", lambda _provider: events.append("openmetadata"))
    provider = LocalProvider(_external_config(tmp_path), _toolkit(_StageBlockedUntilBootstrap()), {})

    DeploymentEngine(provider).deploy(DeploymentPhase.PLATFORM)

    # The Polaris bootstrap connects to Polaris, so that one has rolled before it.
    assert events.index("olf-system deployment/polaris") < events.index("polaris")
    # The deploy still succeeds only once the stage's readers run on the key.
    assert {"olf-dev deployment/polaris", "olf-dev statefulset/collector"} <= set(events)


def test_a_customer_store_reaches_terraform_as_an_endpoint_and_never_as_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _the_host_resolves_to(monkeypatch, "203.0.113.5")
    config = _external_config(tmp_path)

    for variables in (platform.platform_apply_variables(config), platform.platform_destroy_variables(config)):
        assert variables["storage_adapter"] == "s3_compatible"
        assert variables["storage_sts"] == "false"
        assert variables["storage_endpoint"] == "http://s3.customer.test:9000"
        assert variables["s3_region"] == "us-east-1"
        assert not any(value in " ".join(variables.values()) for value in _STORE_KEYS.values())


def test_the_in_cluster_store_passes_no_store_variables(tmp_path: Path) -> None:
    variables = platform.platform_apply_variables(_config(tmp_path))

    assert not {"storage_adapter", "storage_sts", "storage_endpoint"} & set(variables)


def test_a_customer_store_without_its_key_refuses_before_any_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _canary_result(monkeypatch, AssertionError("the canary ran before the store was checked"))
    for name in _STORE_KEYS:
        monkeypatch.delenv(name, raising=False)
    runner = _PlatformScriptedRunner()

    with pytest.raises(DeploymentPreconditionError, match="ONPREM_S3_ACCESS_KEY_ID and ONPREM_S3_SECRET_ACCESS_KEY"):
        platform.platform_up(_external_config(tmp_path), _toolkit(runner), env={})

    assert runner.calls == []


def test_a_customer_store_missing_buckets_refuses_naming_each_before_any_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _canary_result(monkeypatch, AssertionError("the canary ran before the store was checked"))
    for name, value in _STORE_KEYS.items():
        monkeypatch.setenv(name, value)
    _the_store_holds(monkeypatch, "acme-data-dev-bronze", "acme-data-dev-gold")
    runner = _PlatformScriptedRunner()

    with pytest.raises(DeploymentPreconditionError) as raised:
        platform.platform_up(_external_config(tmp_path), _toolkit(runner), env={})

    assert "acme-data-dev-silver" in str(raised.value) and "acme-data-ops" in str(raised.value)
    assert "acme-data-dev-bronze" not in str(raised.value)
    assert runner.calls == []


@pytest.mark.parametrize("missing", [set(), {"olf-dev"}])
def test_a_customer_store_deploy_targets_only_the_namespaces_the_cluster_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: set[str]
) -> None:
    """Terraform refuses a targeted apply while `moved` blocks are pending, so an upgrade must not need one."""
    _canary_result(monkeypatch)
    for name, value in _STORE_KEYS.items():
        monkeypatch.setenv(name, value)
    _the_store_holds(monkeypatch, *_ALL_BUCKETS)
    _the_host_resolves_to(monkeypatch, "203.0.113.5")
    monkeypatch.setattr(platform, "require_no_unowned_namespaces", lambda *_, **__: None)
    present = {"olf-system", "olf-log-collector", "olf-dev"} - missing
    monkeypatch.setattr(platform.kube_ops, "namespace_exists", lambda _kubectl, name, **_: name in present)
    runner = _PlatformScriptedRunner()

    platform.platform_up(_external_config(tmp_path), _toolkit(runner), env={})

    targets = [arg for c in runner.calls for arg in c.argv if arg.startswith("-target=")]
    assert targets == ([f"-target={platform.stage_namespace_resource_addr('dev')}"] if missing else [])
    assert sum("apply" in c.argv and bool(c.kwargs.get("input_text")) for c in runner.calls) == 3


def test_a_customer_store_key_reaches_the_pods_by_secret_before_the_apply_and_nowhere_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _canary_result(monkeypatch)
    for name, value in _STORE_KEYS.items():
        monkeypatch.setenv(name, value)
    _the_store_holds(monkeypatch, *_ALL_BUCKETS)
    _the_host_resolves_to(monkeypatch, "203.0.113.5")
    runner = _PlatformScriptedRunner()

    platform.platform_up(_external_config(tmp_path), _toolkit(runner), env={})

    terraform = [i for i, c in enumerate(runner.calls) if c.argv[0] == "terraform" and "apply" in c.argv]
    targeted = [i for i in terraform if any(arg.startswith("-target=") for arg in runner.calls[i].argv)]
    secrets = [i for i, c in enumerate(runner.calls) if "apply" in c.argv and c.kwargs.get("input_text")]
    assert targeted and len(secrets) == 3  # olf-system, olf-log-collector and olf-dev
    assert targeted[0] < secrets[0] < terraform[-1]
    written = [json.loads(runner.calls[i].kwargs["input_text"]) for i in secrets]
    assert {w["metadata"]["namespace"] for w in written} == {"olf-system", "olf-log-collector", "olf-dev"}
    assert {w["metadata"]["name"] for w in written} == {"external-s3-creds"}
    assert all(w["stringData"]["AWS_SECRET_ACCESS_KEY"] == _STORE_KEYS["ONPREM_S3_SECRET_ACCESS_KEY"] for w in written)
    # Everything else olf ran carries neither value: argv, or the stdin of any other command.
    others = [c for i, c in enumerate(runner.calls) if i not in secrets]
    assert not any(value in f"{c.argv} {c.kwargs}" for c in others for value in _STORE_KEYS.values())


_PINNED_API = "ghcr.io/acme/platform-api:1.0.0@sha256:" + "a" * 64
_BUILD_API = {"BUILD_PLATFORM_API_IMAGE": "true"}


def _with_access(config: LocalDeploymentConfig, environ: dict[str, str] | None = None) -> LocalDeploymentConfig:
    from dataclasses import replace

    from olf.common.profile import AccessSpec

    topology = replace(config.context.topology, access=AccessSpec(tls="local-ca"))
    return LocalDeploymentConfig.from_environment(environ or {}, context=replace(config.context, topology=topology))


def _pin_platform_api(root: Path) -> None:
    catalog = root / "release/component-catalog.yaml"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text(f"components:\n  images:\n    platform_api: {_PINNED_API}\n")


def test_kind_deploys_the_catalog_pinned_platform_api_image(tmp_path: Path) -> None:
    config = _with_access(_config(tmp_path, profile=Profile.SLIM))
    _pin_platform_api(tmp_path)

    assert platform.platform_api_variables(config, {}) == {"platform_api_image": _PINNED_API}


def test_kind_builds_the_platform_api_from_source_on_the_opt_in(tmp_path: Path) -> None:
    config = _with_access(_config(tmp_path, profile=Profile.SLIM), _BUILD_API)
    _pin_platform_api(tmp_path)

    variables = platform.platform_api_variables(config, _BUILD_API)

    assert variables["platform_api_image"].startswith("ghcr.io/openlakeforge/openlakeforge/platform-api:local-")


def test_onprem_refuses_the_platform_api_build_opt_in(tmp_path: Path) -> None:
    config = _with_access(_onprem_config(tmp_path), _BUILD_API)

    with pytest.raises(DeploymentPreconditionError, match="BUILD_PLATFORM_API_IMAGE"):
        platform.require_published_platform_images(config)


def test_the_platform_api_image_variable_wins_over_the_pin_and_the_build(tmp_path: Path) -> None:
    config = _with_access(_config(tmp_path, profile=Profile.SLIM), _BUILD_API)
    _pin_platform_api(tmp_path)

    variables = platform.platform_api_variables(config, {**_BUILD_API, "PLATFORM_API_IMAGE": "registry.lab/api:dev"})

    assert variables == {"platform_api_image": "registry.lab/api:dev"}


def test_a_non_amd64_host_plans_the_source_built_platform_api_it_deploys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.infra.deployment.local import images

    monkeypatch.setattr("platform.machine", lambda: "arm64")
    config = _with_access(_config(tmp_path, profile=Profile.SLIM))
    _pin_platform_api(tmp_path)

    # `olf infra plan` passes these alone, so the published amd64 pin must not appear where the deploy builds.
    assert platform.platform_api_variables(config, {}) == {
        "platform_api_image": images.source_image("platform_api", config)
    }


def test_an_exported_platform_api_image_reaches_the_apply_as_it_reaches_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec
    from olf.infra.deployment.local import images

    prepared: list[str] = []
    monkeypatch.setattr(images, "prepare_source_image", lambda _n, _c, _t, image, **_: prepared.append(image))
    monkeypatch.setenv("PLATFORM_API_IMAGE", "registry.lab/api:dev")
    config = _config(tmp_path, profile=Profile.SLIM, topology=replace(_topology(analytics=False), access=AccessSpec()))
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    _pin_platform_api(tmp_path)

    # `env` is the subprocess overlay, which carries no inherited settings.
    runner = _PlatformScriptedRunner(namespace_exists=False, seaweedfs_in_state=True)
    platform.platform_up(config, _toolkit(runner), env={})

    apply = next(c for c in runner.calls if c.argv[0] == "terraform" and "apply" in c.argv)
    assert prepared == ["registry.lab/api:dev"]
    assert "-var=platform_api_image=registry.lab/api:dev" in apply.argv


def test_the_portal_input_is_sent_only_when_the_profile_turns_it_off(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec

    def variables(access: AccessSpec) -> dict[str, str]:
        return platform.access_variables(_config(tmp_path, topology=replace(_topology(), access=access)), {})

    assert "access_portal_enabled" not in variables(AccessSpec())
    assert variables(AccessSpec(portal_enabled=False))["access_portal_enabled"] == "false"


def _with_duckdb(config: LocalDeploymentConfig) -> LocalDeploymentConfig:
    from dataclasses import replace

    from olf.common.profile import QueryEngine

    topology = replace(config.context.topology, query_engine=QueryEngine.DUCKDB)
    return LocalDeploymentConfig.from_environment({}, context=replace(config.context, topology=topology))


def test_a_stack_that_needs_no_trino_tells_the_root_to_deploy_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from olf.common.profile import ComputeEngine

    monkeypatch.setattr(platform, "manifest_path", lambda *_a, **_k: tmp_path / "agent-sandbox.yaml")
    config = _with_duckdb(_config(tmp_path, profile=Profile.SLIM))
    assert "trino_enabled" not in platform.query_engine_variables(config)

    topology = replace(config.context.topology, compute_engine=ComputeEngine.POLARS)
    config = LocalDeploymentConfig.from_environment({}, context=replace(config.context, topology=topology))

    assert platform.query_engine_variables(config)["trino_enabled"] == "false"


def test_the_deploy_waits_for_each_query_gateway_only_with_duckdb(tmp_path: Path) -> None:
    config = _config(tmp_path, profile=Profile.SLIM)
    runner = _PlatformScriptedRunner(namespace_exists=True, seaweedfs_in_state=True)

    platform.wait_for_query_gateways(config, _toolkit(runner), env={})
    assert runner.calls == []

    platform.wait_for_query_gateways(_with_duckdb(config), _toolkit(runner), env={})
    waits = [c.argv for c in runner.calls]
    assert len(waits) == len(config.context.enabled_stages) > 0
    assert all("rollout" in argv and "deployment/query-gateway" in argv for argv in waits)
    assert "olf-dev-query" in waits[0]


def test_trino_deploys_no_query_images(tmp_path: Path) -> None:
    assert platform.query_image_variables(_config(tmp_path, profile=Profile.SLIM), {}) == {}


def test_kind_builds_the_query_images_from_source(tmp_path: Path) -> None:
    variables = platform.query_image_variables(_with_duckdb(_config(tmp_path, profile=Profile.SLIM)), {})

    repository = "ghcr.io/openlakeforge/openlakeforge"
    assert variables["duckdb_query_image"].startswith(f"{repository}/duckdb-query:local-")
    assert variables["query_gateway_image"].startswith(f"{repository}/query-gateway:local-")


def test_a_query_image_variable_wins_over_the_build(tmp_path: Path) -> None:
    config = _with_duckdb(_config(tmp_path, profile=Profile.SLIM))
    given = {"DUCKDB_QUERY_IMAGE": "registry.lab/duckdb:dev", "QUERY_GATEWAY_IMAGE": "registry.lab/gateway:dev"}

    assert platform.query_image_variables(config, given) == {
        "duckdb_query_image": "registry.lab/duckdb:dev",
        "query_gateway_image": "registry.lab/gateway:dev",
    }


def test_onprem_deploys_the_query_images_a_release_stamped_and_nothing_before_one(tmp_path: Path) -> None:
    config = _with_duckdb(_onprem_config(tmp_path))
    assert platform.query_image_variables(config, {}) == {}

    catalog = tmp_path / "release/component-catalog.yaml"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text(f"components:\n  images:\n    duckdb_query: {_PINNED_API}\n")

    # Each image comes from its own pin.
    assert platform.query_image_variables(config, {}) == {"duckdb_query_image": _PINNED_API}


def test_onprem_tells_the_root_where_the_domain_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec

    access = AccessSpec(base_domain="olf.example.com", tls="local-ca")

    def addresses(config: LocalDeploymentConfig) -> str | None:
        topology = replace(config.context.topology, access=access)
        config = replace(config, context=replace(config.context, topology=topology))
        return platform.access_variables(config).get("access_addresses")

    def resolve(*_args: object, **_kwargs: object) -> list:
        return [(2, 1, 6, "", ("10.20.0.13", 443)), (2, 1, 6, "", ("10.20.0.13", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    assert json.loads(addresses(_onprem_config(tmp_path)) or "") == ["10.20.0.13"]
    assert addresses(_config(tmp_path)) is None  # on kind Traefik holds the node kind publishes

    def unresolved(*_args: object, **_kwargs: object) -> list:
        raise socket.gaierror("no such host")

    monkeypatch.setattr(socket, "getaddrinfo", unresolved)
    capsys.readouterr()
    assert json.loads(addresses(_onprem_config(tmp_path)) or "") == []
    assert "olf.example.com does not resolve" in "".join(capsys.readouterr())


@pytest.mark.parametrize(("keys", "expected"), [("id\nsecret\n", False), (None, True)], ids=["secret", "no-secret"])
def test_onprem_connects_github_only_when_the_secret_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys: str | None, expected: bool
) -> None:
    from dataclasses import replace

    _interactive(monkeypatch)
    config = _onprem_config(tmp_path)
    topology = replace(config.context.topology, identity=_github_config(tmp_path).context.topology.identity)
    config = replace(config, context=replace(config.context, topology=topology, github_connect=True))
    tools = _toolkit(_SecretRunner(keys=keys, stderr="NotFound"))
    tools.kind.get_clusters = lambda **_k: []  # type: ignore[method-assign]  # kind never knows this cluster

    assert platform.github_connect_needed(config, tools, env={}) is expected
