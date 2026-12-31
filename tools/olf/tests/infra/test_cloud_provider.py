"""`CloudProvider` orchestration tests.

The facts-before-env ordering here is the single highest-risk detail in the
AWS/Azure port: `DeploymentContext.kube_context` is unknown until the
foundation's Terraform outputs are read, unlike local's static
`kind-<cluster>`. `env` must resolve `foundation_facts` before building the
command environment, or `KUBE_CONTEXT` gets baked in empty.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from _cloud_support import FakeCloudBackend, FoundationStateRunner
from _tooling_support import RecordingRunner
from _tooling_support import _toolkit as _recording_toolkit

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.aws import AwsBackend
from olf.infra.deployment.cloud.azure import AzureBackend
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.provider import CloudProvider
from olf.infra.deployment.engine import DeploymentPhase
from olf.infra.deployment.status import StatusReport
from olf.infra.tooling.azure import AzureSdk

_FACTS = FoundationFacts(
    cluster_name="eks-openlakeforge-poc",
    kube_context="eks-openlakeforge-poc",
    project_code_repository="123.dkr.ecr.eu-west-1.amazonaws.com/project-code",
    aws_region="eu-west-1",
)


def _toolkit() -> Toolkit:
    return Toolkit.default(overrides={t: Path(t) for t in ("terraform", "docker", "kind", "kubectl", "helm")})


def _config(tmp_path: Path) -> CloudDeploymentConfig:
    context = DeploymentContext.aws(repo_root=tmp_path)
    return CloudDeploymentConfig.from_environment({}, context=context)


def test_status_reports_every_owned_namespace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from olf.common.profile import (
        DeploymentProfile,
        Preset,
        Provider,
        ProviderSpec,
        StageCapabilities,
        StageName,
        StageSpec,
        resolve_topology,
    )

    topology = resolve_topology(
        DeploymentProfile(
            name="acme-data",
            provider=ProviderSpec(type=Provider.AWS),
            preset=Preset.SLIM,
            stages=(
                StageSpec(name=StageName.DEV, capabilities=StageCapabilities()),
                StageSpec(name=StageName.PROD, capabilities=StageCapabilities()),
            ),
        )
    )
    context = DeploymentContext.aws(repo_root=tmp_path, topology=topology)
    config = CloudDeploymentConfig.from_environment({}, context=context)
    provider = CloudProvider.create(config, FakeCloudBackend(scope="aws", facts=_FACTS), toolkit=_toolkit(), environ={})
    provider.__dict__["foundation_facts"] = _FACTS
    provider.__dict__["env"] = {}
    captured: dict[str, object] = {}

    def _collect_status(_kubectl, *, namespaces, **_kwargs):
        captured["namespaces"] = namespaces
        return StatusReport(sections=())

    monkeypatch.setattr("olf.infra.deployment.status.collect_status", _collect_status)

    provider.status()

    assert captured["namespaces"] == ("olf-system", "olf-dev", "olf-prod")


def test_env_raises_before_foundation_exists(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})

    with pytest.raises(DeploymentPreconditionError, match="foundation Terraform state is missing"):
        _ = provider.env


def test_env_resolves_kube_context_from_foundation_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.foundation.require_foundation_facts", lambda cfg, tools, be, *, env: _FACTS
    )

    resolved_env = provider.env

    assert resolved_env["KUBE_CONTEXT"] == _FACTS.kube_context


def test_base_environment_preserves_automation_credentials_for_sdk_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(
        config,
        backend,
        toolkit=_toolkit(),
        environ={"AWS_WEB_IDENTITY_TOKEN_FILE": "/tmp/token", "AWS_ROLE_ARN": "arn:aws:iam::123:role/ci"},
    )
    monkeypatch.setattr(provider.tools.docker, "resolve_current_engine_endpoint", lambda **_kwargs: None)
    seen: dict[str, str] = {}
    monkeypatch.setattr(
        "olf.infra.auth.terraform_auth_environment",
        lambda _provider, env: seen.update(env) or {},
    )

    _ = provider._base_env

    assert seen["AWS_WEB_IDENTITY_TOKEN_FILE"] == "/tmp/token"
    assert seen["AWS_ROLE_ARN"] == "arn:aws:iam::123:role/ci"


def test_doctor_uses_the_selected_authentication_environment(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(
        config,
        backend,
        toolkit=_toolkit(),
        environ={"OLF_HOME": "/custom/olf", "AWS_PROFILE": "company-sso"},
    )
    seen: dict[str, str] = {}
    backend.preflight = lambda _tools, *, env: seen.update(env)  # type: ignore[method-assign]

    provider.doctor(DeploymentPhase.FOUNDATION)

    assert seen["OLF_HOME"] == "/custom/olf"
    assert seen["AWS_PROFILE"] == "company-sso"


def test_doctor_reports_azure_authenticated_after_login_with_multiple_subscriptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`doctor()` builds its preflight environment from
    `credential_selection_environment` alone - no `ARM_SUBSCRIPTION_ID`
    overlay from Terraform's authentication environment. An identity with
    several subscriptions and only saved `olf infra auth login` state must still
    report authenticated instead of "Azure subscription is not selected".
    """
    context = DeploymentContext.azure(repo_root=tmp_path)
    config = CloudDeploymentConfig.from_environment({}, context=context)
    subscriptions = [
        SimpleNamespace(subscription_id="sub-id", display_name="One", tenant_id="tenant", state="Enabled"),
        SimpleNamespace(subscription_id="other-sub-id", display_name="Two", tenant_id="tenant", state="Enabled"),
    ]
    azure_sdk = AzureSdk(
        credential=SimpleNamespace(get_token=lambda *_args: SimpleNamespace(token="arm-token")),
        subscription_client_factory=lambda _credential: SimpleNamespace(
            subscriptions=SimpleNamespace(list=lambda: subscriptions)
        ),
    )
    provider = CloudProvider.create(
        config, AzureBackend(azure_sdk), toolkit=_toolkit(), environ={"OLF_HOME": str(tmp_path)}
    )
    monkeypatch.setattr("olf.infra.auth.selected_azure_subscription", lambda _environ: "other-sub-id")

    report = provider.doctor(DeploymentPhase.FOUNDATION)

    auth_item = next(item for item in report.items if item.name == "azure authentication")
    assert auth_item.ok is True


