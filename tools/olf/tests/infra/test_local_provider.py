from __future__ import annotations

import contextlib
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from _tooling_support import RecordedCall, RecordingRunner

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.tooling.docker import Docker
from olf.common.tooling.helm import Helm
from olf.common.tooling.kind import Kind
from olf.common.tooling.kubectl import Kubectl
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.terraform import Terraform
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.engine import DeploymentPhase
from olf.infra.deployment.local.provider import LocalProvider

_TOOLS = ("terraform", "docker", "kind", "kubectl", "helm")


def _topology():
    from _local_support import _topology as topology

    return topology()


def _toolkit() -> Toolkit:
    runner = RecordingRunner(CommandResult(argv=(), returncode=0, stdout="", stderr="", duration_seconds=0.0))
    resolver = PathExecutableResolver(overrides={tool: Path(tool) for tool in _TOOLS})
    return Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )


def _config(tmp_path: Path) -> LocalDeploymentConfig:
    context = DeploymentContext.local(repo_root=tmp_path)
    return LocalDeploymentConfig.from_environment({}, context=context)


def test_env_excludes_ambient_variables_not_scoped_by_the_deployment(tmp_path: Path) -> None:
    ambient = {
        "PATH": "/usr/bin",
        "DATABASE_URL": "postgres://prod-user:s3cr3t@db.internal/prod",
        "SENTRY_DSN": "https://public@sentry.example/1",
        "DOCKER_HOST": "unix:///var/run/docker.sock",
    }

    provider = LocalProvider.create(_config(tmp_path), toolkit=_toolkit(), environ=ambient)

    env = provider.env

    assert "DATABASE_URL" not in env
    assert "SENTRY_DSN" not in env
    assert "PATH" not in env


def test_env_still_carries_every_deployment_scoped_key(tmp_path: Path) -> None:
    # DOCKER_HOST left unset so the ambient-context resolution path (covered
    # separately below) doesn't need scripting here.
    provider = LocalProvider.create(_config(tmp_path), toolkit=_toolkit(), environ={})

    env = provider.env

    assert env["KUBECONFIG"] == str(provider.context.paths.kubeconfig_path)
    assert env["KUBE_CONTEXT"] == provider.context.kube_context
    assert env["DOCKER_CONFIG"] == str(provider.context.paths.docker_config_dir)
    assert env["HELM_REPOSITORY_CONFIG"] == str(provider.context.paths.helm_repository_config)
    assert env["HELM_REPOSITORY_CACHE"] == str(provider.context.paths.helm_repository_cache)
    assert env["SUPERSET_REPORT_WORK_DIR"] == str(provider.context.paths.superset_report_work_dir)
    assert env["OPENLAKEFORGE_PORT_FORWARD_LOG_PREFIX"] == str(provider.context.paths.port_forward_log_prefix)


def test_env_resolves_docker_host_from_ambient_context_when_unset(tmp_path: Path) -> None:
    class _ScriptedRunner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            stdout = "colima\n" if argv[-2:] == ["context", "show"] else "unix:///colima/docker.sock\n"
            return CommandResult(argv=tuple(argv), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)

    runner = _ScriptedRunner()
    resolver = PathExecutableResolver(overrides={tool: Path(tool) for tool in _TOOLS})
    toolkit = Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )

    provider = LocalProvider.create(_config(tmp_path), toolkit=toolkit, environ={})

    assert provider.env["DOCKER_HOST"] == "unix:///colima/docker.sock"


