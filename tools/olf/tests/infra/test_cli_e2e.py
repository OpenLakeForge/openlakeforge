from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from olf.cli import app

runner = CliRunner()


_EXTERNAL_IDENTITY_YAML = (
    "  identity:\n"
    "    issuer: external\n"
    "    issuer_url: https://login.example.com/\n"
    "    role_claim: groups\n"
    "    role_mapping:\n"
    "      platform-admin: [olf-admins]\n"
)


@pytest.fixture(autouse=True)
def contract_env_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """`applied_contract_environment` shells out to `terraform output`; every test here mocks
    the contracts module so no real subprocess runs.

    The recorded `topology` is what a v3 contract is parsed against, so it is
    the only observable that says which Deployment Profile this command
    resolved.
    """
    from olf.infra import contracts as contracts_module

    calls: list[dict] = []

    def _build_contract_env(base, contracts_value, *, repo_root, topology=None, stage=None, **_):
        calls.append({"repo_root": repo_root, "topology": topology, "stage": stage})
        return ({}, [])

    monkeypatch.setattr(
        "olf.common.contract_state.load_provider_contracts",
        lambda terraform_dir, *, environ=None: None,
    )
    monkeypatch.setattr(contracts_module, "build_contract_env", _build_contract_env)
    return calls


def _write_profile(
    path: Path,
    *,
    name: str,
    preset: str,
    provider: str = "local",
    region: str = "",
    stages: tuple[str, ...] = ("dev",),
) -> None:
    provider_block = f"    type: {provider}\n" + (f"    region: {region}\n" if region else "")
    stage_block = "".join(f"    {stage}:\n      enabled: true\n" for stage in stages)
    path.write_text(
        "apiVersion: openlakeforge.io/v1beta1\n"
        "kind: DeploymentProfile\n"
        "metadata:\n"
        f"  name: {name}\n"
        "spec:\n"
        "  provider:\n"
        f"{provider_block}"
        f"  preset: {preset}\n"
        "  stages:\n"
        f"{stage_block}" + ("" if provider == "local" else _EXTERNAL_IDENTITY_YAML),
        encoding="utf-8",
    )


def test_e2e_run_rejects_unknown_env() -> None:
    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "bogus"])

    assert result.exit_code == 1
    assert "unknown --env" in result.output


def test_e2e_run_rejects_unknown_suite() -> None:
    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "--suite", "bogus"])

    assert result.exit_code == 1
    assert "unknown --suite" in result.output


def test_e2e_run_rejects_a_group_it_cannot_run() -> None:
    unknown = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "--group", "data", "--group", "bogus"])
    smoke = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "--suite", "smoke", "--group", "data"])

    assert unknown.exit_code == smoke.exit_code == 1
    assert "unknown --group bogus" in unknown.output
    assert "--suite smoke" in smoke.output


def test_e2e_run_passes_every_selected_group(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[tuple[str, ...]] = []
    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr("olf.infra.e2e.run", lambda _env, *, groups, **_: seen.append(groups))

    for arguments in ([], ["--group", "data", "--group", "access"]):
        result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", *arguments])
        assert result.exit_code == 0, result.output

    assert seen == [(), ("data", "access")]


def test_e2e_run_is_self_sufficient_no_shell_wrapper_needed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict] = []

    def _fake_run(
        env,
        *,
        suite,
        checks,
        groups,
        namespace,
        shared_namespace,
        kube_context,
        repo_root,
        distribution_root,
        deployment,
        profile_file,
        environ,
    ):
        calls.append(
            {"env": env, "suite": suite, "namespace": namespace, "kube_context": kube_context, "repo_root": repo_root}
        )

    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr("olf.infra.e2e.run", _fake_run)

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local"])

    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "env": "local",
            "suite": None,
            "namespace": "olf-dev",
            "kube_context": "kind-openlakeforge-local",
            "repo_root": tmp_path,
        }
    ]