def test_env_is_cached_and_facts_are_resolved_only_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    calls: list[int] = []

    def _fake_require(cfg, tools, be, *, env):
        calls.append(1)
        return _FACTS

    monkeypatch.setattr("olf.infra.deployment.cloud.foundation.require_foundation_facts", _fake_require)

    _ = provider.env
    _ = provider.env

    assert len(calls) == 1


def test_foundation_up_does_not_require_pre_existing_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`foundation_up` must use `_base_env`, not `env` - there is no foundation yet to derive a
    kube_context from, so reading `env` here would raise before the foundation exists.
    """
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    calls: list[str] = []

    def _fake_foundation_up(cfg, tools, be, *, environ, env):
        calls.append("foundation_up")
        return _FACTS

    monkeypatch.setattr("olf.infra.deployment.cloud.foundation.foundation_up", _fake_foundation_up)

    provider.foundation_up()

    assert calls == ["foundation_up"]


def test_platform_up_after_foundation_up_resolves_fresh_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact sequence `DeploymentEngine.deploy()` (phase=ALL) exercises on one provider
    instance: foundation_up() then platform_up(), with platform_up() needing the
    just-created foundation's facts.
    """
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})

    monkeypatch.setattr(
        "olf.infra.deployment.cloud.foundation.foundation_up",
        lambda cfg, tools, be, *, environ, env: _FACTS,
    )
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.foundation.require_foundation_facts",
        lambda cfg, tools, be, *, env: _FACTS,
    )
    seen_facts = []
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.platform.platform_up",
        lambda cfg, tools, be, facts, *, env: seen_facts.append(facts),
    )

    provider.foundation_up()
    provider.platform_up()

    assert seen_facts == [_FACTS]


