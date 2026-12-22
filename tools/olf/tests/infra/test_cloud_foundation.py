from __future__ import annotations

from pathlib import Path

import pytest
from _cloud_support import FakeCloudBackend, FoundationStateRunner
from _tooling_support import RecordedCall, RecordingRunner

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud import foundation
from olf.infra.deployment.cloud.aws import AwsBackend
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig

_TOOLS = ("terraform", "docker", "kind", "kubectl", "helm", "aws", "az")


def _config(tmp_path: Path) -> CloudDeploymentConfig:
    context = DeploymentContext.aws(repo_root=tmp_path)
    return CloudDeploymentConfig.from_environment({}, context=context)


def _azure_config(tmp_path: Path, *, var_file: Path | None = None) -> CloudDeploymentConfig:
    context = DeploymentContext.azure(repo_root=tmp_path)
    return CloudDeploymentConfig.from_environment({}, context=context, var_file=var_file)


def _toolkit(runner: RecordingRunner) -> Toolkit:
    from olf.common.tooling.docker import Docker
    from olf.common.tooling.helm import Helm
    from olf.common.tooling.kind import Kind
    from olf.common.tooling.kubectl import Kubectl
    from olf.common.tooling.terraform import Terraform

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


def _ok(stdout: str = "") -> CommandResult:
    return CommandResult(argv=(), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)


def _not_found(config: CloudDeploymentConfig) -> str:
    return f'Error from server (NotFound): namespaces "{config.namespace}" not found'


def _fail(stderr: str = "") -> CommandResult:
    return CommandResult(argv=(), returncode=1, stdout="", stderr=stderr, duration_seconds=0.0)


class _ScriptedRunner(RecordingRunner):
    def __init__(self, rules: list[tuple[callable, CommandResult]], default: CommandResult) -> None:
        super().__init__()
        self._rules = rules
        self._default = default

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        for predicate, result in self._rules:
            if predicate(argv):
                return result
        return self._default


def test_foundation_up_calls_preflight_apply_kubeconfig_and_reachability_in_order(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    runner = _ScriptedRunner(
        rules=[(lambda argv: "get-contexts" in argv, _ok("fake-cluster\n"))],
        default=_ok(),
    )
    tools = _toolkit(runner)

    facts = foundation.foundation_up(config, tools, backend, environ={}, env={})

    assert facts.kube_context == "fake-cluster"
    assert backend.calls == [
        "preflight",
        "foundation_tfvars_file",
        "foundation_apply_variables",
        "check_foundation_state",
        "resolve_foundation_facts",
        "update_kubeconfig",
    ]
    assert runner.calls[0].argv[-1] == "init"
    apply_call = next(c for c in runner.calls if c.argv[2:3] == ["apply"])
    assert "-var=cluster_name=fake-cluster" in apply_call.argv
    assert any("get-contexts" in c.argv for c in runner.calls)
    assert any("cluster-info" in c.argv for c in runner.calls)


def test_foundation_up_honors_explicit_var_file_override_for_azure(tmp_path: Path) -> None:
    """Azure's `foundation_tfvars_file` requires the resolved file to exist
    (there is no default sandbox.tfvars written in this test), so this
    proves an explicit `--var-file` bypasses that resolution entirely
    rather than the CLI's own override being silently dropped.
    """
    explicit = tmp_path / "explicit.tfvars"
    explicit.write_text('resource_group = "rg"\n')
    config = _azure_config(tmp_path, var_file=explicit)
    backend = FakeCloudBackend(scope="azure")
    runner = _ScriptedRunner(rules=[(lambda argv: "get-contexts" in argv, _ok("fake-cluster\n"))], default=_ok())
    tools = _toolkit(runner)

    foundation.foundation_up(config, tools, backend, environ={}, env={})

    apply_call = next(c for c in runner.calls if c.argv[2:3] == ["apply"])
    assert f"-var-file={explicit}" in apply_call.argv
    assert "foundation_tfvars_file" not in backend.calls


def test_foundation_down_honors_explicit_var_file_override_for_azure(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.tfvars"
    explicit.write_text('resource_group = "rg"\n')
    config = _azure_config(tmp_path, var_file=explicit)
    backend = FakeCloudBackend(scope="azure", cluster_reachable_result=False)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _fail(_not_found(config))),
        ],
        default=_ok(),
    )
    tools = _toolkit(runner)

    foundation.foundation_down(config, tools, backend, environ={}, env={})

    destroy_call = next(c for c in runner.calls if c.argv[2:3] == ["destroy"])
    assert f"-var-file={explicit}" in destroy_call.argv
    assert "foundation_tfvars_file" not in backend.calls
    # After Terraform: what the cloud keeps once the cluster is gone (OVHcloud's gateway, #1813).
    assert backend.calls[-1] == "after_foundation_destroy"


