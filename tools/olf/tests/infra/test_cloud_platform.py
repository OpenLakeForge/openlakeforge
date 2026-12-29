from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from _cloud_support import FakeCloudBackend
from _tooling_support import RecordedCall, RecordingRunner, _fail, _ok, _toolkit

from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.profile import Provider
from olf.common.tooling.process import CommandResult
from olf.infra.deployment.cloud import platform
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig

_FACTS = FoundationFacts(
    cluster_name="eks-openlakeforge-poc",
    kube_context="eks-openlakeforge-poc",
    project_code_repository="123.dkr.ecr.eu-west-1.amazonaws.com/project-code",
    aws_region="eu-west-1",
)


def _config(
    tmp_path: Path, *, enable_analytics: str = "true", topology=None, provider: Provider = Provider.AWS
) -> CloudDeploymentConfig:
    profile = Profile.FULL if enable_analytics == "true" else Profile.SLIM
    context_factory = DeploymentContext.aws if provider is Provider.AWS else DeploymentContext.azure
    context = context_factory(repo_root=tmp_path, profile=profile, topology=topology)
    return CloudDeploymentConfig.from_environment({}, context=context)


def _topology(*, dev_analytics: bool, prod_analytics: bool):
    from olf.common.profile import (
        DeploymentProfile,
        Preset,
        ProviderSpec,
        StageCapabilities,
        StageName,
        StageSpec,
        resolve_topology,
    )

    return resolve_topology(
        DeploymentProfile(
            name="acme-data",
            provider=ProviderSpec(type=Provider.AWS),
            preset=Preset.SLIM,
            stages=(
                StageSpec(
                    name=StageName.DEV,
                    capabilities=StageCapabilities(analytics=dev_analytics, governance=False),
                ),
                StageSpec(
                    name=StageName.PROD,
                    capabilities=StageCapabilities(analytics=prod_analytics, governance=False),
                ),
            ),
        )
    )


class _PlatformScriptedRunner(RecordingRunner):
    """Chart cache hits (`helm show chart` succeeds) so tests exercise orchestration, not chart caching."""

    def __init__(
        self,
        *,
        namespace_exists: bool = False,
        legacy_namespace_exists: bool = False,
        applied_stages: str | None = None,
        namespace_in_state: bool | None = None,
    ) -> None:
        super().__init__()
        self._namespace_exists = namespace_exists
        self._namespace_in_state = namespace_exists if namespace_in_state is None else namespace_in_state
        self._legacy_namespace_exists = legacy_namespace_exists
        self._applied_stages = applied_stages

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = [str(part) for part in (command.argv if hasattr(command, "argv") else command)]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if argv[0] == "helm" and argv[1:3] == ["show", "chart"]:
            return _ok()
        if "provider_contracts" in argv:
            return _ok("{}")
        if any(str(argument) == "stage_names" for argument in argv):
            return _ok(self._applied_stages or "[]")
        if "namespace" in argv and "-l" in argv:
            return _ok()
        if argv[0] == "terraform" and "state" in argv:
            return _ok() if self._namespace_in_state else _fail("Error: No instance found for the given address!")
        if argv[0] == "kubectl" and "namespace" in argv and "get" in argv:
            if "lakehouse" in argv:
                return _ok() if self._legacy_namespace_exists else _fail()
            return _ok() if self._namespace_exists else _fail()
        return _ok()


def _github_config(provider: Provider = Provider.SCALEWAY):
    from olf.common.profile import GitHubOAuthRef, GitHubSpec, IdentitySpec

    github = GitHubSpec("acme", {}, GitHubOAuthRef(name="github-oauth-app"))
    return SimpleNamespace(
        context=SimpleNamespace(
            provider=provider,
            shared_namespace="olf-system",
            topology=SimpleNamespace(access=None, identity=IdentitySpec(issuer="github", github=github)),
        ),
        paths=SimpleNamespace(kubeconfig_path=Path("kc")),
    )