def test_env_falls_back_to_colima_socket_when_ambient_context_resolution_is_dead(tmp_path: Path) -> None:
    """The endpoint `docker context show`/`inspect` returns can point at a
    socket file left behind by a daemon that exited without unlinking it -
    a stale Docker Desktop socket. `LocalProvider.env` must not accept
    it just because the inode exists; it must fall back to a live Colima
    socket."""
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        stale_socket = Path(home) / "stale" / "docker.sock"
        stale_socket.parent.mkdir(parents=True, exist_ok=True)
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(str(stale_socket))
        dead.close()  # leaves the socket-type inode behind with nothing listening

        default_socket = Path(home) / ".colima" / "default" / "docker.sock"
        default_socket.parent.mkdir(parents=True, exist_ok=True)
        live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        live.bind(str(default_socket))
        live.listen(1)

        class _ScriptedRunner(RecordingRunner):
            def run(self, command, **kwargs):  # type: ignore[override]
                argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
                self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
                stdout = "colima\n" if argv[-2:] == ["context", "show"] else f"unix://{stale_socket}\n"
                return CommandResult(argv=tuple(argv), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)

        with contextlib.closing(live):
            runner = _ScriptedRunner()
            resolver = PathExecutableResolver(overrides={tool: Path(tool) for tool in _TOOLS})
            toolkit = Toolkit(
                runner=runner,
                resolver=resolver,
                terraform=Terraform(runner, resolver),
                helm=Helm(runner, resolver),
                kubectl=Kubectl(runner, resolver),
                docker=Docker(runner, resolver),
                kind=Kind(runner, resolver),
            )

            provider = LocalProvider.create(_config(tmp_path), toolkit=toolkit, environ={"HOME": home})

            assert provider.env["DOCKER_HOST"] == f"unix://{default_socket}"


def test_foundation_doctor_does_not_require_helm(tmp_path: Path, monkeypatch) -> None:
    provider = LocalProvider.create(_config(tmp_path), toolkit=_toolkit(), environ={})
    required: list[str] = []
    health_calls: list[str] = []
    monkeypatch.setattr(
        "olf.infra.deployment.local.provider.base_report",
        lambda **kwargs: required.extend(kwargs["required_tools"]) or [],
    )
    monkeypatch.setattr(
        "olf.infra.deployment.local.provider.docker_health",
        lambda *args, **kwargs: health_calls.append("docker") or None,
    )

    provider.doctor(DeploymentPhase.FOUNDATION)

    assert required == ["terraform", "kubectl", "docker", "kind"]
    assert health_calls == ["docker"]


def test_doctor_reports_a_competing_wsl_time_source_without_failing(tmp_path: Path, monkeypatch) -> None:
    provider = LocalProvider.create(_config(tmp_path), toolkit=_toolkit(), environ={})
    monkeypatch.setattr("olf.infra.deployment.local.provider.base_report", lambda **kwargs: [])
    monkeypatch.setattr("olf.infra.deployment.local.provider.docker_health", lambda *args, **kwargs: None)
    monkeypatch.setattr("olf.infra.deployment.local.wsl_clock.is_wsl", lambda *args: True)
    monkeypatch.setattr(
        "olf.infra.deployment.local.wsl_clock.ProcessRunner",
        lambda: SimpleNamespace(run=lambda *args, **kwargs: SimpleNamespace(ok=True)),
    )

    report = provider.doctor(DeploymentPhase.FOUNDATION)

    clock = next(item for item in report.items if item is not None and item.name == "WSL clock")
    assert clock.ok is True
    assert "systemd-timesyncd" in clock.detail


def test_artifacts_doctor_does_not_require_helm(tmp_path: Path, monkeypatch) -> None:
    provider = LocalProvider.create(_config(tmp_path), toolkit=_toolkit(), environ={})
    required: list[str] = []
    monkeypatch.setattr(
        "olf.infra.deployment.local.provider.base_report",
        lambda **kwargs: required.extend(kwargs["required_tools"]) or [],
    )
    monkeypatch.setattr("olf.infra.deployment.local.provider.docker_health", lambda *args, **kwargs: None)
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_args, **_kwargs: None)

    provider.doctor(DeploymentPhase.ARTIFACTS)

    assert required == ["terraform", "kubectl", "docker", "kind"]


def test_artifacts_doctor_requires_platform_provider_contracts(tmp_path: Path, monkeypatch) -> None:
    provider = LocalProvider.create(_config(tmp_path), toolkit=_toolkit(), environ={})
    monkeypatch.setattr("olf.infra.deployment.local.provider.docker_health", lambda *args, **kwargs: None)
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_args, **_kwargs: None)

    report = provider.doctor(DeploymentPhase.ARTIFACTS)

    contracts_item = next(
        item for item in report.items if item is not None and item.name == "platform provider contracts"
    )
    assert contracts_item.ok is False