def test_foundation_up_falls_back_to_backend_resolution_when_no_explicit_var_file(tmp_path: Path) -> None:
    config = _config(tmp_path)
    tfvars = tmp_path / "backend-resolved.tfvars"
    backend = FakeCloudBackend(scope="aws", tfvars_file=tfvars)
    runner = _ScriptedRunner(rules=[(lambda argv: "get-contexts" in argv, _ok("fake-cluster\n"))], default=_ok())
    tools = _toolkit(runner)

    foundation.foundation_up(config, tools, backend, environ={}, env={})

    apply_call = next(c for c in runner.calls if c.argv[2:3] == ["apply"])
    assert f"-var-file={tfvars}" in apply_call.argv
    assert "foundation_tfvars_file" in backend.calls


def test_resolve_foundation_tfvars_file_uses_the_foundation_roots_own_file_when_platform_root_also_has_one(
    tmp_path: Path,
) -> None:
    """The documented AWS setup instructs creating a `sandbox.tfvars` under
    both the foundation and platform Terraform roots. With no explicit
    `--var-file`/`AWS_TFVARS_FILE`, `config.terraform.var_file` auto-
    discovers the *platform* root's file (used for the platform apply) -
    that must never leak into the foundation apply, which needs its own
    root's file (mandatory tags, foundation-only settings like
    `public_access_cidrs`/`kubernetes_version`).
    """
    context = DeploymentContext.aws(repo_root=tmp_path)
    platform_tfvars = context.paths.platform_terraform_dir / "sandbox.tfvars"
    platform_tfvars.parent.mkdir(parents=True, exist_ok=True)
    platform_tfvars.write_text('project_code_image_tag = "platform"\n')
    foundation_tfvars = context.paths.foundation_terraform_dir / "sandbox.tfvars"
    foundation_tfvars.parent.mkdir(parents=True, exist_ok=True)
    foundation_tfvars.write_text('kubernetes_version = "1.30"\n')
    config = CloudDeploymentConfig.from_environment({}, context=context)
    assert config.terraform.var_file == platform_tfvars, "test setup: platform auto-discovery must have kicked in"

    resolved = foundation._resolve_foundation_tfvars_file(
        config, AwsBackend(), {}, context.paths.foundation_terraform_dir
    )

    assert resolved == foundation_tfvars


def test_foundation_up_includes_tfvars_file_when_backend_resolves_one(tmp_path: Path) -> None:
    config = _config(tmp_path)
    tfvars = tmp_path / "sandbox.tfvars"
    backend = FakeCloudBackend(scope="aws", tfvars_file=tfvars)
    runner = _ScriptedRunner(rules=[(lambda argv: "get-contexts" in argv, _ok("fake-cluster\n"))], default=_ok())
    tools = _toolkit(runner)

    foundation.foundation_up(config, tools, backend, environ={}, env={})

    apply_call = next(c for c in runner.calls if c.argv[2:3] == ["apply"])
    assert f"-var-file={tfvars}" in apply_call.argv