def test_prepare_images_is_a_no_op(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})

    provider.prepare_images()  # must not raise, must not touch the foundation


def test_platform_plan_prepares_cached_charts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    calls: list[str] = []
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.foundation.require_foundation_facts", lambda cfg, tools, be, *, env: _FACTS
    )
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.platform.prepare_charts", lambda *args, **kwargs: calls.append("charts")
    )
    monkeypatch.setattr(provider.tools.terraform, "init", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        provider.tools.terraform,
        "plan",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )

    provider.plan(DeploymentPhase.PLATFORM)

    assert calls == ["charts"]


def test_foundation_doctor_does_not_require_or_probe_later_phase_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    required: list[str] = []
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.provider.base_report",
        lambda **kwargs: required.extend(kwargs["required_tools"]) or [],
    )
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.provider.docker_health",
        lambda *args, **kwargs: pytest.fail("no docker"),
    )

    provider.doctor(DeploymentPhase.FOUNDATION)

    assert required == ["terraform", "kubectl"]


def test_artifacts_doctor_requires_and_probes_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    required: list[str] = []
    health_calls: list[str] = []
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.provider.base_report",
        lambda **kwargs: required.extend(kwargs["required_tools"]) or [],
    )
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.provider.docker_health",
        lambda *args, **kwargs: health_calls.append("docker") or None,
    )
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_args, **_kwargs: None)

    provider.doctor(DeploymentPhase.ARTIFACTS)

    assert required == ["terraform", "kubectl", "docker"]
    assert health_calls == ["docker"]


def test_cloud_artifacts_doctor_requires_platform_provider_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_args, **_kwargs: None)

    report = provider.doctor(DeploymentPhase.ARTIFACTS)

    contracts_item = next(item for item in report.items if item.name == "aws platform provider contracts")
    assert contracts_item.ok is False


def test_platform_doctor_does_not_require_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    required: list[str] = []
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.provider.base_report",
        lambda **kwargs: required.extend(kwargs["required_tools"]) or [],
    )

    provider.doctor(DeploymentPhase.PLATFORM)

    assert required == ["terraform", "kubectl", "helm"]


def test_local_platform_doctor_reports_missing_explicit_tfvars(tmp_path: Path) -> None:
    from olf.common.deployment.local.config import LocalDeploymentConfig
    from olf.infra.deployment.local.provider import LocalProvider

    context = DeploymentContext.local(repo_root=tmp_path)
    config = LocalDeploymentConfig.from_environment({"LOCAL_TFVARS_FILE": "missing.tfvars"}, context=context)
    provider = LocalProvider.create(config, toolkit=_toolkit(), environ={})

    report = provider.doctor(DeploymentPhase.PLATFORM)

    tfvars_item = next(item for item in report.items if item.name == "local platform tfvars")
    assert not tfvars_item.ok


def test_doctor_resolves_the_active_docker_context_for_the_engine_check(tmp_path: Path) -> None:
    """`command_env` scopes DOCKER_CONFIG to an OLF-owned directory, which
    drops the user's `currentContext`. Without resolving the active engine
    endpoint, `docker version` falls back to the default context's socket and
    doctor reports a colima/Rancher/remote engine as unreachable even though
    `olf infra deploy` (via `_base_env`) drives it perfectly well.
    """
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={})
    seen: dict[str, str] = {}
    provider.tools.docker.resolve_current_engine_endpoint = (  # type: ignore[method-assign]
        lambda **_kwargs: "unix:///Users/dev/.colima/default/docker.sock"
    )
    provider.tools.docker.version = lambda *, env: (
        seen.update(env)
        or SimpleNamespace(  # type: ignore[method-assign]
            ok=True, stdout="Docker Engine", stderr=""
        )
    )

    provider.doctor(DeploymentPhase.ARTIFACTS)

    assert seen["DOCKER_HOST"] == "unix:///Users/dev/.colima/default/docker.sock"


