from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from olf.cli import app
from olf.common.developer_overrides import OVERRIDES
from olf.common.profile import Provider, StageName

runner = CliRunner()
_UNPINNED = SimpleNamespace(platform_version=None)


class _FakeEngine:
    def __init__(self) -> None:
        self.deploy_calls: list = []
        self.destroy_calls: list = []
        self.confirm_empty = None
        self.forward_called = False
        self.raise_on_deploy: Exception | None = None
        self.raise_on_plan: Exception | None = None
        self.plan_changes = False
        self.kubernetes_upgrade: str | None = None
        self.doctor_items: tuple = ()

    def require_current_superset_image(self) -> None: ...

    def require_published_platform_api_image(self) -> None: ...

    def deploy(self, phase):
        self.deploy_calls.append(phase)
        if self.raise_on_deploy is not None:
            raise self.raise_on_deploy

    def destroy(self, phase, *, force=False, confirm_empty=None):
        self.destroy_calls.append((phase, force))
        self.confirm_empty = confirm_empty

    def status(self):
        from olf.infra.deployment.status import StatusReport, StatusSection

        return StatusReport(sections=(StatusSection(title="Pods", output="no resources"),))

    def forward(self) -> None:
        self.forward_called = True

    def doctor(self, phase):
        from olf.common.deployment.inspection import DoctorReport

        print("==> provisioning terraform")
        return DoctorReport(items=self.doctor_items)

    def plan(self, phase) -> bool:
        print("Terraform will perform the following actions:")
        if self.raise_on_plan is not None:
            raise self.raise_on_plan
        return self.plan_changes


_EXTERNAL_IDENTITY_YAML = (
    "  identity:\n"
    "    issuer: external\n"
    "    issuer_url: https://login.example.com/\n"
    "    role_claim: groups\n"
    "    role_mapping:\n"
    "      platform-admin: [olf-admins]\n"
)


@pytest.fixture
def fake_engine(monkeypatch: pytest.MonkeyPatch) -> _FakeEngine:
    engine = _FakeEngine()
    monkeypatch.setattr(
        "olf.infra.commands.deployment._build_context",
        lambda *a, **k: SimpleNamespace(has_foundation=True, provider=Provider.LOCAL, topology=_UNPINNED),
    )
    monkeypatch.setattr("olf.infra.commands.deployment._build_engine", lambda *a, **k: engine)
    return engine