def test_foundation_down_is_idempotent_when_no_state_exists(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    runner = _ScriptedRunner(rules=[(lambda argv: "state" in argv, _fail("No state file was found!"))], default=_ok())
    tools = _toolkit(runner)

    foundation.foundation_down(config, tools, backend, environ={}, env={})

    assert not any(c.argv[2:3] == ["destroy"] for c in runner.calls)
    assert "resolve_foundation_facts" not in backend.calls
    assert "preflight" not in backend.calls


def test_foundation_down_does_not_require_cloud_login_when_no_state_exists(tmp_path: Path) -> None:
    """A cleanup run against an already-clean checkout (or one whose creation
    failed before writing state) must reach the no-state no-op even with
    expired/missing cloud credentials - the removed teardown scripts never
    required a login just to discover there's nothing to tear down.
    """
    config = _config(tmp_path)

    class _RaisingPreflightBackend(FakeCloudBackend):
        def preflight(self, tools, *, env):
            self.calls.append("preflight")
            raise DeploymentPreconditionError("not authenticated")

    backend = _RaisingPreflightBackend(scope="aws")
    runner = _ScriptedRunner(rules=[(lambda argv: "state" in argv, _fail("No state file was found!"))], default=_ok())
    tools = _toolkit(runner)

    foundation.foundation_down(config, tools, backend, environ={}, env={})

    assert "preflight" not in backend.calls


def test_foundation_down_calls_preflight_after_confirming_state_exists(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=False)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _fail(_not_found(config))),
        ],
        default=_ok(),
    )
    tools = _toolkit(runner)

    foundation.foundation_down(config, tools, backend, environ={}, env={})

    assert backend.calls[0] == "preflight"
    assert backend.calls.index("preflight") < backend.calls.index("foundation_tfvars_file")


def test_foundation_down_refuses_when_namespace_still_present(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=True)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _ok()),
        ],
        default=_ok(),
    )
    tools = _toolkit(runner)

    with pytest.raises(DeploymentPreconditionError, match="still exists"):
        foundation.foundation_down(config, tools, backend, environ={}, env={})


def test_foundation_down_force_overrides_namespace_check(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=True)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _ok()),
        ],
        default=_ok(),
    )
    tools = _toolkit(runner)

    foundation.foundation_down(config, tools, backend, environ={}, env={}, force=True)

    assert any(c.argv[2:3] == ["destroy"] for c in runner.calls if c.argv and c.argv[0] == "terraform")


def test_foundation_down_guard_read_keeps_the_default_request_timeout(tmp_path: Path) -> None:
    """The guard fails closed, so a timeout blocks the destroy and the read can safely be bounded."""
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=True)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _fail("error: timed out waiting for the condition")),
        ],
        default=_ok(),
    )

    with pytest.raises(DeploymentPreconditionError, match="could not confirm"):
        foundation.foundation_down(config, _toolkit(runner), backend, environ={}, env={})

    reads = [c.argv for c in runner.calls if c.argv and "namespace" in c.argv and "get" in c.argv]
    assert reads
    assert all("--request-timeout=60s" in argv for argv in reads)


@pytest.mark.parametrize(
    "stderr",
    [
        "error: timed out waiting for the condition",
        "Unable to connect to the server: dial tcp 10.0.0.1:443: i/o timeout",
        "The connection to the server was refused - did you specify the right host or port?",
        'Error from server (Forbidden): namespaces "olf" is forbidden: User "x" cannot get resource',
        "error: You must be logged in to the server (Unauthorized)",
        "Unable to connect to the server: getting credentials: exec: executable kubelogin not found",
        'Error from server (NotFound): namespaces "other" not found',
        'Error from server (NotFound): pods "olf" not found',
        "",
    ],
)
def test_foundation_down_fails_closed_when_the_namespace_read_fails_for_any_other_reason(
    tmp_path: Path, stderr: str
) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=True)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _fail(stderr)),
        ],
        default=_ok(),
    )

    with pytest.raises(DeploymentPreconditionError, match="could not confirm.*--force"):
        foundation.foundation_down(config, _toolkit(runner), backend, environ={}, env={})

    assert not any(c.argv[2:3] == ["destroy"] for c in runner.calls if c.argv and c.argv[0] == "terraform")