def test_artifacts_doctor_uses_the_configured_contract_root(tmp_path: Path, monkeypatch) -> None:
    contract_root = tmp_path / "custom-platform"
    observed: list[str] = []
    provider = LocalProvider.create(
        _config(tmp_path), toolkit=_toolkit(), environ={"OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR": str(contract_root)}
    )
    monkeypatch.setattr("olf.infra.deployment.local.provider.docker_health", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "olf.common.contract_state.load_provider_contracts",
        lambda path, **_kwargs: observed.append(path) or {"schema_version": "2.0.0"},
    )

    report = provider.doctor(DeploymentPhase.ARTIFACTS)

    assert observed == [str(contract_root.resolve())]
    contracts_item = next(
        item for item in report.items if item is not None and item.name == "platform provider contracts"
    )
    assert contracts_item.ok is True


def test_platform_plan_prepares_cached_chart(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    provider = LocalProvider.create(config, toolkit=_toolkit(), environ={})
    calls: list[str] = []
    monkeypatch.setattr(
        "olf.infra.deployment.local.platform.prepare_charts", lambda *args, **kwargs: calls.append("charts")
    )

    provider.plan(DeploymentPhase.PLATFORM)

    assert calls == ["charts"]


def test_build_project_image_pushes_so_a_revision_can_name_a_digest(tmp_path: Path, monkeypatch) -> None:
    """Local has no registry of its own; a revision still needs a pullable digest.

    A kind-only image has just a local config Id, which `olf infra project build`
    rejects, so the default has to publish to whatever
    `PROJECT_CODE_IMAGE_REPOSITORY` names.
    """
    from olf.infra.deployment.local import images
    from olf.infra.deployment.local import provider as provider_module

    monkeypatch.setattr(
        "olf.common.image_build.build_project_code_image",
        lambda *a, **k: "ghcr.io/acme/project-code:dev",
    )
    monkeypatch.setattr(images, "load_image_into_kind", lambda *a, **k: None)
    monkeypatch.setattr(provider_module.log, "step", lambda _message: None)
    pushed: list[str] = []

    provider = LocalProvider.create(_config(tmp_path), toolkit=_toolkit(), environ={})
    monkeypatch.setattr(provider.tools.docker, "push", lambda image, **k: pushed.append(image))

    assert provider.build_project_image() == "ghcr.io/acme/project-code:dev"
    assert pushed == ["ghcr.io/acme/project-code:dev"]

    pushed.clear()
    monkeypatch.setattr(images, "load_local_image_into_kind", lambda image, *a, **k: f"local/{image}")

    assert provider.build_project_image(push=False) == "local/ghcr.io/acme/project-code:dev"
    assert pushed == []


def test_the_image_command_returns_the_published_example_without_building(tmp_path: Path, monkeypatch) -> None:
    import platform

    from _local_config_support import _PIN, _published_config

    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr("olf.common.image_build.build_project_code_image", lambda *a, **k: pytest.fail("built"))
    provider = LocalProvider.create(_published_config(tmp_path), toolkit=_toolkit(), environ={})

    assert provider.build_project_image() == _PIN


def test_edited_code_without_a_repository_is_never_pushed_to_the_example_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _local_config_support import _published_config

    from olf.common.deployment.errors import DeploymentPreconditionError
    from olf.infra.deployment.local import images

    (tmp_path / "lakehouse_code").mkdir()
    (tmp_path / "lakehouse_code" / "definitions.py").write_text("defs = 1\n")
    project = tmp_path / "acme"
    (project / "lakehouse_code").mkdir(parents=True)
    (project / "lakehouse_code" / "definitions.py").write_text("acme = 1\n")
    built: list[str] = []
    monkeypatch.setattr(
        "olf.common.image_build.build_project_code_image", lambda config, *a, **k: built.append("x") or "img:local"
    )
    monkeypatch.setattr(images, "load_image_into_kind", lambda *a, **k: None)
    provider = LocalProvider.create(_published_config(tmp_path, project_root=project), toolkit=_toolkit(), environ={})
    monkeypatch.setattr(provider.tools.docker, "push", lambda image, **k: pytest.fail(f"pushed {image}"))

    with pytest.raises(DeploymentPreconditionError, match=r"spec\.project\.image\.repository"):
        provider.build_project_image()
    assert built == []

    monkeypatch.setattr(images, "load_local_image_into_kind", lambda image, *a, **k: f"olf.local/{image}")

    assert provider.build_project_image(push=False) == "olf.local/img:local"


def _github_provider(tmp_path: Path) -> LocalProvider:
    from dataclasses import replace

    from olf.common.profile import AccessSpec, GitHubOAuthRef, GitHubSpec, IdentitySpec

    github = GitHubSpec("acme", {}, GitHubOAuthRef(name="github-oauth-app"))
    topology = replace(
        _topology(),
        access=AccessSpec(base_domain="olf.example", tls="local-ca"),
        identity=IdentitySpec(issuer="github", github=github),
    )
    context = DeploymentContext.local(repo_root=tmp_path, topology=topology)
    config = LocalDeploymentConfig.from_environment({}, context=context)
    return LocalProvider.create(config, toolkit=_toolkit(), environ={})


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        (True, "GitHub App installed on acme"),
        (False, "Install the GitHub App on acme: https://github.com/apps/olf/installations/new"),
        (
            None,
            "Install the GitHub App on acme (if not installed; GitHub could not confirm): https://github.com/apps/olf/installations/new",
        ),
    ],
    ids=["installed", "not-installed", "unknown"],
)
def test_deploy_ends_with_the_portal_and_what_github_says_about_the_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    installed: bool | None,
    expected: str,
) -> None:
    provider = _github_provider(tmp_path)
    secret = {"app-id": "7", "app-slug": "olf", "private-key": "pem-material"}
    monkeypatch.setattr("olf.infra.deployment.local.platform.read_github_app_secret", lambda *a, **k: secret)
    monkeypatch.setattr("olf.infra.github_app.app_installed", lambda **k: installed)
    monkeypatch.setattr(
        "olf.infra.deployment.local.artifacts.artifacts_deploy",
        lambda *a, **k: print("artifacts done"),
    )

    provider.artifacts_deploy()

    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "artifacts done"
    assert lines[-2] == "==> OpenLakeForge is ready: https://olf.example"
    assert lines[-1] == expected
    assert "pem-material" not in "".join(lines)