def test_deploy_forwards_kubeconfig_path_to_build_context(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

    def _capture_build_context(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(provider=Provider.LOCAL, topology=_UNPINNED)

    engine = _FakeEngine()
    monkeypatch.setattr("olf.infra.commands.deployment._build_context", _capture_build_context)
    monkeypatch.setattr("olf.infra.commands.deployment._build_engine", lambda *a, **k: engine)

    result = runner.invoke(app, ["infra", "deploy", "--kubeconfig-path", "/tmp/custom/kind-smoke.yaml"])

    assert result.exit_code == 0
    assert calls[0]["kubeconfig_path"] == "/tmp/custom/kind-smoke.yaml"


def test_build_context_honors_kubeconfig_path_override_for_cloud_providers(tmp_path: Path) -> None:
    """Regression test: `_build_context` used to gate `kubeconfig_path` on
    `Provider.LOCAL`, silently ignoring the documented `AWS_KUBECONFIG_PATH`/
    `AZURE_KUBECONFIG_PATH` concurrent-deployment overrides for cloud.
    """
    import os

    from olf.infra.commands.deployment import _build_context

    override = tmp_path / "custom" / "aws-smoke.yaml"
    old_repo_root = os.environ.get("OPENLAKEFORGE_REPO_ROOT")
    os.environ["OPENLAKEFORGE_REPO_ROOT"] = str(tmp_path)
    try:
        context = _build_context("aws", profile="full", cluster_name="", kubeconfig_path=str(override))
    finally:
        if old_repo_root is None:
            os.environ.pop("OPENLAKEFORGE_REPO_ROOT", None)
        else:
            os.environ["OPENLAKEFORGE_REPO_ROOT"] = old_repo_root

    assert context.paths.kubeconfig_path == override


def test_deploy_defaults_to_all_phases(fake_engine: _FakeEngine) -> None:
    from olf.infra.deployment.engine import DeploymentPhase

    result = runner.invoke(app, ["infra", "deploy", "--provider", "local", "--profile", "full"])

    assert result.exit_code == 0
    assert fake_engine.deploy_calls == [DeploymentPhase.ALL]


def test_platform_apply_never_routes_to_artifacts(monkeypatch: pytest.MonkeyPatch) -> None:
    from olf.infra.deployment.engine import DeploymentPhase

    engine = _FakeEngine()
    monkeypatch.setattr("olf.infra.commands.platform.deployment_context_for_profile", lambda *a, **k: object())
    monkeypatch.setattr("olf.infra.commands.platform._engine", lambda *a, **k: engine)

    result = runner.invoke(app, ["infra", "platform", "apply", "-f", "openlakeforge.yaml"])

    assert result.exit_code == 0, result.output
    assert engine.deploy_calls == [DeploymentPhase.FOUNDATION, DeploymentPhase.PREFETCH, DeploymentPhase.PLATFORM]


@pytest.mark.parametrize("flag, allowed", [([], False), (["--allow-stage-removal"], True)])
def test_platform_apply_opts_into_stage_removal_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, flag: list[str], allowed: bool
) -> None:
    """The v0.3 profile path needs its own opt-in: without it the removal guard
    refuses every apply that drops a stage, with no way to proceed."""
    from olf.infra.commands._shared import deployment_context_for_profile

    contexts: list = []

    def resolve(profile_file: str, **kwargs):
        contexts.append(deployment_context_for_profile(profile_file, **kwargs))
        return contexts[-1]

    monkeypatch.setattr("olf.infra.commands.platform.deployment_context_for_profile", resolve)
    monkeypatch.setattr("olf.infra.commands.platform._engine", lambda *a, **k: _FakeEngine())
    profile = Path(__file__).resolve().parents[4] / "openlakeforge.conformance.yaml"

    result = runner.invoke(app, ["infra", "platform", "apply", "-f", str(profile), *flag])

    assert result.exit_code == 0, result.output
    assert [context.allow_stage_removal for context in contexts] == [allowed]


@pytest.mark.parametrize("flag, allowed", [([], False), (["--allow-platform-reset"], True)])
def test_deploy_opts_into_a_platform_reset_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, flag: list[str], allowed: bool
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "olf.infra.commands.deployment._build_context",
        lambda *a, **k: calls.append(k) or SimpleNamespace(provider=Provider.LOCAL, topology=_UNPINNED),
    )
    monkeypatch.setattr("olf.infra.commands.deployment._build_engine", lambda *a, **k: _FakeEngine())

    result = runner.invoke(app, ["infra", "deploy", *flag])

    assert result.exit_code == 0, result.output
    assert [call["allow_platform_reset"] for call in calls] == [allowed]


@pytest.mark.parametrize("flag, allowed", [([], False), (["--allow-platform-reset"], True)])
def test_platform_apply_opts_into_a_platform_reset_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, flag: list[str], allowed: bool
) -> None:
    from olf.infra.commands._shared import deployment_context_for_profile

    contexts: list = []

    def resolve(profile_file: str, **kwargs):
        contexts.append(deployment_context_for_profile(profile_file, **kwargs))
        return contexts[-1]

    monkeypatch.setattr("olf.infra.commands.platform.deployment_context_for_profile", resolve)
    monkeypatch.setattr("olf.infra.commands.platform._engine", lambda *a, **k: _FakeEngine())
    profile = Path(__file__).resolve().parents[4] / "openlakeforge.conformance.yaml"

    result = runner.invoke(app, ["infra", "platform", "apply", "-f", str(profile), *flag])

    assert result.exit_code == 0, result.output
    assert [context.allow_platform_reset for context in contexts] == [allowed]


def test_deploy_routes_phase_flag(fake_engine: _FakeEngine) -> None:
    from olf.infra.deployment.engine import DeploymentPhase

    result = runner.invoke(app, ["infra", "deploy", "--phase", "platform"])

    assert result.exit_code == 0
    assert fake_engine.deploy_calls == [DeploymentPhase.PLATFORM]