def test_foundation_down_force_skips_the_namespace_read_even_when_it_would_fail(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=True)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _fail("i/o timeout")),
        ],
        default=_ok(),
    )

    foundation.foundation_down(config, _toolkit(runner), backend, environ={}, env={}, force=True)

    assert not any(c.argv and "namespace" in c.argv and "get" in c.argv for c in runner.calls)
    assert any(c.argv[2:3] == ["destroy"] for c in runner.calls if c.argv and c.argv[0] == "terraform")


def test_foundation_down_skips_kubeconfig_refresh_but_still_checks_namespace_when_cluster_unreachable(
    tmp_path: Path,
) -> None:
    """`update_kubeconfig` is skipped when the cloud probe says the cluster
    is unreachable, but the namespace safety check still runs independently
    (against whatever kubeconfig already exists) - it only waives the guard
    when kubectl itself cannot reach the namespace, matching the removed
    teardown scripts.
    """
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=False)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _fail(_not_found(config))),
        ],
        default=_ok(),
    )
    tools = _toolkit(runner)

    foundation.foundation_down(config, tools, backend, environ={}, env={})

    assert "update_kubeconfig" not in backend.calls
    assert any(c.argv and "namespace" in c.argv and "get" in c.argv for c in runner.calls)
    assert any(c.argv[2:3] == ["destroy"] for c in runner.calls if c.argv and c.argv[0] == "terraform")


def test_foundation_down_refuses_when_cloud_probe_fails_but_namespace_is_still_reachable(
    tmp_path: Path,
) -> None:
    """P1: a failed/transient `eks describe-cluster`/`aks show` probe must
    not silently waive the namespace safety check - if kubectl (using
    whatever kubeconfig already exists) can still reach the namespace, the
    guard must fire exactly as if the probe had succeeded.
    """
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=False)
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: "state" in argv, _ok()),
            (lambda argv: "namespace" in argv and "get" in argv, _ok()),
        ],
        default=_ok(),
    )
    tools = _toolkit(runner)

    with pytest.raises(DeploymentPreconditionError, match="still exists"):
        foundation.foundation_down(config, tools, backend, environ={}, env={})

    assert "update_kubeconfig" not in backend.calls
    assert not any(c.argv[2:3] == ["destroy"] for c in runner.calls if c.argv and c.argv[0] == "terraform")


def test_require_foundation_facts_raises_when_state_file_missing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    tools = _toolkit(RecordingRunner())

    with pytest.raises(DeploymentPreconditionError, match="foundation Terraform state is missing"):
        foundation.require_foundation_facts(config, tools, backend, env={})