def test_deploy_summary_says_nothing_about_a_secret_without_an_app_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("olf.infra.deployment.local.platform.read_github_app_secret", lambda *a, **k: {})
    monkeypatch.setattr("olf.infra.github_app.app_installed", lambda **k: pytest.fail("asked GitHub"))
    monkeypatch.setattr("olf.infra.deployment.local.artifacts.artifacts_deploy", lambda *a, **k: None)

    _github_provider(tmp_path).artifacts_deploy()

    assert "GitHub App" not in capsys.readouterr().out


def test_the_github_flow_runs_before_the_foundation_and_platform_reuses_its_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.infra import github_app

    app = github_app.GitHubApp(7, "olf", "cid", "csecret", "pem")
    calls: list[str] = []
    seen: dict[str, object] = {}
    monkeypatch.setattr("olf.infra.deployment.local.platform.github_connect_needed", lambda *a, **k: True)
    monkeypatch.setattr(github_app, "create_app", lambda ctx, **k: calls.append("github") or app)
    monkeypatch.setattr(
        "olf.infra.deployment.local.foundation.foundation_up",
        lambda *a, **k: calls.append("foundation"),
    )
    monkeypatch.setattr("olf.infra.deployment.local.network_canary.require_policy_enforcement", lambda *a, **k: None)
    monkeypatch.setattr("olf.infra.deployment.local.platform.platform_up", lambda *a, **k: seen.update(k))
    provider = _github_provider(tmp_path)

    provider.before_deploy()
    provider.foundation_up()
    provider.platform_up()
    assert calls == ["github", "foundation"]  # the browser step precedes the cluster work; platform reuses the App
    assert seen["github_app"] is app


def test_deploy_summary_omits_the_install_link_when_connect_did_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from olf.common.profile import AccessSpec

    context = DeploymentContext.local(repo_root=tmp_path, topology=replace(_topology(), access=AccessSpec()))
    provider = LocalProvider.create(
        LocalDeploymentConfig.from_environment({}, context=context), toolkit=_toolkit(), environ={}
    )
    monkeypatch.setattr("olf.infra.deployment.local.platform.platform_up", lambda *a, **k: None)
    monkeypatch.setattr("olf.infra.deployment.local.artifacts.artifacts_deploy", lambda *a, **k: None)

    provider.platform_up()
    provider.artifacts_deploy()

    out = capsys.readouterr().out
    assert "http" in out and "Install the GitHub App" not in out