def test_e2e_run_falls_back_to_provider_cluster_name_when_kube_context_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The `aws-e2e`/`azure-e2e` Make targets never set `KUBE_CONTEXT` - only
    `AWS_CLUSTER_NAME`/`AZURE_CLUSTER_NAME`. `applied_contract_environment` always
    exports `KUBE_CONTEXT`, so it must resolve to the provider's cluster-name
    fallback rather than an empty string that would defeat `olf.infra.e2e.run`'s own
    `os.environ.get("KUBE_CONTEXT", ...)` fallback.
    """
    calls: list[dict] = []

    def _fake_run(
        env,
        *,
        suite,
        checks,
        groups,
        namespace,
        shared_namespace,
        kube_context,
        repo_root,
        distribution_root,
        deployment,
        profile_file,
        environ,
    ):
        calls.append({"kube_context": kube_context})

    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("AWS_CLUSTER_NAME", "limited-eks-openlakeforge-poc")
    monkeypatch.delenv("KUBE_CONTEXT", raising=False)
    monkeypatch.setattr("olf.infra.e2e.run", _fake_run)

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "aws"])

    assert result.exit_code == 0, result.output
    assert calls == [{"kube_context": "limited-eks-openlakeforge-poc"}]


def test_e2e_run_honors_provider_kubeconfig_path_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A direct `olf infra e2e run --env aws` invocation with only the documented
    `AWS_KUBECONFIG_PATH` override set (no bare `KUBECONFIG`) must still
    target that file - the contract environment this command hands to
    `stage_run.configure_kubeconfig` already names a `KUBECONFIG`, so it has to
    resolve the same provider-override precedence itself or it would shadow
    the override with the plain default path.
    """
    override = tmp_path / "custom/aws-kubeconfig.yaml"
    seen: dict = {}

    def _fake_run(
        env,
        *,
        suite,
        checks,
        groups,
        namespace,
        shared_namespace,
        kube_context,
        repo_root,
        distribution_root,
        deployment,
        profile_file,
        environ,
    ):
        seen["kubeconfig"] = environ.get("KUBECONFIG")

    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("AWS_KUBECONFIG_PATH", str(override))
    monkeypatch.delenv("KUBECONFIG", raising=False)
    monkeypatch.setattr("olf.infra.e2e.run", _fake_run)

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "aws"])

    assert result.exit_code == 0, result.output
    assert seen["kubeconfig"] == str(override)


def test_e2e_run_resolves_installed_layout_via_deployment_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An installed distribution's project root (the bundled demo, or
    `--project-root`) is not where its Terraform roots or kubeconfig live -
    both must come from the same `DeploymentContext` `olf infra deploy` builds
    (`distribution_root`, `context.paths.platform_terraform_dir`,
    `context.paths.kubeconfig_path`), not from the caller's current
    directory. This exercises `deployment_context` being called with
    `--project-root` and every downstream default following the returned
    context's paths instead of `config.repo_root()`."""
    from olf.common.deployment.context import DeploymentContext

    project_root = tmp_path / "project"
    distribution_root = tmp_path / "distribution"
    context = DeploymentContext.local(
        repo_root=project_root,
        distribution_root=distribution_root,
        state_root=tmp_path / "state",
        work_root=tmp_path / "work",
        cache_root=tmp_path / "cache",
    )

    captured_context_call: dict = {}

    def _fake_deployment_context(env_arg, *, profile, cluster_name, project_root, stage):
        captured_context_call.update(env=env_arg, profile=profile, cluster_name=cluster_name, project_root=project_root)
        return context

    contract_dirs_seen: list[str] = []

    def _fake_load_contracts(terraform_dir, *, environ=None):
        contract_dirs_seen.append(terraform_dir)
        return None

    monkeypatch.setattr("olf.infra.commands.e2e.deployment_context", _fake_deployment_context)
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", _fake_load_contracts)

    calls: list[dict] = []

    def _fake_run(
        env,
        *,
        suite,
        checks,
        groups,
        namespace,
        shared_namespace,
        kube_context,
        repo_root,
        distribution_root,
        deployment,
        profile_file,
        environ,
    ):
        calls.append(
            {
                "repo_root": repo_root,
                "distribution_root": distribution_root,
                "kubeconfig": environ.get("KUBECONFIG"),
            }
        )

    monkeypatch.setattr("olf.infra.e2e.run", _fake_run)

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "--project-root", str(project_root)])

    assert result.exit_code == 0, result.output
    assert captured_context_call["project_root"] == str(project_root)
    assert contract_dirs_seen == [str(context.paths.platform_terraform_dir)]
    assert calls == [
        {
            "repo_root": context.paths.repo_root,
            "distribution_root": context.paths.distribution_root,
            "kubeconfig": str(context.paths.kubeconfig_path),
        }
    ]


