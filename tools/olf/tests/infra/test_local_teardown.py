from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from _tooling_support import RecordedCall, RecordingRunner, _fail, _ok, _toolkit

from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError, ExecutableNotFoundError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.profile import Preset, Provider, StateStore, legacy_single_stage_topology
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.local import teardown
from olf.infra.deployment.local.platform import init_platform
from olf.infra.deployment.local.reachability import unreachable_context_message


def _config(tmp_path: Path, *, profile: Profile = Profile.FULL) -> LocalDeploymentConfig:
    context = DeploymentContext.local(repo_root=tmp_path, profile=profile)
    config = LocalDeploymentConfig.from_environment({}, context=context)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    return config


def test_platform_down_raises_when_context_unreachable(tmp_path: Path) -> None:
    config = _config(tmp_path)
    tools = _toolkit(_UnreachableRunner(live_port=43175))

    with pytest.raises(DeploymentPreconditionError, match="not reachable"):
        teardown.platform_down(config, tools, env={})


def _kubeconfig(port: int, *, cluster: str = "openlakeforge-local") -> str:
    name = f"kind-{cluster}"
    return (
        "apiVersion: v1\nkind: Config\n"
        f"clusters:\n- name: {name}\n  cluster:\n    server: https://127.0.0.1:{port}\n"
        f"contexts:\n- name: {name}\n  context:\n    cluster: {name}\n    user: {name}\n"
        f"current-context: {name}\n"
    )


class _UnreachableRunner(RecordingRunner):
    """kubectl cannot reach the context; kind reports the cluster on `live_port`, or none."""

    def __init__(self, live_port: int | None, *, cluster: str = "openlakeforge-local") -> None:
        super().__init__()
        self._live_port = live_port
        self._cluster = cluster

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if argv[:3] == ["kind", "get", "clusters"]:
            return _ok("" if self._live_port is None else f"{self._cluster}\n")
        if argv[:3] == ["kind", "get", "kubeconfig"]:
            if self._live_port is None:
                return _fail()
            return _ok(_kubeconfig(self._live_port, cluster=self._cluster))
        return _fail()


def _unreachable_message(config: LocalDeploymentConfig, runner: RecordingRunner) -> str:
    with pytest.raises(DeploymentPreconditionError) as raised:
        teardown.platform_down(config, _toolkit(runner), env={})
    return str(raised.value)


def test_unreachable_context_names_the_kubeconfig_and_state_root_it_read(tmp_path: Path) -> None:
    config = _config(tmp_path)

    message = _unreachable_message(config, _UnreachableRunner(live_port=43175))

    assert str(config.paths.kubeconfig_path) in message
    assert str(tmp_path / ".tmp") in message
    assert str(config.paths.foundation_state_path) in message


def test_source_teardown_points_at_the_installed_state_that_owns_the_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported case: deployed with the installed olf, torn down from the
    source tree, whose `.tmp` kubeconfig was left by an earlier deployment."""
    home = tmp_path / "olf-home"
    monkeypatch.setenv("OLF_HOME", str(home))
    installed_kubeconfig = home / "state" / "local" / "kubeconfig.yaml"
    installed_kubeconfig.parent.mkdir(parents=True)
    installed_kubeconfig.write_text(_kubeconfig(43175))
    config = _config(tmp_path / "repo")
    config.paths.kubeconfig_path.parent.mkdir(parents=True)
    config.paths.kubeconfig_path.write_text(_kubeconfig(34243))

    message = _unreachable_message(config, _UnreachableRunner(live_port=43175))

    assert "running at https://127.0.0.1:43175" in message
    assert "points at https://127.0.0.1:34243" in message
    assert "another deployment of 'openlakeforge-local'" in message
    assert f"installed olf kubeconfig {installed_kubeconfig} matches the running cluster" in message


def test_installed_teardown_points_at_the_source_tree_state_that_owns_the_cluster(tmp_path: Path) -> None:
    project = tmp_path / "project"
    context = DeploymentContext.local(repo_root=project, state_root=tmp_path / "olf-home" / "state")
    config = LocalDeploymentConfig.from_environment({}, context=context)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    source_kubeconfig = project / ".tmp" / "kubeconfigs" / "local.yaml"
    source_kubeconfig.parent.mkdir(parents=True)
    source_kubeconfig.write_text(_kubeconfig(34243))

    message = _unreachable_message(config, _UnreachableRunner(live_port=34243))

    assert f"installed olf state root {tmp_path / 'olf-home' / 'state' / 'local'}" in message
    assert "has no server for that context" in message
    assert f"source-tree olf kubeconfig {source_kubeconfig} matches the running cluster" in message
    assert "uv run --project tools/olf --locked olf infra destroy" in message


def _installed_config(
    project: Path, state_root: Path, *, cluster_name: str = "openlakeforge-local"
) -> LocalDeploymentConfig:
    context = DeploymentContext.local(repo_root=project, state_root=state_root, cluster_name=cluster_name)
    config = LocalDeploymentConfig.from_environment({}, context=context)
    config.paths.foundation_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.foundation_state_path.write_text("{}")
    return config


def test_installed_teardown_outside_the_checkout_hints_at_a_source_tree_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1343: the installed olf runs from a project directory that is not the
    source checkout, so it cannot find the checkout's kubeconfig."""
    checkout_kubeconfig = tmp_path / "checkout" / ".tmp" / "kubeconfigs" / "local.yaml"
    checkout_kubeconfig.parent.mkdir(parents=True)
    checkout_kubeconfig.write_text(_kubeconfig(34243))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    config = _installed_config(project, tmp_path / "olf-home" / "state")

    message = _unreachable_message(config, _UnreachableRunner(live_port=34243))

    assert "matches the running cluster" not in message
    assert "If it was deployed from a source checkout" in message
    assert "uv run --project tools/olf --locked olf infra destroy from that checkout's root" in message
    assert "olf infra destroy --project-root <checkout>" in message