class _SecretKubectl:
    def __init__(self, result: CommandResult) -> None:
        self.result, self.reads = result, []

    def get(self, *args, **kwargs):
        self.reads.append((args, kwargs))
        return self.result


def test_cloud_platform_refuses_a_missing_github_secret_before_any_apply() -> None:
    kubectl = _SecretKubectl(_fail('Error from server (NotFound): secrets "github-oauth-app" not found'))
    tools = SimpleNamespace(kubectl=kubectl)  # no terraform or helm: reaching them would fail differently

    with pytest.raises(DeploymentPreconditionError, match="olf infra github connect"):
        platform.platform_up(_github_config(), tools, FakeCloudBackend(scope="scaleway"), _FACTS, env={})

    assert kubectl.reads[0][1]["context"] == _FACTS.kube_context
    assert kubectl.reads[0][1]["namespace"] == "olf-system"


def test_cloud_platform_refuses_a_github_secret_without_the_client_keys() -> None:
    tools = SimpleNamespace(kubectl=_SecretKubectl(_ok("private-key\napp-id\n")))

    with pytest.raises(DeploymentPreconditionError, match=r"lacks key\(s\) \['client-id', 'client-secret'\]"):
        platform.require_github_oauth_secret(_github_config(Provider.OVHCLOUD), tools, _FACTS, env={})


def test_cloud_platform_accepts_a_present_github_secret_and_skips_other_providers() -> None:
    present = SimpleNamespace(kubectl=_SecretKubectl(_ok("client-id\nclient-secret\napp-id\n")))
    platform.require_github_oauth_secret(_github_config(), present, _FACTS, env={})

    unread = _SecretKubectl(_fail())
    platform.require_github_oauth_secret(_github_config(Provider.AWS), SimpleNamespace(kubectl=unread), _FACTS, env={})
    assert unread.reads == []


def test_platform_up_does_not_log_in_to_a_registry_for_superset(tmp_path: Path) -> None:
    config = _config(tmp_path, enable_analytics="true")
    config.paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
    config.charts["trino"].package_path.write_text("cached")
    config.charts["dagster"].package_path.write_text("cached")
    backend = FakeCloudBackend(scope="aws")
    tools = _toolkit(_PlatformScriptedRunner())

    platform.platform_up(config, tools, backend, _FACTS, env={})

    assert "registry_login" not in backend.calls


@pytest.mark.parametrize(("scope", "provider"), [("aws", Provider.AWS), ("azure", Provider.AZURE)])
def test_platform_up_refuses_removing_an_applied_stage(tmp_path: Path, scope: str, provider: Provider) -> None:
    config = _config(tmp_path, enable_analytics="false", provider=provider)
    config.paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
    config.charts["trino"].package_path.write_text("cached")
    config.charts["dagster"].package_path.write_text("cached")
    backend = FakeCloudBackend(scope=scope)
    tools = _toolkit(_PlatformScriptedRunner(applied_stages='["dev", "prod"]'))

    with pytest.raises(DeploymentPreconditionError, match="prod"):
        platform.platform_up(config, tools, backend, _FACTS, env={})


def test_azure_platform_up_refuses_to_replace_the_legacy_shared_namespace(tmp_path: Path) -> None:
    config = _config(tmp_path, enable_analytics="false", provider=Provider.AZURE)
    config.paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
    config.charts["trino"].package_path.write_text("cached")
    config.charts["dagster"].package_path.write_text("cached")
    backend = FakeCloudBackend(scope="azure")
    tools = _toolkit(_PlatformScriptedRunner(legacy_namespace_exists=True))

    with pytest.raises(DeploymentPreconditionError, match="lakehouse"):
        platform.platform_up(config, tools, backend, _FACTS, env={})