def test_e2e_run_maps_e2e_error_to_exit_1(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from olf.infra import e2e

    def _raise(*a, **k):
        raise e2e.E2EError("cluster not reachable")

    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr("olf.infra.e2e.run", _raise)

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local"])

    assert result.exit_code == 1
    assert "cluster not reachable" in result.output


def test_e2e_run_surfaces_a_toolchain_failure_from_contract_resolution_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A managed-toolchain provisioning failure raised while
    resolving the provider-contract environment - before e2e.run() and its
    own E2EError-only preflight are ever reached - must fail the same clean
    way as an E2EError, not escape as a raw ToolchainError traceback."""
    from olf.common.deployment.errors import ToolchainError

    def _raise(terraform_dir, *, environ=None):
        raise ToolchainError("terraform", reason="digest mismatch")

    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", _raise)
    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local"])

    assert result.exit_code != 0
    assert not isinstance(result.exception, ToolchainError)
    assert "digest mismatch" in result.output


def test_e2e_run_rejects_a_profile_file_for_another_provider(tmp_path: Path) -> None:
    profile = tmp_path / "openlakeforge.yaml"
    _write_profile(profile, name="cloud-project", provider="aws", preset="slim", region="eu-west-3")

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "-f", str(profile)])

    assert result.exit_code == 1
    assert "targets provider 'aws'" in result.output


def test_e2e_run_file_selects_the_topology_that_reaches_contract_parsing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, contract_env_calls: list[dict]
) -> None:
    """`olf infra platform apply -f <profile>` records that profile's name in the v3
    contract, and `_parse_v3` refuses a contract parsed against a topology that
    disagrees - the nightly full e2e failure this option exists for. Asserting
    the resolved topology rather than the accepted flag is what makes reverting
    the forwarding fail this test.
    """
    deployed = tmp_path / "deployed"
    deployed.mkdir()
    _write_profile(deployed / "openlakeforge.yaml", name="nightly-full", preset="full")
    _write_profile(tmp_path / "openlakeforge.yaml", name="project-default", preset="slim")

    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    ran: dict = {}
    monkeypatch.setattr("olf.infra.e2e.run", lambda *a, **k: ran.update(k))

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "-f", str(deployed / "openlakeforge.yaml")])

    assert result.exit_code == 0, result.output
    assert ran["profile_file"] == (deployed / "openlakeforge.yaml").resolve()
    topology = contract_env_calls[0]["topology"]
    assert (topology.profile_name, topology.preset.value) == ("nightly-full", "full")
    assert contract_env_calls[0]["repo_root"] == deployed


def test_e2e_run_without_a_profile_file_keeps_resolving_the_project_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, contract_env_calls: list[dict]
) -> None:
    _write_profile(tmp_path / "openlakeforge.yaml", name="project-default", preset="slim")

    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr("olf.infra.e2e.run", lambda *a, **k: None)

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local"])

    assert result.exit_code == 0, result.output
    assert contract_env_calls[0]["topology"].profile_name == "project-default"


def test_e2e_run_profile_shorthand_resolves_the_topology_olf_deploy_profile_applied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, contract_env_calls: list[dict]
) -> None:
    """`olf infra deploy --profile full` records the "legacy" topology in the v3
    contract; without the shorthand here, `olf infra e2e run` re-resolved the
    project profile and `_parse_v3` refused the name mismatch."""
    _write_profile(tmp_path / "openlakeforge.yaml", name="project-default", preset="slim")

    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr("olf.infra.e2e.run", lambda *a, **k: None)

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "--profile", "full"])

    assert result.exit_code == 0, result.output
    topology = contract_env_calls[0]["topology"]
    assert (topology.profile_name, topology.preset.value) == ("legacy", "full")


def test_e2e_run_stage_selects_a_stage_of_the_profile_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, contract_env_calls: list[dict]
) -> None:
    from olf.common.profile import StageName

    profile = tmp_path / "openlakeforge.yaml"
    _write_profile(profile, name="two-stage", preset="slim", stages=("dev", "prod"))

    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    namespaces: list[str] = []
    monkeypatch.setattr("olf.infra.e2e.run", lambda *a, **k: namespaces.append(k["namespace"]))

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "-f", str(profile), "--stage", "prod"])

    assert result.exit_code == 0, result.output
    assert contract_env_calls[0]["stage"] == StageName.PROD
    assert namespaces == ["olf-prod"]


def test_e2e_run_rejects_a_stage_the_profile_file_does_not_enable(tmp_path: Path) -> None:
    profile = tmp_path / "openlakeforge.yaml"
    _write_profile(profile, name="dev-only", preset="slim")

    result = runner.invoke(app, ["infra", "e2e", "run", "--env", "local", "-f", str(profile), "--stage", "prod"])

    assert result.exit_code == 1
    assert "stage 'prod' is not enabled" in result.output


def _onprem_profile(tmp_path: Path) -> Path:
    profile = tmp_path / "openlakeforge.yaml"
    fixture = Path(__file__).parents[1] / "fixtures/profiles/valid_slim_onprem.yaml"
    profile.write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")
    return profile


def _capture_e2e_run(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr("olf.infra.e2e.run", lambda env, **kw: calls.append({"env": env, **kw}))
    return calls


@pytest.mark.parametrize(
    ("provider", "region"), [("local", ""), ("aws", "eu-west-3"), ("scaleway", "fr-par"), ("onprem", "")]
)
def test_e2e_run_without_env_takes_the_profiles_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: str, region: str
) -> None:
    profile = tmp_path / "openlakeforge.yaml"
    if provider == "onprem":
        profile = _onprem_profile(tmp_path)
    else:
        _write_profile(profile, name="p", provider=provider, preset="slim", region=region)
    calls = _capture_e2e_run(monkeypatch)

    result = runner.invoke(app, ["infra", "e2e", "run", "-f", str(profile)])

    assert result.exit_code == 0, result.output
    assert [call["env"] for call in calls] == [provider]


def test_e2e_run_without_env_or_profile_keeps_the_local_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(tmp_path))
    calls = _capture_e2e_run(monkeypatch)

    result = runner.invoke(app, ["infra", "e2e", "run"])

    assert result.exit_code == 0, result.output
    assert [call["env"] for call in calls] == ["local"]


def test_e2e_run_onprem_uses_the_profile_context_never_a_kind_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("KUBE_CONTEXT", "kind-openlakeforge-local")
    calls = _capture_e2e_run(monkeypatch)

    result = runner.invoke(app, ["infra", "e2e", "run", "-f", str(_onprem_profile(tmp_path))])

    assert result.exit_code == 0, result.output
    assert calls[0]["kube_context"] == "k3d-olf-onprem"


@pytest.mark.parametrize(("provider", "accepted"), [("onprem", True), ("aws", False)])
def test_durability_capture_takes_an_onprem_profile_and_still_refuses_aws(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: str, accepted: bool
) -> None:
    if provider == "onprem":
        profile = _onprem_profile(tmp_path)
    else:
        profile = tmp_path / "openlakeforge.yaml"
        _write_profile(profile, name="p", provider=provider, preset="slim", region="eu-west-3")
    reached: list[str] = []

    @contextlib.contextmanager
    def applied(_context, *, env):
        yield SimpleNamespace(kube_context="ctx")

    monkeypatch.setattr("olf.infra.commands.e2e.applied_runtime_environment", applied)
    monkeypatch.setattr("olf.infra.e2e.connect", lambda env, **_kw: env)
    monkeypatch.setattr("olf.infra.e2e.capture_to_file", lambda env, _path: reached.append(env))

    result = runner.invoke(app, ["infra", "e2e", "durability", "capture", "--output", "b.json", "-f", str(profile)])

    assert (result.exit_code == 0) is accepted, result.output
    assert reached == ([provider] if accepted else [])


def test_e2e_stage_buckets_prints_sorted_json_the_nightly_diffs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple] = []

    def _listing(contracts, stage, layers, *, namespace):
        seen.append((contracts, stage, layers, namespace))
        return {"b/z": '"2"', "a/y": '"1"'}

    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_a, **_k: {"version": 3})
    monkeypatch.setattr("olf.infra.e2e._isolation.stage_bucket_objects", _listing)

    result = runner.invoke(app, ["infra", "e2e", "stage-buckets", "--stage", "prod"])

    assert result.exit_code == 0, result.output
    assert result.output == '{\n "a/y": "\\"1\\"",\n "b/z": "\\"2\\""\n}\n'
    assert seen == [({"version": 3}, "prod", ("bronze", "silver", "gold"), "olf-system")]


def test_e2e_stage_buckets_fails_before_the_stack_is_deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_a, **_k: None)

    result = runner.invoke(app, ["infra", "e2e", "stage-buckets", "--stage", "prod"])

    assert result.exit_code == 1
    assert "deploy the stack first" in result.output


def test_e2e_stage_buckets_reports_a_listing_failure_as_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from olf.infra.e2e import E2EError

    def _broken(*_args, **_kwargs):
        raise E2EError("seaweedfs-s3-creds not found")

    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_a, **_k: {"version": 3})
    monkeypatch.setattr("olf.infra.e2e._isolation.stage_bucket_objects", _broken)

    result = runner.invoke(app, ["infra", "e2e", "stage-buckets", "--stage", "prod"])

    assert result.exit_code == 1
    assert "seaweedfs-s3-creds not found" in result.output