@pytest.mark.parametrize("command", ["deploy", "plan"])
def test_deploy_and_plan_warn_about_developer_overrides_only_when_set(
    fake_engine: _FakeEngine, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    for entry in OVERRIDES:
        monkeypatch.delenv(entry.name.replace("{SCOPE}", "LOCAL"), raising=False)
    quiet = runner.invoke(app, ["infra", command])
    monkeypatch.setenv("PROJECT_CODE_IMAGE_TAG", "dev-1")
    loud = runner.invoke(app, ["infra", command])

    assert "developer overrides" not in quiet.stderr
    assert "WARN: developer overrides set in this shell" in loud.stderr
    assert "PROJECT_CODE_IMAGE_TAG=dev-1" in loud.stderr


def test_deploy_rejects_unknown_phase(fake_engine: _FakeEngine) -> None:
    result = runner.invoke(app, ["infra", "deploy", "--phase", "bogus"])

    assert result.exit_code == 1
    assert fake_engine.deploy_calls == []


def test_deploy_rejects_unknown_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    result = runner.invoke(app, ["infra", "deploy", "--provider", "bogus"])

    assert result.exit_code == 1


def test_deploy_maps_deployment_error_to_exit_1(fake_engine: _FakeEngine) -> None:
    from olf.common.deployment.errors import DeploymentPreconditionError

    fake_engine.raise_on_deploy = DeploymentPreconditionError("kubeconfig missing")

    result = runner.invoke(app, ["infra", "deploy"])

    assert result.exit_code == 1
    assert "kubeconfig missing" in result.output


def test_destroy_threads_force_flag(fake_engine: _FakeEngine) -> None:
    from olf.infra.deployment.engine import DeploymentPhase

    result = runner.invoke(app, ["infra", "destroy", "--phase", "foundation", "--force"])

    assert result.exit_code == 0
    assert fake_engine.destroy_calls == [(DeploymentPhase.FOUNDATION, True)]


def test_destroy_empties_buckets_only_with_the_flag_or_an_answer(fake_engine: _FakeEngine) -> None:
    # No TTY under the runner, so there is no answer to give: a cloud destroy that finds data refuses
    # (test_cloud_teardown).
    runner.invoke(app, ["infra", "destroy", "--phase", "platform"])
    assert fake_engine.confirm_empty is None

    runner.invoke(app, ["infra", "destroy", "--phase", "platform", "--yes"])
    assert fake_engine.confirm_empty is None  # --yes is the onprem namespace confirmation only

    runner.invoke(app, ["infra", "destroy", "--phase", "platform", "--empty-buckets"])
    assert fake_engine.confirm_empty is not None
    assert fake_engine.confirm_empty("This permanently deletes 3 objects in 1 buckets (b). Continue?") is True


def test_destroy_rejects_artifacts_phase(fake_engine: _FakeEngine) -> None:
    result = runner.invoke(app, ["infra", "destroy", "--phase", "artifacts"])

    assert result.exit_code == 1
    assert fake_engine.destroy_calls == []


def test_status_prints_rendered_report(fake_engine: _FakeEngine) -> None:
    result = runner.invoke(app, ["infra", "status"])

    assert result.exit_code == 0
    assert "=== Pods ===" in result.output


def test_forward_delegates_to_engine(fake_engine: _FakeEngine) -> None:
    result = runner.invoke(app, ["infra", "forward"])

    assert result.exit_code == 0
    assert fake_engine.forward_called is True


def test_doctor_json_holds_every_item_and_keeps_progress_off_stdout(fake_engine: _FakeEngine) -> None:
    from olf.common.deployment.inspection import DoctorItem

    fake_engine.doctor_items = (
        DoctorItem("project", True, "/work/acme"),
        DoctorItem("helm", False, "not found on PATH"),
    )

    result = runner.invoke(app, ["infra", "doctor", "--json"])

    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "command": "infra doctor",
        "ok": False,
        "checks": [
            {"id": "project", "status": "pass", "message": "/work/acme", "remedy": None},
            {"id": "helm", "status": "fail", "message": "not found on PATH", "remedy": None},
        ],
    }
    assert "==> provisioning terraform" in result.stderr