def test_require_foundation_facts_raises_when_context_unreachable(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    backend = FakeCloudBackend(scope="aws")
    runner = _ScriptedRunner(rules=[(lambda argv: "get-contexts" in argv, _ok(""))], default=_ok())
    tools = _toolkit(runner)

    with pytest.raises(DeploymentPreconditionError, match="is not reachable"):
        foundation.require_foundation_facts(config, tools, backend, env={})


def test_require_foundation_facts_returns_facts_when_reachable(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    facts = FoundationFacts(
        cluster_name="eks-openlakeforge-poc",
        kube_context="eks-openlakeforge-poc",
        project_code_repository="123.dkr.ecr.eu-west-1.amazonaws.com/project-code",
        aws_region="eu-west-1",
    )
    backend = FakeCloudBackend(scope="aws", facts=facts)
    runner = _ScriptedRunner(
        rules=[(lambda argv: "get-contexts" in argv, _ok("eks-openlakeforge-poc\n"))], default=_ok()
    )
    tools = _toolkit(runner)

    result = foundation.require_foundation_facts(config, tools, backend, env={})

    assert result == facts


def test_require_foundation_facts_refreshes_kubeconfig_before_reachability_check(tmp_path: Path) -> None:
    """A missing/stale local kubeconfig (fresh checkout, or a granular phase run in a
    separate process from `foundation_up`) must not fail here - the removed shell paths
    always ran `aws eks update-kubeconfig`/`az aks get-credentials` before `kubectl
    cluster-info`.
    """
    config = _config(tmp_path)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    backend = FakeCloudBackend(scope="aws")
    runner = _ScriptedRunner(rules=[(lambda argv: "get-contexts" in argv, _ok("fake-cluster\n"))], default=_ok())
    tools = _toolkit(runner)

    foundation.require_foundation_facts(config, tools, backend, env={})

    assert backend.calls == ["resolve_foundation_facts", "update_kubeconfig"]


class _FailingApplyRunner(_ScriptedRunner):
    """The first `terraform apply` fails the way the OVHcloud provider does while a cluster installs."""

    def run(self, command, **kwargs):  # type: ignore[override]
        result = super().run(command, **kwargs)
        argv = self.calls[-1].argv
        if argv[2:3] == ["apply"] and sum(1 for c in self.calls if c.argv[2:3] == ["apply"]) == 1:
            raise CommandExecutionError(tuple(argv), 1, stdout="", stderr="timeout while waiting kube to be READY")
        return result


def _applies(runner: RecordingRunner) -> int:
    return sum(1 for c in runner.calls if c.argv[2:3] == ["apply"])


def test_a_failed_apply_that_left_an_adoptable_cluster_is_applied_again(tmp_path: Path) -> None:
    backend = FakeCloudBackend(scope="aws", adopt_results=[False, True])
    runner = _FailingApplyRunner(rules=[(lambda argv: "get-contexts" in argv, _ok("fake-cluster\n"))], default=_ok())

    foundation.foundation_up(_config(tmp_path), _toolkit(runner), backend, environ={}, env={})

    assert _applies(runner) == 2


def test_a_failed_apply_with_nothing_to_adopt_raises_the_original_error_after_one_apply(tmp_path: Path) -> None:
    backend = FakeCloudBackend(scope="aws", adopt_results=[False, False])
    runner = _FailingApplyRunner(rules=[], default=_ok())

    with pytest.raises(CommandExecutionError, match="timeout while waiting"):
        foundation.foundation_up(_config(tmp_path), _toolkit(runner), backend, environ={}, env={})

    assert _applies(runner) == 1


def _verbs(runner: RecordingRunner) -> list[str]:
    return [c.argv[2] for c in runner.calls if c.argv[0] == "terraform"]


def _refreshes(runner: RecordingRunner) -> list[RecordedCall]:
    return [c for c in runner.calls if c.argv[2:3] == ["apply"] and "-refresh-only" in c.argv]


def test_foundation_down_refreshes_the_outputs_a_partial_destroy_dropped_before_reading_the_facts(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=False)
    runner = FoundationStateRunner(["fake_cluster.this", "fake_pool.this"], namespace_error=_not_found(config))

    foundation.foundation_down(config, _toolkit(runner), backend, environ={}, env={})

    (refresh,) = _refreshes(runner)
    assert "-auto-approve" in refresh.argv
    assert "-var=cluster_name=fake-cluster" in refresh.argv
    # The refresh runs with the destroy variables, never the apply ones that demand a project image.
    assert "foundation_apply_variables" not in backend.calls
    # Terraform outputs are read only after the refresh restored them, and the namespace guard still ran.
    assert _verbs(runner).index("apply") < _verbs(runner).index("destroy")
    assert backend.calls.index("foundation_destroy_variables") < backend.calls.index("resolve_foundation_facts")
    assert any("namespace" in c.argv for c in runner.calls)
    assert backend.calls[-1] == "after_foundation_destroy"


def test_foundation_down_runs_no_refresh_when_the_outputs_are_present(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=False)
    runner = FoundationStateRunner(["fake_cluster.this"], outputs_present=True, namespace_error=_not_found(config))

    foundation.foundation_down(config, _toolkit(runner), backend, environ={}, env={})

    assert _refreshes(runner) == []
    assert not any(c.argv[2:3] == ["apply"] for c in runner.calls)
    assert _verbs(runner).count("destroy") == 1


def test_foundation_down_still_refuses_a_live_namespace_after_the_refresh(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws", cluster_reachable_result=True)
    runner = FoundationStateRunner(["fake_cluster.this"])

    with pytest.raises(DeploymentPreconditionError, match="still exists"):
        foundation.foundation_down(config, _toolkit(runner), backend, environ={}, env={})

    assert len(_refreshes(runner)) == 1
    assert "destroy" not in _verbs(runner)


def test_foundation_down_destroys_what_is_left_when_the_cluster_already_left_the_state(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    runner = FoundationStateRunner(["fake_network.this"])

    foundation.foundation_down(config, _toolkit(runner), backend, environ={}, env={})

    assert _refreshes(runner) == []
    assert "destroy" in _verbs(runner)
    # No cluster, so nothing to probe and no namespace to check.
    assert "resolve_foundation_facts" not in backend.calls
    assert not any("namespace" in c.argv for c in runner.calls)
    assert backend.calls[0] == "preflight"
    assert backend.calls[-1] == "after_foundation_destroy"


def test_foundation_down_stops_when_the_state_read_fails_instead_of_skipping_the_namespace_guard(
    tmp_path: Path,
) -> None:
    backend = FakeCloudBackend(scope="aws")
    runner = _ScriptedRunner(
        rules=[
            (lambda argv: argv[2:4] == ["state", "show"], _fail("Error: Failed to load state: i/o timeout")),
            (lambda argv: argv[2:4] == ["state", "list"], _ok("fake_cluster.this")),
        ],
        default=_ok(),
    )

    with pytest.raises(CommandExecutionError):
        foundation.foundation_down(_config(tmp_path), _toolkit(runner), backend, environ={}, env={})

    assert "destroy" not in _verbs(runner)


def test_foundation_down_destroys_what_is_left_when_the_refresh_drops_the_cluster(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = FakeCloudBackend(scope="aws")
    runner = FoundationStateRunner(["fake_cluster.this", "fake_network.this"], refresh_drops=["fake_cluster.this"])

    foundation.foundation_down(config, _toolkit(runner), backend, environ={}, env={})

    assert len(_refreshes(runner)) == 1
    assert "destroy" in _verbs(runner)
    assert "resolve_foundation_facts" not in backend.calls
    assert backend.calls[-1] == "after_foundation_destroy"


def test_foundation_down_is_a_no_op_for_an_empty_state_and_for_data_sources_only(tmp_path: Path) -> None:
    for resources in ([], ["data.fake_zone.this"]):
        backend = FakeCloudBackend(scope="aws")
        runner = FoundationStateRunner(resources)

        foundation.foundation_down(_config(tmp_path), _toolkit(runner), backend, environ={}, env={})

        assert "destroy" not in _verbs(runner)
        assert _refreshes(runner) == []
        assert backend.calls == []


def test_restore_foundation_outputs_reports_whether_the_cluster_is_in_the_state(tmp_path: Path) -> None:
    backend = FakeCloudBackend(scope="aws")

    for resources, expected in ((["fake_cluster.this"], True), (["fake_network.this"], False), ([], False)):
        runner = FoundationStateRunner(resources, outputs_present=True)
        restored = foundation.restore_foundation_outputs(
            _config(tmp_path), _toolkit(runner), backend, environ={}, env={}
        )
        assert restored is expected
        assert _refreshes(runner) == []