def test_doctor_keeps_an_explicit_docker_host_override(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", facts=_FACTS)
    provider = CloudProvider.create(config, backend, toolkit=_toolkit(), environ={"DOCKER_HOST": "tcp://explicit:2375"})
    resolved: list[str] = []
    provider.tools.docker.resolve_current_engine_endpoint = (  # type: ignore[method-assign]
        lambda **_kwargs: resolved.append("called") or "unix:///should/not/be/used.sock"
    )
    provider.tools.docker.version = lambda *, env: SimpleNamespace(  # type: ignore[method-assign]
        ok=True, stdout="Docker Engine", stderr=""
    )

    provider.doctor(DeploymentPhase.ARTIFACTS)

    assert resolved == [], "an explicit DOCKER_HOST must not be overridden by context detection"


def test_doctor_reads_contracts_through_the_toolkit_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A scoped `environ` lacks OLF_TOOLCHAIN_MODE, so a resolver rebuilt from
    it selects managed provisioning and reaches the network."""

    def _no_rebuild(**_kwargs: object) -> None:
        raise AssertionError("doctor must not build a second resolver")

    monkeypatch.setattr("olf.common.tooling.resolver.build_resolver", _no_rebuild)
    provider = CloudProvider.create(_config(tmp_path), AwsBackend(), toolkit=_toolkit(), environ={})

    report = provider.doctor(DeploymentPhase.ALL)

    assert any(item.name == "aws platform provider contracts" for item in report.items)


def test_the_image_command_returns_the_published_example_without_building(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _cloud_support import _published_cloud_config
    from _local_config_support import _PIN

    from olf.infra.deployment.cloud import images

    provider = CloudProvider.create(_published_cloud_config(tmp_path), AwsBackend(), toolkit=_toolkit(), environ={})
    monkeypatch.setattr(images, "build_and_push_project_code_image", lambda *a, **k: pytest.fail("built"))

    assert provider.build_project_image() == _PIN
    assert provider.build_project_image(push=False) == _PIN


@pytest.mark.parametrize(
    ("outcome", "ok", "detail"),
    [
        (True, False, "no foundation in the remote state; run olf infra deploy --phase foundation"),
        (False, True, ""),
        (DeploymentPreconditionError("could not read the remote foundation state"), False, "could not read"),
    ],
)
def test_doctor_checks_a_remote_foundation_instead_of_assuming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: object, ok: bool, detail: str
) -> None:
    provider = CloudProvider.create(
        _config(tmp_path),
        FakeCloudBackend(scope="aws", facts=_FACTS),
        toolkit=_toolkit(),
        environ={"DOCKER_HOST": "unix:///docker.sock"},
    )
    monkeypatch.setattr("olf.infra.deployment.cloud.provider.local_foundation_state_missing", lambda _config: False)

    def remote_missing(*_args: object, **_kwargs: object) -> bool:
        if isinstance(outcome, Exception):
            raise outcome
        return bool(outcome)

    monkeypatch.setattr("olf.infra.deployment.cloud.provider.remote_foundation_missing", remote_missing)

    report = provider.doctor(DeploymentPhase.PLATFORM)

    item = next(item for item in report.items if item.name == "foundation state")
    assert item.ok is ok
    assert detail in item.detail


def test_ovhcloud_doctor_asks_the_remote_state_for_the_foundation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    provider = CloudProvider.create(
        _config(tmp_path),
        FakeCloudBackend(scope="ovhcloud", facts=_FACTS),
        toolkit=_toolkit(),
        environ={
            "DOCKER_HOST": "unix:///docker.sock",
            "OVH_CLOUD_PROJECT_SERVICE": "0123456789abcdef0123456789abcdef",
            "OVH_S3_ACCESS_KEY": "access",
            "OVH_S3_SECRET_KEY": "secret",
        },
    )
    monkeypatch.setattr("olf.infra.deployment.cloud.provider.local_foundation_state_missing", lambda _config: False)
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.provider.remote_foundation_missing",
        lambda *_args, **_kwargs: asked.append("remote") or True,
    )

    report = provider.doctor(DeploymentPhase.PLATFORM)

    item = next(item for item in report.items if item.name == "foundation state")
    assert asked == ["remote"]
    assert item.ok is False


def _destroy_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: FoundationStateRunner
) -> tuple[CloudProvider, list[str]]:
    from olf.common.tooling.resolver import PathExecutableResolver
    from olf.common.tooling.terraform import Terraform
    from olf.infra.deployment.cloud import foundation, teardown

    resolver = PathExecutableResolver(overrides={"terraform": Path("terraform")})
    toolkit = SimpleNamespace(terraform=Terraform(runner, resolver))
    provider = CloudProvider.create(
        _config(tmp_path),
        FakeCloudBackend(scope="aws"),
        toolkit=toolkit,
        environ={},  # type: ignore[arg-type]
    )
    provider.__dict__["_base_env"] = {}
    provider.__dict__["env"] = {}
    order: list[str] = []

    def _facts(*_args, **_kwargs):
        order.append(f"facts(outputs_restored={runner.outputs_present})")
        return _FACTS

    monkeypatch.setattr(foundation, "require_foundation_facts", _facts)
    monkeypatch.setattr(teardown, "platform_down", lambda *_a, **_k: order.append("platform_down"))
    return provider, order


def test_platform_down_refreshes_the_outputs_a_partial_destroy_dropped_before_reading_the_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FoundationStateRunner(["fake_cluster.this", "fake_pool.this"])
    provider, order = _destroy_provider(tmp_path, monkeypatch, runner)

    provider.platform_down()

    refreshes = [c for c in runner.calls if "-refresh-only" in c.argv]
    assert len(refreshes) == 1
    assert "-var=cluster_name=fake-cluster" in refreshes[0].argv
    assert order == ["facts(outputs_restored=True)", "platform_down"]


def test_platform_down_runs_no_apply_when_the_outputs_are_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FoundationStateRunner(["fake_cluster.this"], outputs_present=True)
    provider, order = _destroy_provider(tmp_path, monkeypatch, runner)

    provider.platform_down()

    assert not any(c.argv[2:3] == ["apply"] for c in runner.calls)
    assert order == ["facts(outputs_restored=True)", "platform_down"]


@pytest.mark.parametrize("drops", [[], ["fake_cluster.this"]])
def test_platform_down_stops_and_names_what_is_left_when_the_cluster_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drops: list[str]
) -> None:
    resources = ["fake_network.this", "data.fake_zone.this"] + (["fake_cluster.this"] if drops else [])
    runner = FoundationStateRunner(resources, refresh_drops=drops)
    provider, order = _destroy_provider(tmp_path, monkeypatch, runner)

    with pytest.raises(DeploymentPreconditionError, match="already gone") as raised:
        provider.platform_down()

    message = str(raised.value)
    assert "fake_network.this" in message
    assert "data.fake_zone" not in message
    assert "olf infra destroy --provider aws --phase foundation" in message
    assert order == []


def test_platform_down_with_an_empty_foundation_state_reaches_the_facts_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FoundationStateRunner([])
    provider, order = _destroy_provider(tmp_path, monkeypatch, runner)

    provider.platform_down()

    assert not any(c.argv[2:3] == ["apply"] for c in runner.calls)
    assert order == ["facts(outputs_restored=False)", "platform_down"]


def _dead_api_provider(tmp_path: Path, state: str | None) -> tuple[CloudProvider, FoundationStateRunner]:
    # kubectl answers with no context at all, so the reachability check fails; the cloud and Terraform answer.
    runner = FoundationStateRunner(["fake_cluster.this"], outputs_present=True)
    config = _config(tmp_path)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    if state is not None:
        config.paths.platform_state_path.parent.mkdir(parents=True, exist_ok=True)
        config.paths.platform_state_path.write_text(state)
    provider = CloudProvider.create(
        config, FakeCloudBackend(scope="scaleway"), toolkit=_recording_toolkit(runner), environ={}
    )
    provider.__dict__["_base_env"] = {}
    return provider, runner


def _resource(kind: str, attributes: dict[str, str], mode: str = "managed") -> dict[str, object]:
    return {"mode": mode, "type": kind, "name": "this", "instances": [{"attributes": attributes}]}


def _destroyed(runner: RecordingRunner) -> bool:
    return any(c.argv[0] == "terraform" and "destroy" in c.argv for c in runner.calls)


def test_a_destroy_with_a_dead_api_names_the_command_and_the_cloud_resources_left(tmp_path: Path) -> None:
    resources = [
        _resource("scaleway_object_bucket", {"name": "acme-bronze", "id": "fr-par/acme-bronze"}),
        _resource("scaleway_iam_policy", {"id": "policy-id", "description": "secret-description"}),
        _resource("scaleway_iam_api_key", {"id": "SCWACCESSKEY", "secret_key": "secret-value"}),
        _resource("kubernetes_secret_v1", {"id": "olf-dev/secret-object"}),
        _resource("random_password", {"id": "secret-random", "result": "secret-result"}),
        _resource("scaleway_account_project", {"name": "looked-up"}, mode="data"),
    ]
    provider, runner = _dead_api_provider(tmp_path, json.dumps({"resources": resources}))

    with pytest.raises(DeploymentPreconditionError) as raised:
        provider.platform_down()

    message = str(raised.value)
    assert "does not answer, although the cloud still has the cluster" in message
    assert "nothing was changed" in message
    assert "olf infra destroy --provider scaleway --phase foundation --force" in message
    assert "scaleway_object_bucket acme-bronze" in message
    assert "scaleway_iam_policy policy-id" in message
    assert "scaleway_iam_api_key at scaleway_iam_api_key.this" in message
    assert "Load balancers and volumes that the cluster itself created are not in that state" in message
    for hidden in ("secret", "SCWACCESSKEY", "looked-up", "kubernetes_", "random_"):
        assert hidden not in message
    assert not _destroyed(runner)


@pytest.mark.parametrize("state", [None, "not json"])
def test_a_destroy_with_a_dead_api_and_an_unreadable_platform_state_still_says_what_to_run(
    tmp_path: Path, state: str | None
) -> None:
    provider, runner = _dead_api_provider(tmp_path, state)

    with pytest.raises(DeploymentPreconditionError) as raised:
        provider.platform_down()

    message = str(raised.value)
    assert "does not answer" in message
    assert "--phase foundation --force" in message
    assert "could not be read" in message
    assert not _destroyed(runner)


@pytest.mark.parametrize("read", [lambda provider: provider.env, lambda provider: provider.status()])
def test_outside_a_destroy_a_dead_api_keeps_its_message(tmp_path: Path, read: Callable) -> None:
    provider, _ = _dead_api_provider(tmp_path, None)

    with pytest.raises(DeploymentPreconditionError, match="Run the foundation phase before applying"):
        read(provider)


def test_a_forced_foundation_destroy_with_a_dead_api_reaches_terraform_destroy(tmp_path: Path) -> None:
    provider, runner = _dead_api_provider(tmp_path, None)

    provider.foundation_down(force=True)

    assert _destroyed(runner)
    assert not any(c.argv[0] == "kubectl" for c in runner.calls)