def test_doctor_json_exits_0_when_every_item_passes(fake_engine: _FakeEngine) -> None:
    from olf.common.deployment.inspection import DoctorItem

    fake_engine.doctor_items = (DoctorItem("project", True, "/work/acme"),)

    result = runner.invoke(app, ["infra", "doctor", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["ok"] is True


def test_doctor_without_json_prints_the_text_report(fake_engine: _FakeEngine) -> None:
    from olf.common.deployment.inspection import DoctorItem

    fake_engine.doctor_items = (DoctorItem("helm", False, "not found on PATH"),)

    result = runner.invoke(app, ["infra", "doctor"])

    assert result.exit_code == 1
    assert "FAIL helm: not found on PATH" in result.stdout


@pytest.mark.parametrize(
    ("args", "changes", "exit_code", "remedy"),
    [
        ([], False, 0, None),
        ([], True, 0, "Apply with `olf infra deploy` and the same options."),
        (["--detailed-exitcode"], True, 2, "Apply with `olf infra deploy` and the same options."),
        (["--phase", "platform"], True, 0, "Apply with `olf infra deploy --phase platform` and the same options."),
    ],
)
def test_plan_json_reports_pending_changes_with_unchanged_exit_codes(
    fake_engine: _FakeEngine, args: list[str], changes: bool, exit_code: int, remedy: str | None
) -> None:
    fake_engine.plan_changes = changes

    result = runner.invoke(app, ["infra", "plan", "--json", *args])

    assert result.exit_code == exit_code
    document = json.loads(result.stdout)
    assert document["command"] == "infra plan"
    assert document["ok"] is True
    assert document["changes"] is changes
    (check,) = document["checks"]
    assert set(check) == {"id", "status", "message", "remedy"}
    assert check["status"] == ("changes" if changes else "pass")
    assert check["remedy"] == remedy
    assert "Terraform will perform" in result.stderr


def test_plan_names_a_kubernetes_upgrade_in_text_and_as_a_json_check(fake_engine: _FakeEngine) -> None:
    fake_engine.kubernetes_upgrade = "1.31 -> 1.32"

    text = runner.invoke(app, ["infra", "plan"])
    document = json.loads(runner.invoke(app, ["infra", "plan", "--json"]).stdout)

    assert "Kubernetes upgrade: 1.31 -> 1.32" in text.stdout
    upgrade = next(check for check in document["checks"] if check["id"] == "kubernetes-upgrade")
    assert upgrade["message"] == "Kubernetes upgrade: 1.31 -> 1.32"


def test_plan_json_failure_exits_1_with_nothing_on_stdout(fake_engine: _FakeEngine) -> None:
    from olf.common.deployment.errors import DeploymentPreconditionError

    fake_engine.raise_on_plan = DeploymentPreconditionError("foundation state is required")

    result = runner.invoke(app, ["infra", "plan", "--json"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "foundation state is required" in result.stderr


def test_profile_full_and_slim_are_accepted(fake_engine: _FakeEngine) -> None:
    assert runner.invoke(app, ["infra", "deploy", "--profile", "full"]).exit_code == 0
    assert runner.invoke(app, ["infra", "deploy", "--profile", "slim"]).exit_code == 0


def test_deploy_accepts_aws_and_azure_providers(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Exercises the real `_build_context` (no subprocess calls - pure data) for both cloud
    providers, only mocking `_build_engine` to avoid touching real Terraform/AWS/Azure CLIs.
    """
    engine = _FakeEngine()
    monkeypatch.setattr("olf.infra.commands.deployment._build_engine", lambda *a, **k: engine)
    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))

    for provider in ("aws", "azure"):
        result = runner.invoke(app, ["infra", "deploy", "--provider", provider, "--phase", "foundation"])
        assert result.exit_code == 0, result.output


def test_unknown_profile_is_rejected_before_building_an_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "olf.infra.commands.deployment._build_engine",
        lambda *a, **k: pytest.fail("engine should not be built for an invalid profile"),
    )

    result = runner.invoke(app, ["infra", "deploy", "--profile", "bogus"])

    assert result.exit_code == 1


def test_an_invalid_toolchain_mode_surfaces_as_a_clean_cli_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A misspelled OLF_TOOLCHAIN_MODE is a user configuration mistake, not
    a provisioning failure - but Toolkit.default() (built inside every
    lifecycle command's _build_engine) raises it while resolving the
    executable strategy, well before any provider-specific setup runs. It
    must surface the same clean way every other DeploymentError does, not
    as a raw traceback."""
    from olf.common.deployment.errors import ToolchainError

    monkeypatch.setenv("OLF_TOOLCHAIN_MODE", "bogus")

    result = runner.invoke(app, ["infra", "doctor", "--provider", "local"])

    assert result.exit_code != 0
    assert not isinstance(result.exception, ToolchainError)
    assert "OLF_TOOLCHAIN_MODE" in result.output


def _write_profile(root: Path, *, provider: str = "local", stages: str = "    dev:\n      enabled: true\n") -> None:
    (root / "openlakeforge.yaml").write_text(
        "apiVersion: openlakeforge.io/v1beta1\n"
        "kind: DeploymentProfile\n"
        "metadata:\n"
        "  name: acme-data\n"
        "spec:\n"
        f"  provider:\n    type: {provider}\n"
        + ("" if provider == "local" else "    region: eu-west-1\n")
        + "  preset: slim\n  stages:\n"
        + stages
        + ("" if provider == "local" else _EXTERNAL_IDENTITY_YAML)
    )


def test_the_deployment_profile_decides_the_stages(tmp_path: Path) -> None:
    from olf.common.profile import Provider
    from olf.infra.commands._shared import resolve_topology

    _write_profile(tmp_path, stages="    dev:\n      enabled: true\n    prod:\n      enabled: true\n")

    topology = resolve_topology(tmp_path, provider=Provider.LOCAL)

    assert [stage.name.value for stage in topology.stages if stage.enabled] == ["dev", "prod"]


def test_an_explicit_preset_selects_the_deprecated_single_dev_shorthand(tmp_path: Path) -> None:
    from olf.common.profile import Provider
    from olf.infra.commands._shared import resolve_topology

    _write_profile(tmp_path, stages="    dev:\n      enabled: true\n    prod:\n      enabled: true\n")

    topology = resolve_topology(tmp_path, provider=Provider.LOCAL, preset="full")

    assert [stage.name.value for stage in topology.stages if stage.enabled] == ["dev"]
    assert topology.stage(StageName.DEV).capabilities.analytics is True


def test_the_preset_shorthand_keeps_the_profile_region(tmp_path: Path) -> None:
    from olf.infra.commands._shared import resolve_topology

    _write_profile(tmp_path, provider="aws")

    assert resolve_topology(tmp_path, provider=None, preset="slim").region == "eu-west-1"


def test_an_omitted_provider_comes_from_the_profile(tmp_path: Path) -> None:
    from olf.common.profile import Provider
    from olf.infra.commands._shared import resolve_topology

    _write_profile(tmp_path, provider="aws")

    assert resolve_topology(tmp_path, provider=None).provider == Provider.AWS
    assert resolve_topology(tmp_path, provider=Provider.AWS).provider == Provider.AWS


def test_a_provider_that_contradicts_the_profile_fails(tmp_path: Path) -> None:
    _write_profile(tmp_path, provider="aws")

    result = runner.invoke(app, ["infra", "deploy", "--provider", "local", "--project-root", str(tmp_path)])

    assert result.exit_code != 0
    assert "'local'" in result.output
    assert "'aws'" in result.output


def test_no_profile_and_no_provider_keeps_local(tmp_path: Path) -> None:
    from olf.common.profile import Provider
    from olf.infra.commands._shared import resolve_topology

    assert resolve_topology(tmp_path, provider=None).provider == Provider.LOCAL


def test_an_invalid_profile_fails_closed(tmp_path: Path) -> None:
    from olf.common.profile import Provider
    from olf.infra.commands._shared import resolve_topology

    (tmp_path / "openlakeforge.yaml").write_text("apiVersion: openlakeforge.io/v1beta1\nkind: NotAProfile\n")

    with pytest.raises(typer.Exit):
        resolve_topology(tmp_path, provider=Provider.LOCAL)


def test_a_multi_stage_profile_is_accepted_on_the_stage_aware_cloud_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The aws-poc and azure-poc roots became stage-aware, so a
    multi-stage profile no longer needs the single-DEV shorthand."""
    _write_profile(tmp_path, provider="aws", stages="    dev:\n      enabled: true\n    prod:\n      enabled: true\n")
    monkeypatch.setattr("olf.infra.commands.deployment._build_engine", lambda *a, **k: _FakeEngine())

    result = runner.invoke(
        app,
        ["infra", "deploy", "--provider", "aws", "--phase", "foundation", "--project-root", str(tmp_path)],
    )

    assert result.exit_code == 0, result.output


def test_the_single_dev_shorthand_still_works_on_cloud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_profile(tmp_path, provider="aws", stages="    dev:\n      enabled: true\n    prod:\n      enabled: true\n")
    monkeypatch.setattr("olf.infra.commands.deployment._build_engine", lambda *a, **k: _FakeEngine())

    result = runner.invoke(
        app,
        [
            "infra",
            "deploy",
            "--provider",
            "aws",
            "--profile",
            "slim",
            "--phase",
            "foundation",
            "--project-root",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 0, result.output


def test_profile_context_keeps_an_external_checkout_separate_from_the_distribution(
    external_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project built in another checkout is deployed, so the two roots must not collapse.

    A profile outside the distribution is the shape that hid a bug: reading the
    running distribution version through `runtime_layout()` resolved the project
    root and reported the wrong version to the compatibility gate.
    """
    from olf.common.distribution import distribution_version_at
    from olf.infra.commands._shared import deployment_context_for_profile

    monkeypatch.delenv("OPENLAKEFORGE_REPO_ROOT", raising=False)
    monkeypatch.delenv("OLF_DISTRIBUTION_ROOT", raising=False)
    checkout = Path(__file__).resolve().parents[4]

    context = deployment_context_for_profile(str(external_project / "openlakeforge.yaml"))

    assert context.paths.repo_root == external_project
    assert context.paths.distribution_root == checkout
    assert distribution_version_at(context.paths.distribution_root) is not None


@pytest.mark.parametrize(
    ("pinned", "running", "mode", "refused"),
    [
        (None, "0.8.0", "installed", False),
        ("0.8", "0.8.3", "installed", False),
        ("0.8", "0.8.0-beta.1", "installed", False),
        ("0.8.0", "0.8.0", "installed", False),
        ("0.8.0", "0.8.1", "installed", True),
        ("0.8.0", "0.8.0-beta.1", "installed", True),
        ("0.9", "0.8.0", "installed", True),
        ("0.8", "unknown", "source", True),
        ("0.8", "0.8.0", "source", False),
    ],
)
def test_check_platform_version_matches_a_line_or_an_exact_release(
    pinned: str | None, running: str, mode: str, refused: bool
) -> None:
    from olf.infra.commands.deployment import check_platform_version

    if refused:
        with pytest.raises(typer.Exit):
            check_platform_version(pinned, running, mode)
    else:
        check_platform_version(pinned, running, mode)


@pytest.mark.parametrize("command", ["deploy", "plan", "destroy"])
def test_a_platform_version_mismatch_stops_before_the_engine(
    command: str, monkeypatch: pytest.MonkeyPatch, fake_engine: _FakeEngine
) -> None:
    from olf.common.distribution import RuntimeLayout

    topology = SimpleNamespace(platform_version="0.9")
    monkeypatch.setattr(
        "olf.infra.commands.deployment._build_context",
        lambda *a, **k: SimpleNamespace(has_foundation=True, provider=Provider.LOCAL, topology=topology),
    )
    layout = RuntimeLayout(
        mode="installed",
        distribution_root=Path("."),
        project_root=Path("."),
        state_root=Path("."),
        work_root=Path("."),
        cache_root=Path("."),
        catalog_path=Path("."),
        distribution_version="0.8.2",
        payload_sha256=None,
    )
    monkeypatch.setattr("olf.common.distribution.runtime_layout", lambda *a, **k: layout)
    built: list = []
    monkeypatch.setattr("olf.infra.commands.deployment._build_engine", lambda *a, **k: built.append(1))

    result = runner.invoke(app, ["infra", command])

    assert result.exit_code != 0
    assert "'0.9'" in result.output
    assert "0.8.2" in result.output
    assert "operate-your-cluster.md#upgrade" in result.output
    assert built == []


def test_status_json_keeps_progress_off_stdout(fake_engine: _FakeEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    report = fake_engine.status()

    def _status():
        print("Initializing the backend...")
        return report

    monkeypatch.setattr(fake_engine, "status", _status)

    result = runner.invoke(app, ["infra", "status", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == report.as_dict()