@pytest.mark.parametrize(
    ("cluster", "flag"), [("openlakeforge-local", ""), ("foo", " --cluster-name foo")], ids=["default", "custom"]
)
def test_the_installed_deploy_hint_checks_with_the_platform_phase_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cluster: str, flag: str
) -> None:
    """A bare `olf infra deploy` runs every phase and applies the foundation before it reaches this check, so the
    hint that offers a check must limit the deploy to the platform phase. #1659: both commands keep the run's
    non-default cluster name, or they would act on the default cluster."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    config = _installed_config(project, tmp_path / "olf-home" / "state", cluster_name=cluster)

    message = unreachable_context_message(
        config, _toolkit(_UnreachableRunner(live_port=34243, cluster=cluster)), action="deploy", env={}
    )

    assert f"uv run --project tools/olf --locked olf infra deploy{flag} from that checkout's root" in message
    assert f"olf infra deploy --phase platform{flag} --project-root <checkout>" in message


def test_installed_hint_at_the_source_tree_state_keeps_a_non_default_cluster_name(tmp_path: Path) -> None:
    """#1659: a run given `--cluster-name foo` must not be told to rerun against the default cluster."""
    project = tmp_path / "project"
    source_kubeconfig = project / ".tmp" / "kubeconfigs" / "local.yaml"
    source_kubeconfig.parent.mkdir(parents=True)
    source_kubeconfig.write_text(_kubeconfig(34243, cluster="foo"))
    config = _installed_config(project, tmp_path / "olf-home" / "state", cluster_name="foo")

    message = _unreachable_message(config, _UnreachableRunner(live_port=34243, cluster="foo"))

    assert f"source-tree olf kubeconfig {source_kubeconfig} matches the running cluster" in message
    assert (
        "uv run --project tools/olf --locked olf infra destroy --cluster-name foo (from the repository root)" in message
    )


def test_installed_teardown_omits_the_hint_when_it_found_the_source_tree_kubeconfig(tmp_path: Path) -> None:
    project = tmp_path / "project"
    source_kubeconfig = project / ".tmp" / "kubeconfigs" / "local.yaml"
    source_kubeconfig.parent.mkdir(parents=True)
    source_kubeconfig.write_text(_kubeconfig(34243))
    config = _installed_config(project, tmp_path / "olf-home" / "state")

    message = _unreachable_message(config, _UnreachableRunner(live_port=34243))

    assert f"source-tree olf kubeconfig {source_kubeconfig} matches the running cluster" in message
    assert "If it was deployed from a source checkout" not in message


def test_unreachable_context_does_not_point_at_another_root_that_does_not_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "olf-home"
    monkeypatch.setenv("OLF_HOME", str(home))
    installed_kubeconfig = home / "state" / "local" / "kubeconfig.yaml"
    installed_kubeconfig.parent.mkdir(parents=True)
    installed_kubeconfig.write_text(_kubeconfig(40000))
    config = _config(tmp_path / "repo")

    message = _unreachable_message(config, _UnreachableRunner(live_port=43175))

    assert "another deployment" in message
    assert str(installed_kubeconfig) not in message


def test_platform_down_raises_when_foundation_state_missing(tmp_path: Path) -> None:
    context = DeploymentContext.local(repo_root=tmp_path)
    config = LocalDeploymentConfig.from_environment({}, context=context)
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)

    with pytest.raises(DeploymentPreconditionError, match="foundation Terraform state is missing"):
        teardown.platform_down(config, tools, env={})


class _TeardownScriptedRunner(RecordingRunner):
    def __init__(self, *, helm_releases_present: set[str] | None = None) -> None:
        super().__init__()
        self._present = helm_releases_present or set()

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if argv[0] == "helm" and "status" in argv:
            release = argv[-3]
            return _ok() if release in self._present else _fail()
        return _ok()