def test_platform_up_uses_backend_apply_variables_and_var_file(tmp_path: Path) -> None:
    config = _config(tmp_path, enable_analytics="false")
    config.paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
    config.charts["trino"].package_path.write_text("cached")
    config.charts["dagster"].package_path.write_text("cached")
    backend = FakeCloudBackend(scope="aws")
    runner = _PlatformScriptedRunner()
    tools = _toolkit(runner)

    platform.platform_up(config, tools, backend, _FACTS, env={})

    assert "platform_apply_variables" in backend.calls
    apply_call = next(c for c in runner.calls if c.argv[0] == "terraform" and c.argv[2:3] == ["apply"])
    assert "-var=namespace=olf-dev" in apply_call.argv


def test_a_retry_repairs_the_null_identity_the_failed_attempt_left_in_the_remote_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "init_terraform", lambda *args, **kwargs: None)  # it would reach the state bucket
    context = DeploymentContext.aws(repo_root=tmp_path, profile=Profile.SLIM)
    config = CloudDeploymentConfig.from_environment({"AWS_UP_RETRY_DELAY_SECONDS": "0"}, context=context)
    config.paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
    config.charts["trino"].package_path.write_text("cached")
    config.charts["dagster"].package_path.write_text("cached")
    config.paths.platform_terraform_dir.mkdir(parents=True, exist_ok=True)
    (config.paths.platform_terraform_dir / "backend.tf").write_text("")
    entry = {"attributes": {"id": "olf-system/portal"}, "status": "tainted"}
    null = {"api_version": None, "kind": None, "name": None, "namespace": None}

    def state(serial: int, instance: dict) -> dict:
        resource = {"mode": "managed", "type": "kubernetes_deployment_v1", "name": "portal", "instances": [instance]}
        return {"lineage": "abc", "serial": serial, "resources": [resource]}

    class _RemoteRunner(_PlatformScriptedRunner):
        remote: dict = {}
        applied: list[dict] = []

        def run(self, command, **kwargs):  # type: ignore[override]
            result = super().run(command, **kwargs)
            argv = self.calls[-1].argv
            if argv[0] == "terraform" and argv[2:4] == ["state", "pull"]:
                return _ok(json.dumps(self.remote) if self.remote else "")
            if argv[0] == "terraform" and argv[2:4] == ["state", "push"]:
                self.remote = json.loads(Path(argv[4]).read_text())
            if argv[0] == "terraform" and argv[2] == "apply":
                self.applied.append(self.remote)
                if len(self.applied) == 1:
                    self.remote = state(4, {**entry, "identity": null})
                    raise CommandExecutionError(argv, 1, stderr="Waiting for rollout to finish")
            return result

    runner = _RemoteRunner()
    platform.platform_up(config, _toolkit(runner), FakeCloudBackend(scope="aws"), _FACTS, env={})

    assert runner.applied == [{}, state(5, entry)]


def test_platform_guards_use_the_foundation_kube_context(tmp_path: Path) -> None:
    config = _config(tmp_path, enable_analytics="false")
    config.paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
    config.charts["trino"].package_path.write_text("cached")
    config.charts["dagster"].package_path.write_text("cached")
    runner = _PlatformScriptedRunner()

    platform.platform_up(config, _toolkit(runner), FakeCloudBackend(scope="aws"), _FACTS, env={})

    guard_calls = [
        call for call in runner.calls if call.argv[0] == "kubectl" and ("-l" in call.argv or "lakehouse" in call.argv)
    ]
    assert guard_calls
    assert all(call.argv[1:3] == ["--context", _FACTS.kube_context] for call in guard_calls)