def test_onprem_pushes_the_project_image_and_never_calls_kind(tmp_path: Path, monkeypatch) -> None:
    from olf.common.deployment.errors import DeploymentPreconditionError
    from olf.infra.deployment.local import images
    from olf.infra.deployment.local import provider as provider_module

    monkeypatch.setattr("olf.common.image_build.build_project_code_image", lambda *a, **k: "reg.example/acme/code:dev")
    for name in ("load_image_into_kind", "load_local_image_into_kind"):
        monkeypatch.setattr(images, name, lambda *a, **k: pytest.fail("kind was called"))
    monkeypatch.setattr(provider_module.log, "step", lambda _message: None)
    pushed: list[str] = []
    context = DeploymentContext.onprem(repo_root=tmp_path, kube_context="k3d-olf-onprem")
    config = LocalDeploymentConfig.from_environment({}, context=context)
    provider = LocalProvider.create(config, toolkit=_toolkit(), environ={})
    monkeypatch.setattr(provider.tools.docker, "push", lambda image, **k: pushed.append(image))

    assert provider.build_project_image() == "reg.example/acme/code:dev"
    assert pushed == ["reg.example/acme/code:dev"]
    with pytest.raises(DeploymentPreconditionError, match="spec.project.image.repository"):
        provider.build_project_image(push=False)


def test_doctor_names_the_lifecycle_rules_a_customer_store_needs_without_failing(tmp_path: Path, monkeypatch) -> None:
    from _local_config_support import external_store_topology

    monkeypatch.setattr("olf.infra.deployment.local.provider.base_report", lambda **kwargs: [])
    context = DeploymentContext.onprem(
        repo_root=tmp_path, kube_context="k3d-olf-onprem", topology=external_store_topology()
    )
    config = LocalDeploymentConfig.from_environment({}, context=context)
    provider = LocalProvider.create(config, toolkit=_toolkit(), environ={})
    monkeypatch.setattr(provider, "_kube_context_item", lambda: None)

    report = provider.doctor(DeploymentPhase.PLATFORM)

    note = next(item for item in report.items if item is not None and item.name == "object-store retention")
    assert note.ok is True
    assert "acme-data-ops" in note.detail
    assert "activations/dev/logs/v2/ after 30 days" in note.detail
    assert "platform/logs/v2/ after 30 days" in note.detail
    assert "alerts/history/ after 30 days" in note.detail
    assert "never alerts/state/" in note.detail
    assert "On every bucket, abort unfinished multipart uploads after 7 days" in note.detail


@pytest.mark.parametrize(
    ("environ", "published", "refused"),
    [({}, False, True), ({"PROJECT_CODE_IMAGE_REPOSITORY": "reg.example/acme/code"}, False, False), ({}, True, False)],
)
def test_onprem_refuses_a_project_without_a_pullable_image_before_deploying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], published: bool, refused: bool
) -> None:
    from dataclasses import replace

    from olf.common.deployment.errors import DeploymentPreconditionError
    from olf.infra.deployment.engine import DeploymentEngine

    context = DeploymentContext.onprem(repo_root=tmp_path, kube_context="k3d-olf-onprem")
    config = LocalDeploymentConfig.from_environment(environ, context=context)
    config = replace(config, images=replace(config.images, project_code_published=published))
    provider = LocalProvider.create(config, toolkit=_toolkit(), environ={})
    applied: list[str] = []
    monkeypatch.setattr("olf.infra.deployment.engine.project_not_runnable_reason", lambda _root: None)
    monkeypatch.setattr(DeploymentEngine, "_deploy_step", lambda self, step: applied.append(step.value))
    monkeypatch.setattr(provider, "before_deploy", lambda: None)
    monkeypatch.setattr("olf.infra.deployment.local.provider.base_report", lambda **kwargs: [])
    monkeypatch.setattr(provider.tools.kubectl, "require_context_reachable", lambda *a, **k: None)
    engine = DeploymentEngine(provider)

    for phase in (DeploymentPhase.ALL, DeploymentPhase.ARTIFACTS):
        if refused:
            with pytest.raises(DeploymentPreconditionError, match=r"spec\.project\.image\.repository"):
                engine.deploy(phase)
        else:
            engine.deploy(phase)
    assert bool(applied) is not refused
    item = next(i for i in engine.doctor(DeploymentPhase.ALL).items if i is not None and i.name == "project image")
    assert item.ok is not refused

    applied.clear()
    engine.deploy(DeploymentPhase.PLATFORM)
    assert applied == ["platform"]