def test_platform_down_orders_superset_job_delete_before_destroy_and_namespace_delete_last(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _TeardownScriptedRunner()
    tools = _toolkit(runner)

    teardown.platform_down(config, tools, env={})

    kinds = []
    for call in runner.calls:
        if "superset-init-db" in call.argv:
            kinds.append("superset-job-delete")
        elif call.argv[0] == "terraform" and "destroy" in call.argv:
            kinds.append("terraform-destroy")
        elif "namespace" in call.argv and "delete" in call.argv:
            kinds.append("namespace-delete")
    # One Superset job per enabled stage, then destroy, then every namespace
    # this deployment owns: the shared one plus one per stage.
    assert kinds == [
        "superset-job-delete",
        "terraform-destroy",
        "namespace-delete",
        "namespace-delete",
        "namespace-delete",
    ]


def test_platform_down_repairs_a_null_identity_before_the_destroy(tmp_path: Path) -> None:
    """A create that timed out stores a null identity, and a destroy refreshes the state like an apply does."""
    config = _config(tmp_path)
    null = {"api_version": None, "kind": None, "name": None, "namespace": None}
    resource = {"mode": "managed", "type": "kubernetes_deployment_v1", "name": "portal"}
    config.paths.platform_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.platform_state_path.write_text(
        json.dumps({"serial": 1, "resources": [{**resource, "instances": [{"identity": null, "attributes": {}}]}]})
    )
    seen: list[dict] = []

    class _DestroyRunner(_TeardownScriptedRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            result = super().run(command, **kwargs)
            if self.calls[-1].argv[0] == "terraform" and "destroy" in self.calls[-1].argv:
                seen.append(json.loads(config.paths.platform_state_path.read_text()))
            return result

    teardown.platform_down(config, _toolkit(_DestroyRunner()), env={})

    assert seen[0] == {"serial": 2, "resources": [{**resource, "instances": [{"attributes": {}}]}]}


def test_platform_down_destroy_uses_the_topology_var_subset(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _TeardownScriptedRunner()
    tools = _toolkit(runner)

    teardown.platform_down(config, tools, env={})

    destroy_call = next(c for c in runner.calls if c.argv[0] == "terraform" and "destroy" in c.argv)
    assert "-var=shared_namespace=olf-system" in destroy_call.argv
    assert not any("project_code_image" in arg for arg in destroy_call.argv)
    assert not any("trino_chart_package_path" in arg for arg in destroy_call.argv)


def test_cleanup_legacy_helm_releases_only_uninstalls_present_releases(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _TeardownScriptedRunner(helm_releases_present={"trino", "garage"})
    tools = _toolkit(runner)

    removed = teardown.cleanup_legacy_helm_releases(config, tools, env={})

    assert removed == ["trino", "garage"]
    uninstall_releases = [c.argv[c.argv.index("uninstall") + 1] for c in runner.calls if "uninstall" in c.argv]
    assert uninstall_releases == ["trino", "garage"]


def test_cleanup_legacy_helm_releases_skips_when_helm_missing(tmp_path: Path) -> None:
    config = _config(tmp_path)

    class MissingHelmRunner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            raise ExecutableNotFoundError("helm")

    resolver = PathExecutableResolver(overrides={"terraform": Path("terraform"), "kubectl": Path("kubectl")})
    from olf.common.tooling.docker import Docker
    from olf.common.tooling.helm import Helm
    from olf.common.tooling.kind import Kind
    from olf.common.tooling.kubectl import Kubectl
    from olf.common.tooling.terraform import Terraform

    runner = MissingHelmRunner()
    tools = Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )

    removed = teardown.cleanup_legacy_helm_releases(config, tools, env={})

    assert removed == []


def test_platform_down_deletes_every_namespace_the_deployment_owns(tmp_path: Path) -> None:
    """Teardown that only removed the selected stage's namespace would leave
    the shared services and every other stage behind."""
    config = _config(tmp_path)
    runner = _TeardownScriptedRunner()
    tools = _toolkit(runner)

    teardown.platform_down(config, tools, env={})

    deleted = [
        call.argv[call.argv.index("namespace") + 1]
        for call in runner.calls
        if "namespace" in call.argv and "delete" in call.argv
    ]
    assert deleted == ["olf-system", "olf-log-collector", "olf-dev"]


def test_platform_down_restores_the_stock_corefile(tmp_path: Path) -> None:
    """The in-cluster resolution module owns the Corefile key and deletes it on
    destroy; the foundation outlives a platform-only teardown and needs DNS."""
    runner = _TeardownScriptedRunner()

    teardown.platform_down(_config(tmp_path), _toolkit(runner), env={})

    patches = [c.argv for c in runner.calls if "patch" in c.argv]
    assert len(patches) == 1 and "coredns" in patches[0] and "rewrite" not in patches[0][-1]


def test_platform_down_restores_the_corefile_when_destroy_fails_partway(tmp_path: Path) -> None:
    class _DestroyFails(_TeardownScriptedRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            result = super().run(command, **kwargs)
            if self.calls[-1].argv[0] == "terraform" and "destroy" in self.calls[-1].argv:
                raise RuntimeError("destroy failed")
            return result

    runner = _DestroyFails()

    with pytest.raises(RuntimeError, match="destroy failed"):
        teardown.platform_down(_config(tmp_path), _toolkit(runner), env={})

    assert any("patch" in c.argv and "coredns" in c.argv for c in runner.calls)


def test_platform_down_also_removes_a_stage_the_profile_no_longer_enables(tmp_path: Path) -> None:
    """Drift recovery tears down what is in the cluster, not only what the
    current topology names: a stage deployed and since disabled has no state
    left to destroy it, so it would survive a reset that reports success."""
    config = _config(tmp_path)

    class _Runner(_TeardownScriptedRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            if "get" in argv and "namespace" in argv and "-l" in argv:
                self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
                return CommandResult(
                    argv=(), returncode=0, stdout="olf-system\nolf-dev\nolf-prod\n", stderr="", duration_seconds=0.0
                )
            return super().run(command, **kwargs)

    runner = _Runner()
    teardown.platform_down(config, _toolkit(runner), env={})

    deleted = [
        call.argv[call.argv.index("namespace") + 1]
        for call in runner.calls
        if "namespace" in call.argv and "delete" in call.argv
    ]
    assert deleted == ["olf-system", "olf-log-collector", "olf-dev", "olf-prod"]


def test_platform_down_fails_closed_when_namespace_discovery_errors(tmp_path: Path) -> None:
    """A label query that matches nothing succeeds and returns no names, so a
    failure is a real one. Reading it as "none found" would quietly reduce
    teardown to the current topology and then report success -- the outcome
    the discovery exists to prevent."""
    config = _config(tmp_path)

    class _Runner(_TeardownScriptedRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
            if "get" in argv and "namespace" in argv and "-l" in argv:
                self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
                return CommandResult(
                    argv=(),
                    returncode=1,
                    stdout="",
                    stderr='namespaces is forbidden: User cannot list resource "namespaces"',
                    duration_seconds=0.0,
                )
            return super().run(command, **kwargs)

    runner = _Runner()

    with pytest.raises(DeploymentPreconditionError, match="cannot list resource"):
        teardown.platform_down(config, _toolkit(runner), env={})


def test_namespace_discovery_asks_kubectl_for_a_newline_separated_list(tmp_path: Path) -> None:
    """kubectl's jsonpath takes the escape as two characters. A real newline
    in the expression makes it an unterminated quoted string, and every caller
    of this then fails closed on a query that never ran."""
    config = _config(tmp_path)
    runner = _TeardownScriptedRunner()

    teardown.managed_namespaces(config, _toolkit(runner), env={})

    call = next(c for c in runner.calls if "namespace" in c.argv and "-l" in c.argv)
    expression = call.argv[call.argv.index("-o") + 1]
    assert expression == 'jsonpath={range .items[*]}{.metadata.name}{"\\n"}{end}'
    assert "\n" not in expression


def test_platform_down_clears_state_of_a_cluster_deleted_outside_olf(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.paths.platform_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.platform_state_path.write_text("{}")
    runner = _UnreachableRunner(live_port=None)

    teardown.platform_down(config, _toolkit(runner), env={})

    assert not config.paths.foundation_state_path.exists()
    assert not config.paths.platform_state_path.exists()
    assert not any(call.argv[0] == "terraform" for call in runner.calls)


def test_platform_down_keeps_state_when_the_cluster_runs_but_the_kubeconfig_is_another_deployments(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)

    with pytest.raises(DeploymentPreconditionError, match="belongs to another deployment"):
        teardown.platform_down(config, _toolkit(_UnreachableRunner(live_port=43175)), env={})

    assert config.paths.foundation_state_path.exists()


def test_platform_down_keeps_state_when_kind_cannot_list_clusters(tmp_path: Path) -> None:
    config = _config(tmp_path)

    class _KindDown(_UnreachableRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = [str(part) for part in (command.argv if hasattr(command, "argv") else command)]
            if argv[:3] == ["kind", "get", "clusters"]:
                raise CommandExecutionError(argv, 1, stderr="Cannot connect to the Docker daemon")
            return super().run(command, **kwargs)

    with pytest.raises(CommandExecutionError):
        teardown.platform_down(config, _toolkit(_KindDown(live_port=None)), env={})

    assert config.paths.foundation_state_path.exists()


class _OnpremRunner(_TeardownScriptedRunner):
    """A customer cluster holding `olf-system` and `olf-dev` (only the labelled ones are olf's) and `customer-app`."""

    def __init__(self, *, reachable: bool = True, labelled: str = "olf-system\n", state_secret: bool = True) -> None:
        super().__init__()
        self.reachable = reachable
        self.labelled = labelled
        self.state_secret = state_secret

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
        if "cluster-info" in argv and not self.reachable:
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            return _fail()
        if "get" in argv and "secret" in argv:
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            if self.state_secret:
                return _ok()
            return CommandResult(argv=(), returncode=1, stdout="", stderr="NotFound", duration_seconds=0.0)
        if "get" in argv and "namespace" in argv:
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            if "-l" in argv:
                return _ok(self.labelled)
            if {"olf-system", "olf-dev", "customer-app", "olf-state"} & set(argv):
                return _ok()
            return CommandResult(argv=(), returncode=1, stdout="", stderr="NotFound", duration_seconds=0.0)
        return super().run(command, **kwargs)


def _onprem_config(tmp_path: Path) -> LocalDeploymentConfig:
    context = DeploymentContext.onprem(
        repo_root=tmp_path, kube_context="k3d-olf-onprem", kubeconfig_path=tmp_path / "kubeconfig"
    )
    return LocalDeploymentConfig.from_environment({}, context=context)


def test_onprem_platform_down_deletes_the_labelled_namespaces_and_touches_nothing_else(tmp_path: Path) -> None:
    runner = _OnpremRunner(labelled="olf-system\nolf-dev\n")  # `customer-app` is not labelled and not ours

    teardown.platform_down(_onprem_config(tmp_path), _toolkit(runner), env={})

    deleted = [
        call.argv[call.argv.index("namespace") + 1]
        for call in runner.calls
        if "namespace" in call.argv and "delete" in call.argv
    ]
    assert deleted == ["olf-system", "olf-dev"]
    assert any(c.argv[0] == "terraform" and "destroy" in c.argv for c in runner.calls)
    assert not any("patch" in c.argv or "coredns" in c.argv or c.argv[0] == "helm" for c in runner.calls)


def test_destroying_a_customer_store_deployment_makes_no_call_to_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _local_config_support import external_store_topology

    def no_s3(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("destroy must never reach the customer's S3 store")

    monkeypatch.setattr("botocore.client.BaseClient._make_api_call", no_s3)
    context = DeploymentContext.onprem(
        repo_root=tmp_path,
        kube_context="k3d-olf-onprem",
        kubeconfig_path=tmp_path / "kubeconfig",
        topology=external_store_topology(),
    )
    runner = _OnpremRunner(labelled="olf-system\nolf-dev\n")

    teardown.platform_down(LocalDeploymentConfig.from_environment({}, context=context), _toolkit(runner), env={})

    destroy = next(c for c in runner.calls if c.argv[0] == "terraform" and "destroy" in c.argv)
    assert "-var=storage_endpoint=http://s3.customer.test:9000" in destroy.argv


def test_onprem_platform_down_refuses_before_any_change_when_an_owned_namespace_lacks_the_labels(
    tmp_path: Path,
) -> None:
    runner = _OnpremRunner(labelled="olf-system\n")  # `olf-dev` exists without olf's labels

    with pytest.raises(DeploymentPreconditionError, match="olf-dev.*cannot prove it owns"):
        teardown.platform_down(_onprem_config(tmp_path), _toolkit(runner), env={})

    assert not any(c.argv[0] == "terraform" or "delete" in c.argv for c in runner.calls)


def test_onprem_platform_down_keeps_all_state_when_the_cluster_is_unreachable(tmp_path: Path) -> None:
    config = _onprem_config(tmp_path)
    config.paths.platform_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.platform_state_path.write_text("{}")
    runner = _OnpremRunner(reachable=False)

    with pytest.raises(DeploymentPreconditionError):
        teardown.platform_down(config, _toolkit(runner), env={})

    assert config.paths.platform_state_path.is_file()
    assert not any(c.argv[0] == "terraform" or "delete" in c.argv for c in runner.calls)


def _state_config(tmp_path: Path, namespace: str | None, *, store: StateStore | None = None) -> LocalDeploymentConfig:
    topology = replace(
        legacy_single_stage_topology(provider=Provider.ONPREM, preset=Preset.SLIM, cluster_context="k3d-olf-onprem"),
        state_namespace=namespace,
        state_store=store,
    )
    for name in ("infra/terraform/environments/local", "infra/helm", "release"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / "infra/terraform/environments/local/main.tf").write_text("# root\n")
    (tmp_path / "infra/terraform/environments/local/terraform.tfstate").write_text("{}")
    context = DeploymentContext.onprem(repo_root=tmp_path, topology=topology, kubeconfig_path=tmp_path / "kubeconfig")
    context.prepare_directories()
    return LocalDeploymentConfig.from_environment({}, context=context)


def _terraform_calls(runner: RecordingRunner, verb: str) -> list[list[str]]:
    return [c.argv for c in runner.calls if c.argv[0] == "terraform" and verb in c.argv]


def test_onprem_destroy_with_the_kubernetes_backend_inits_from_a_config_file_and_never_passes_state(
    tmp_path: Path,
) -> None:
    config = _state_config(tmp_path, "olf-state")
    runner = _OnpremRunner(labelled="olf-system\nolf-dev\n")

    teardown.platform_down(config, _toolkit(runner), env=config.context.command_env())

    (init,) = _terraform_calls(runner, "init")
    backend_config = Path(next(arg for arg in init if arg.startswith("-backend-config="))[len("-backend-config=") :])
    values = dict(line.split(" = ") for line in backend_config.read_text().splitlines())
    assert values == {
        "secret_suffix": '"legacy-platform"',
        "namespace": '"olf-state"',
        "config_path": f'"{tmp_path / "kubeconfig"}"',
        "config_context": '"k3d-olf-onprem"',
    }
    (destroy,) = _terraform_calls(runner, "destroy")
    assert not any(arg.startswith(("-state=", "-reconfigure", "-migrate-state")) for arg in init + destroy)
    staged = config.paths.platform_terraform_dir
    assert (staged / "backend.tf").read_text() == 'terraform {\n  backend "kubernetes" {}\n}\n'
    assert (staged / "main.tf").is_file()
    assert not (staged / "terraform.tfstate").exists()
    assert not (tmp_path / "infra/terraform/environments/local/backend.tf").exists()


def test_onprem_destroy_without_the_kubernetes_backend_still_keeps_state_on_disk(tmp_path: Path) -> None:
    config = _state_config(tmp_path, None)
    runner = _OnpremRunner(labelled="olf-system\nolf-dev\n")

    teardown.platform_down(config, _toolkit(runner), env=config.context.command_env())

    (init,) = _terraform_calls(runner, "init")
    (destroy,) = _terraform_calls(runner, "destroy")
    assert not any(arg.startswith("-backend-config=") for arg in init)
    assert f"-state={config.paths.platform_state_path}" in destroy


def test_onprem_destroy_never_deletes_the_state_namespace_even_when_it_carries_the_labels(tmp_path: Path) -> None:
    runner = _OnpremRunner(labelled="olf-system\nolf-dev\nolf-state\n")

    teardown.platform_down(_state_config(tmp_path, "olf-state"), _toolkit(runner), env={})

    deleted = [
        c.argv[c.argv.index("namespace") + 1] for c in runner.calls if "delete" in c.argv and "namespace" in c.argv
    ]
    assert deleted == ["olf-system", "olf-dev"]


def test_onprem_destroy_refuses_before_init_when_the_state_namespace_does_not_exist(tmp_path: Path) -> None:
    runner = _OnpremRunner(labelled="olf-system\nolf-dev\n")

    with pytest.raises(DeploymentPreconditionError, match="state namespace 'missing-state'.*does not exist"):
        teardown.platform_down(_state_config(tmp_path, "missing-state"), _toolkit(runner), env={})

    assert not _terraform_calls(runner, "init")
    assert not any({"delete", "create"} & set(c.argv) and "namespace" in c.argv for c in runner.calls)


def test_onprem_init_refuses_when_local_state_already_exists(tmp_path: Path) -> None:
    config = _state_config(tmp_path, "olf-state")
    config.paths.platform_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.platform_state_path.write_text("{}")
    runner = _OnpremRunner()

    with pytest.raises(DeploymentPreconditionError, match=r"local Terraform state.*olf infra state export"):
        init_platform(config, _toolkit(runner), env={})

    assert not runner.calls


_STORE = StateStore("https://s3.infra.example:9000", "terraform-state")


class _FakeStateStore:
    """The customer's bucket as the S3 client sees it. Any call that would write to it fails the test."""

    def __init__(self, *, exists: bool = True, versioning: str | None = "Enabled", unreachable: bool = False) -> None:
        self.exists, self.versioning, self.unreachable = exists, versioning, unreachable

    def head_bucket(self, Bucket: str) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError, EndpointConnectionError

        if self.unreachable:
            raise EndpointConnectionError(endpoint_url=_STORE.endpoint)
        if not self.exists:
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")
        return {}

    def get_bucket_versioning(self, Bucket: str) -> dict:  # noqa: N803
        return {"Status": self.versioning} if self.versioning else {}

    def head_object(self, Bucket: str, Key: str) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError

        raise ClientError({"Error": {"Code": "404"}}, "HeadObject")


@pytest.fixture
def state_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLF_STATE_ACCESS_KEY_ID", "state-id")
    monkeypatch.setenv("OLF_STATE_SECRET_ACCESS_KEY", "state-secret")


def _s3_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **bucket: object) -> LocalDeploymentConfig:
    from olf.infra.deployment.local import platform

    monkeypatch.setattr(platform, "s3_client", lambda backend, credentials: _FakeStateStore(**bucket))
    return _state_config(tmp_path, None, store=_STORE)


def test_onprem_init_with_the_s3_backend_inits_from_a_config_file_with_the_state_keys_in_the_env_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_keys: None
) -> None:
    config = _s3_state(monkeypatch, tmp_path)
    runner = _OnpremRunner()

    init_platform(config, _toolkit(runner), env=config.context.command_env())

    (call,) = [c for c in runner.calls if c.argv[0] == "terraform" and "init" in c.argv]
    (backend_arg,) = [arg for arg in call.argv if arg.startswith("-backend-config=")]
    assert not {"-reconfigure", "-migrate-state"} & set(call.argv)
    assert 'key          = "openlakeforge/' in Path(backend_arg.split("=", 1)[1]).read_text()
    assert "state-secret" not in " ".join(call.argv)
    assert call.kwargs["env"]["AWS_SECRET_ACCESS_KEY"] == "state-secret"
    assert 'backend "s3"' in (config.paths.platform_terraform_dir / "backend.tf").read_text()


@pytest.mark.parametrize(
    ("bucket", "message"),
    [
        ({"exists": False}, "bucket 'terraform-state'.*does not exist"),
        ({"versioning": None}, "does not have versioning enabled"),
        ({"versioning": "Suspended"}, "does not have versioning enabled"),
        ({"unreachable": True}, r"s3\.infra\.example.*could not be read: EndpointConnectionError"),
    ],
)
def test_onprem_init_with_the_s3_backend_refuses_before_terraform_when_the_bucket_is_unusable(
    bucket: dict, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_keys: None
) -> None:
    config = _s3_state(monkeypatch, tmp_path, **bucket)
    runner = _OnpremRunner()

    with pytest.raises(DeploymentPreconditionError, match=message):
        init_platform(config, _toolkit(runner), env={})

    assert not _terraform_calls(runner, "init")


def test_onprem_init_with_the_s3_backend_refuses_without_keys_or_with_local_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OLF_STATE_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("OLF_STATE_SECRET_ACCESS_KEY", raising=False)
    config = _s3_state(monkeypatch, tmp_path)
    runner = _OnpremRunner()

    with pytest.raises(DeploymentPreconditionError, match="OLF_STATE_ACCESS_KEY_ID, OLF_STATE_SECRET_ACCESS_KEY"):
        init_platform(config, _toolkit(runner), env={})

    monkeypatch.setenv("OLF_STATE_ACCESS_KEY_ID", "state-id")
    monkeypatch.setenv("OLF_STATE_SECRET_ACCESS_KEY", "state-secret")
    config.paths.platform_state_path.parent.mkdir(parents=True, exist_ok=True)
    config.paths.platform_state_path.write_text("{}")
    with pytest.raises(DeploymentPreconditionError, match=r"local Terraform state.*olf infra state export"):
        init_platform(config, _toolkit(runner), env={})
    assert not _terraform_calls(runner, "init")


def test_an_initialised_s3_root_counts_only_for_the_profiles_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from olf.common.tooling.terraform import external_state_options
    from olf.infra.deployment.local.platform import _backend_initialised

    config = _s3_state(monkeypatch, tmp_path)
    env = config.context.command_env()
    data_dir = Path(external_state_options(config.paths.platform_terraform_dir, env, create=False)[0]["TF_DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)

    def record(endpoint: str) -> None:
        recorded = {
            "bucket": _STORE.bucket,
            "key": f"openlakeforge/{config.context.topology.profile_name}/platform.tfstate",
            "region": _STORE.region,
            "endpoints": {"s3": endpoint},
        }
        (data_dir / "terraform.tfstate").write_text(json.dumps({"backend": {"type": "s3", "config": recorded}}))

    record(_STORE.endpoint)
    assert _backend_initialised(config, env)
    record("https://old-store.example")
    assert not _backend_initialised(config, env)

    # A root that still points at the old store is refused, not read as "nothing applied yet" from the empty new one.
    from olf.infra.deployment.local.platform import ensure_staged_platform

    with pytest.raises(DeploymentPreconditionError, match="backend changed.*olf infra state export"):
        ensure_staged_platform(config, _toolkit(_OnpremRunner()), env=env, environ={})


def test_a_surviving_marker_for_the_profiles_s3_store_restages_instead_of_refusing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_keys: None
) -> None:
    import json

    from olf.common.tooling.terraform import REMOTE_BACKEND_FILE, external_state_options
    from olf.infra.deployment.local.platform import ensure_staged_platform

    config = _s3_state(monkeypatch, tmp_path)
    env = config.context.command_env()
    data_dir = Path(external_state_options(config.paths.platform_terraform_dir, env, create=False)[0]["TF_DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)
    recorded = {
        "bucket": _STORE.bucket,
        "key": f"openlakeforge/{config.context.topology.profile_name}/platform.tfstate",
        "region": _STORE.region,
        "endpoints": {"s3": _STORE.endpoint},
    }
    (data_dir / "terraform.tfstate").write_text(json.dumps({"backend": {"type": "s3", "config": recorded}}))
    (config.paths.platform_terraform_dir / REMOTE_BACKEND_FILE).unlink()  # a clone: the tree is gone, the marker stays

    class _Applied(_FakeStateStore):
        def head_object(self, Bucket: str, Key: str) -> dict:  # noqa: N803
            return {}

    monkeypatch.setattr("olf.infra.deployment.local.platform.s3_client", lambda backend, credentials: _Applied())
    runner = _OnpremRunner()

    ensure_staged_platform(config, _toolkit(runner), env=env, environ={})

    assert len(_terraform_calls(runner, "init")) == 1


def test_only_a_restore_reconfigures_a_root_whose_marker_records_another_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_keys: None
) -> None:
    import json

    from olf.common.tooling.terraform import external_state_options

    config = _s3_state(monkeypatch, tmp_path)
    env = config.context.command_env()
    data_dir = Path(external_state_options(config.paths.platform_terraform_dir, env, create=False)[0]["TF_DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "terraform.tfstate").write_text(json.dumps({"backend": {"type": "kubernetes", "config": {}}}))
    runner = _OnpremRunner()

    init_platform(config, _toolkit(runner), env=env, allow_local_state=True)
    init_platform(config, _toolkit(runner), env=env)

    restore_init, deploy_init = _terraform_calls(runner, "init")
    assert "-reconfigure" in restore_init and "-migrate-state" not in restore_init
    assert "-reconfigure" not in deploy_init


def test_a_held_state_lock_is_not_retried() -> None:
    from olf.common.tooling.retry import RetryPolicy, retry_if_logging

    predicate = retry_if_logging("Terraform apply", RetryPolicy(max_attempts=4, delay_seconds=1))
    lock = CommandExecutionError(("terraform", "apply"), 1, stderr="Error: Error acquiring the state lock")
    other = CommandExecutionError(("terraform", "apply"), 1, stderr="connection reset")

    assert predicate(lock, 1) is False
    assert predicate(other, 1) is True


def test_onprem_destroy_with_the_s3_backend_never_writes_to_the_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_keys: None
) -> None:
    config = _s3_state(monkeypatch, tmp_path)
    runner = _OnpremRunner(labelled="olf-system\nolf-dev\n")

    teardown.platform_down(config, _toolkit(runner), env=config.context.command_env())  # _FakeStateStore has no writes

    (destroy,) = _terraform_calls(runner, "destroy")
    assert not any(arg.startswith("-state=") for arg in destroy)


def test_a_fresh_clone_read_stages_and_inits_the_kubernetes_backend_once(tmp_path: Path) -> None:
    import json

    from olf.common.tooling.terraform import external_state_options
    from olf.infra.deployment.local.platform import _backend_coordinates, ensure_staged_platform

    # `_state_config` stages the tree, so backend.tf exists; only Terraform's own marker says init succeeded.
    config = _state_config(tmp_path, "olf-state")
    runner = _OnpremRunner()
    env = config.context.command_env()

    ensure_staged_platform(config, _toolkit(runner), env=env, environ={})
    assert (config.paths.platform_terraform_dir / "backend.tf").is_file()
    (init,) = _terraform_calls(runner, "init")
    assert any(arg.startswith("-backend-config=") for arg in init)
    assert not [c for c in runner.calls if "apply" in c.argv or "create" in c.argv]

    data_dir = Path(external_state_options(config.paths.platform_terraform_dir, env, create=False)[0]["TF_DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)
    marker = data_dir / "terraform.tfstate"

    def record(backend_type: str, **changes: str) -> None:
        coordinates = {k: str(v) for k, v in _backend_coordinates(config, "olf-state").items()} | changes
        marker.write_text(json.dumps({"backend": {"type": backend_type, "config": coordinates}}))

    for backend_type, changes in (("local", {}), ("kubernetes", {"namespace": "other-state"})):
        record(backend_type, **changes)
        before = len(_terraform_calls(runner, "init"))
        ensure_staged_platform(config, _toolkit(runner), env=env, environ={})  # another backend or coordinates
        assert len(_terraform_calls(runner, "init")) == before + 1
    record("kubernetes")
    before = len(_terraform_calls(runner, "init"))
    ensure_staged_platform(config, _toolkit(runner), env=env, environ={})
    assert len(_terraform_calls(runner, "init")) == before


def test_a_provider_contracts_file_skips_the_backend_preparation(tmp_path: Path) -> None:
    from olf.infra.deployment.local.platform import ensure_staged_platform

    runner = _OnpremRunner()

    ensure_staged_platform(
        _state_config(tmp_path, "olf-state"),
        _toolkit(runner),
        env={},
        environ={"OPENLAKEFORGE_PROVIDER_CONTRACTS_FILE": str(tmp_path / "contracts.json")},
    )

    assert not runner.calls


def test_onprem_runtime_environment_reads_contracts_from_the_staged_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    from olf.infra.commands import _shared
    from olf.infra.deployment import contract_env
    from olf.infra.deployment.local import platform

    config = _state_config(tmp_path, "olf-state")
    seen: dict = {}
    monkeypatch.setattr(platform, "ensure_staged_platform", lambda *a, **k: None)
    monkeypatch.setattr(contract_env, "applied_contract_environment", lambda **kw: seen.update(kw) or nullcontext(None))

    with _shared.applied_runtime_environment(config.context, env="onprem"):
        pass

    staged = config.paths.platform_terraform_dir
    assert seen["contract_terraform_dir"] == staged
    assert seen["environ"]["OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR"] == str(staged)


class _ChattyRunner(_OnpremRunner):
    """Terraform prints its progress to the command's stdout when it is asked to stream."""

    def run(self, command, **kwargs):  # type: ignore[override]
        if "init" in list(command.argv if hasattr(command, "argv") else command) and kwargs.get("stream_output"):
            print("Initializing the backend...")
        return super().run(command, **kwargs)


def test_the_read_path_init_writes_nothing_to_stdout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from olf.infra.deployment.local.platform import ensure_staged_platform

    config = _state_config(tmp_path, "olf-state")
    runner = _ChattyRunner()

    ensure_staged_platform(config, _toolkit(runner), env=config.context.command_env(), environ={})

    assert _terraform_calls(runner, "init")
    assert capsys.readouterr().out == ""


def test_a_contract_root_other_than_the_staged_one_is_read_as_is(tmp_path: Path) -> None:
    from olf.infra.deployment.local.platform import ensure_staged_platform

    config = _state_config(tmp_path, "olf-state")
    runner = _OnpremRunner()

    ensure_staged_platform(
        config,
        _toolkit(runner),
        env=config.context.command_env(),
        environ={"OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR": str(tmp_path / "elsewhere")},
    )

    assert not runner.calls


def test_doctor_reports_a_failed_backend_preparation_instead_of_losing_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.common.deployment.inspection import DoctorItem
    from olf.infra.deployment.engine import DeploymentPhase
    from olf.infra.deployment.local import platform, provider
    from olf.infra.deployment.local.provider import LocalProvider

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise DeploymentPreconditionError("the Terraform state namespace 'olf-state' does not exist")

    monkeypatch.setattr(platform, "ensure_staged_platform", refuse)
    monkeypatch.setattr(provider, "base_report", lambda **_kw: [])
    monkeypatch.setattr(LocalProvider, "_kube_context_item", lambda self: DoctorItem("kube context", True, "ok"))
    local = LocalProvider.create(_state_config(tmp_path, "olf-state"), toolkit=_toolkit(_OnpremRunner()), environ={})

    report = local.doctor(DeploymentPhase.ARTIFACTS)

    (item,) = (i for i in report.items if i.name == "platform provider contracts")
    assert not item.ok
    assert "does not exist" in item.detail


def test_a_read_never_inits_a_backend_whose_state_does_not_exist_yet(tmp_path: Path) -> None:
    from olf.infra.deployment.local.platform import ensure_staged_platform

    config = _state_config(tmp_path, "olf-state")
    runner = _OnpremRunner(state_secret=False)

    ensure_staged_platform(config, _toolkit(runner), env=config.context.command_env(), environ={})

    assert not _terraform_calls(runner, "init")  # init would create an empty state in the customer's namespace


def test_a_deleted_staged_tree_is_recreated_even_with_a_valid_marker(tmp_path: Path) -> None:
    import json
    import shutil

    from olf.common.tooling.terraform import external_state_options
    from olf.infra.deployment.local.platform import _backend_coordinates, ensure_staged_platform

    config = _state_config(tmp_path, "olf-state")
    env = config.context.command_env()
    data_dir = Path(external_state_options(config.paths.platform_terraform_dir, env, create=False)[0]["TF_DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)
    coordinates = {k: str(v) for k, v in _backend_coordinates(config, "olf-state").items()}
    (data_dir / "terraform.tfstate").write_text(json.dumps({"backend": {"type": "kubernetes", "config": coordinates}}))
    shutil.rmtree(config.paths.work_root / "onprem-terraform")
    runner = _OnpremRunner()

    ensure_staged_platform(config, _toolkit(runner), env=env, environ={})

    assert (config.paths.platform_terraform_dir / "backend.tf").is_file()
    assert _terraform_calls(runner, "init")


@pytest.mark.parametrize(
    "failure",
    [
        DeploymentPreconditionError("the Terraform state namespace 'olf-state' does not exist"),
        CommandExecutionError(("terraform", "init"), 1, stderr="boom"),
    ],
)
def test_status_still_lists_resources_when_the_backend_preparation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    from olf.infra.deployment import status as status_module
    from olf.infra.deployment.local import platform
    from olf.infra.deployment.local.provider import LocalProvider

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(platform, "ensure_staged_platform", refuse)
    monkeypatch.setattr(status_module, "collect_status", lambda *_a, **kw: ("collected", kw["urls"]))
    local = LocalProvider.create(_state_config(tmp_path, "olf-state"), toolkit=_toolkit(_OnpremRunner()), environ={})

    assert local.status() == ("collected", None)