def test_platform_up_cleans_up_polaris_jobs_only_when_backend_requests_it(tmp_path: Path) -> None:
    config = _config(tmp_path, enable_analytics="false")
    config.paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
    config.charts["trino"].package_path.write_text("cached")
    config.charts["dagster"].package_path.write_text("cached")

    backend_no_cleanup = FakeCloudBackend(scope="aws", cleanup_polaris=False)
    tools = _toolkit(_PlatformScriptedRunner())
    platform.platform_up(config, tools, backend_no_cleanup, _FACTS, env={})
    assert not any("get" in c.argv and "jobs" in c.argv for c in tools.runner.calls)

    backend_cleanup = FakeCloudBackend(scope="azure", cleanup_polaris=True)
    tools2 = _toolkit(_PlatformScriptedRunner())
    platform.platform_up(config, tools2, backend_cleanup, _FACTS, env={})
    jobs_calls = [c for c in tools2.runner.calls if "get" in c.argv and "jobs" in c.argv]
    assert jobs_calls
    # Polaris runs in the shared namespace ("olf-system"), not the selected
    # stage's ("olf-dev") - scanning the stage namespace here never finds a
    # failed Polaris bootstrap job to clean up before retrying.
    assert all("-n" in c.argv and c.argv[c.argv.index("-n") + 1] == "olf-system" for c in jobs_calls)


@pytest.mark.parametrize(("in_state", "adopt"), [(False, True), (True, False)])
def test_s3_cloud_adopts_the_connect_namespace_in_the_apply_not_by_cli_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_state: bool, adopt: bool
) -> None:
    monkeypatch.setattr(platform, "_GITHUB_IDENTITY_PROVIDERS", (Provider.AWS,))  # stand-in for the s3-cloud providers
    config = _config(tmp_path, enable_analytics="false")
    config.paths.helm_cache_dir.mkdir(parents=True, exist_ok=True)
    config.charts["trino"].package_path.write_text("cached")
    config.charts["dagster"].package_path.write_text("cached")
    runner = _PlatformScriptedRunner(namespace_exists=True, namespace_in_state=in_state)

    platform.platform_up(config, _toolkit(runner), FakeCloudBackend(scope="scaleway"), _FACTS, env={})

    assert not any(c.argv[0] == "terraform" and "import" in c.argv for c in runner.calls)
    apply_call = next(c for c in runner.calls if c.argv[0] == "terraform" and c.argv[2:3] == ["apply"])
    assert ("-var=adopt_shared_namespace=true" in apply_call.argv) is adopt


def _dns01_config(provider: Provider = Provider.SCALEWAY, *, enabled: bool = True):
    from olf.common.profile import AccessSpec, AcmeDns01Spec

    dns01 = AcmeDns01Spec("cloudflare-api-token", "api-token") if enabled else None
    return SimpleNamespace(
        context=SimpleNamespace(
            provider=provider,
            shared_namespace="olf-system",
            topology=SimpleNamespace(access=AccessSpec("data.example.com", "acme", acme_dns01=dns01)),
        ),
        paths=SimpleNamespace(kubeconfig_path=Path("kc")),
    )


def test_cloud_platform_refuses_a_missing_dns01_secret_naming_the_namespace_and_command() -> None:
    kubectl = _SecretKubectl(_fail('Error from server (NotFound): secrets "cloudflare-api-token" not found'))

    tools = SimpleNamespace(kubectl=kubectl)
    with pytest.raises(DeploymentPreconditionError, match=r"'olf-system'[\s\S]*kubectl -n olf-system create secret"):
        platform.require_acme_dns01_secret(_dns01_config(), tools, _FACTS, env={})

    assert kubectl.reads[0][1]["namespace"] == "olf-system"


def test_cloud_platform_refuses_a_dns01_secret_without_the_token_key() -> None:
    tools = SimpleNamespace(kubectl=_SecretKubectl(_ok("other\n")))

    with pytest.raises(DeploymentPreconditionError, match="lacks key 'api-token'"):
        platform.require_acme_dns01_secret(_dns01_config(Provider.OVHCLOUD), tools, _FACTS, env={})


def test_cloud_platform_accepts_a_present_dns01_secret_and_skips_http01() -> None:
    present = SimpleNamespace(kubectl=_SecretKubectl(_ok("api-token\n")))
    platform.require_acme_dns01_secret(_dns01_config(), present, _FACTS, env={})

    unread = _SecretKubectl(_fail())
    platform.require_acme_dns01_secret(_dns01_config(enabled=False), SimpleNamespace(kubectl=unread), _FACTS, env={})
    assert unread.reads == []
