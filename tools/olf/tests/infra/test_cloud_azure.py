from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from _cloud_support import with_tags
from _tooling_support import RecordedCall, RecordingRunner

from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.profile import DeploymentProfile, Preset, Provider, ProviderSpec, StageName, StageSpec, resolve_topology
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.azure import AzureBackend
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig

_TOOLS = ("terraform", "docker", "kind", "kubectl", "helm", "aws", "az")
_FACTS = FoundationFacts(
    cluster_name="aks-openlakeforge-poc",
    kube_context="aks-openlakeforge-poc",
    project_code_repository="openlakeforgepoc.azurecr.io/openlakeforge/project-code",
    azure_resource_group="openlakeforge-poc-rg",
    azure_acr_name="openlakeforgepoc",
)


class _Azure:
    def __init__(self, *, reachable: bool = True, fail_account: bool = False) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.reachable = reachable
        self.fail_account = fail_account

    def account_show(self, *args, **kwargs):
        if self.fail_account:
            raise RuntimeError("not authenticated")
        return {"id": "sub-id"}

    def aks_get_credentials(self, *args, **kwargs):
        self.calls.append(("kubeconfig", args, kwargs))

    def acr_login(self, *args, **kwargs):
        self.calls.append(("acr", args, kwargs))
        return "acr-token"

    def aks_show(self, *args, **kwargs):
        self.calls.append(("show", args, kwargs))
        return CommandResult(argv=(), returncode=0 if self.reachable else 1, stdout="", stderr="", duration_seconds=0)


_VM = {"AZURE_NODE_VM_SIZE": "Standard_D4s_v5"}


def _config(
    tmp_path: Path,
    *,
    profile: Profile = Profile.FULL,
    region: str = "northeurope",
    group: str | None = "rg-olf",
    create: bool = False,
) -> CloudDeploymentConfig:
    topology = resolve_topology(
        DeploymentProfile(
            name="acceptance",
            provider=ProviderSpec(
                type=Provider.AZURE, region=region, resource_group=group, create_resource_group=create
            ),
            preset=Preset.FULL,
            stages=(StageSpec(name=StageName.DEV),),
        )
    )
    context = DeploymentContext.azure(repo_root=tmp_path, profile=profile, topology=topology)
    return CloudDeploymentConfig.from_environment({}, context=context)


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


def _ok(stdout: str = "") -> CommandResult:
    return CommandResult(argv=(), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)


def _fail(stderr: str = "") -> CommandResult:
    return CommandResult(argv=(), returncode=1, stdout="", stderr=stderr, duration_seconds=0.0)


class _RaisingRunner(RecordingRunner):
    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        raise CommandExecutionError(argv, 1, stderr="not logged in")


def test_scope_is_azure() -> None:
    assert AzureBackend().scope == "azure"


def test_foundation_state_resource_addr() -> None:
    assert AzureBackend().foundation_state_resource_addr() == "azurerm_kubernetes_cluster.this"


def test_foundation_apply_and_destroy_variables_are_identical(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = AzureBackend()

    apply_vars = backend.foundation_apply_variables(config, _VM)
    destroy_vars = backend.foundation_destroy_variables(config, _VM)

    assert apply_vars == destroy_vars
    assert apply_vars == {
        "location": "northeurope",
        "cluster_name": "aks-openlakeforge-poc",
        "node_count": "3",
        "acr_name_prefix": "openlakeforgepoc",
        "kubeconfig_path": str(config.paths.kubeconfig_path),
        "node_vm_size": "Standard_D4s_v5",
        "resource_group_name": "rg-olf",
        "create_resource_group": "false",
    }


def _write_tfvars(tmp_path: Path, content: str) -> None:
    foundation_dir = tmp_path / "infra/terraform/foundations/azure-aks"
    foundation_dir.mkdir(parents=True, exist_ok=True)
    (foundation_dir / "sandbox.tfvars").write_text(content)


def test_tfvars_location_that_differs_from_the_profile_region_fails_closed(tmp_path: Path) -> None:
    _write_tfvars(tmp_path, 'location = "westeurope"\n')

    with pytest.raises(DeploymentPreconditionError, match=r"sandbox\.tfvars.*westeurope.*northeurope"):
        AzureBackend().foundation_apply_variables(_config(tmp_path), _VM)


@pytest.mark.parametrize("content", ['location = "North Europe"\n', 'resource_group_name = "RG-OLF"\n'])
def test_tfvars_location_matching_or_absent_passes(tmp_path: Path, content: str) -> None:
    _write_tfvars(tmp_path, content)

    variables = AzureBackend().foundation_apply_variables(_config(tmp_path), _VM)

    assert variables["location"] == "northeurope"


def test_foundation_tfvars_file_is_optional_but_a_named_file_must_exist(tmp_path: Path) -> None:
    backend = AzureBackend()
    foundation_dir = tmp_path / "infra/terraform/foundations/azure-aks"
    foundation_dir.mkdir(parents=True)

    assert backend.foundation_tfvars_file({}, repo_root=tmp_path, foundation_terraform_dir=foundation_dir) is None
    with pytest.raises(DeploymentPreconditionError, match="configuration not found"):
        backend.foundation_tfvars_file(
            {"AZURE_TFVARS_FILE": "missing.tfvars"}, repo_root=tmp_path, foundation_terraform_dir=foundation_dir
        )


def test_foundation_tfvars_file_resolves_default_path_when_present(tmp_path: Path) -> None:
    backend = AzureBackend()
    foundation_dir = tmp_path / "infra/terraform/foundations/azure-aks"
    foundation_dir.mkdir(parents=True)
    (foundation_dir / "sandbox.tfvars").write_text('resource_group = "rg"\n')

    resolved = backend.foundation_tfvars_file({}, repo_root=tmp_path, foundation_terraform_dir=foundation_dir)

    assert resolved == foundation_dir / "sandbox.tfvars"


def test_foundation_tfvars_file_honors_relative_override_against_repo_root(tmp_path: Path) -> None:
    backend = AzureBackend()
    foundation_dir = tmp_path / "infra/terraform/foundations/azure-aks"
    foundation_dir.mkdir(parents=True)
    override = tmp_path / "custom/azure.tfvars"
    override.parent.mkdir(parents=True)
    override.write_text('resource_group = "rg"\n')

    resolved = backend.foundation_tfvars_file(
        {"AZURE_TFVARS_FILE": "custom/azure.tfvars"}, repo_root=tmp_path, foundation_terraform_dir=foundation_dir
    )

    assert resolved == override


def test_resolve_foundation_facts_falls_back_to_acr_login_server_prefix_when_acr_name_output_missing(
    tmp_path: Path,
) -> None:
    backend = AzureBackend()
    foundation_dir = tmp_path / "infra/terraform/foundations/azure-aks"

    class _OutputRunner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            name = argv[-1]
            if name == "acr_name":
                raise CommandExecutionError(argv, 1, stderr="no output named acr_name")
            outputs = {
                "resource_group_name": "openlakeforge-poc-rg",
                "cluster_name": "aks-openlakeforge-poc",
                "acr_login_server": "openlakeforgepoc.azurecr.io",
            }
            return _ok(outputs[name])

    tools = _toolkit(_OutputRunner())

    facts = backend.resolve_foundation_facts(tools, foundation_terraform_dir=foundation_dir, env={})

    assert facts.cluster_name == "aks-openlakeforge-poc"
    assert facts.azure_resource_group == "openlakeforge-poc-rg"
    assert facts.azure_acr_name == "openlakeforgepoc"
    assert facts.project_code_repository == "openlakeforgepoc.azurecr.io/openlakeforge/project-code"


def test_resolve_foundation_facts_tolerates_missing_acr_login_server_output(tmp_path: Path) -> None:
    """A foundation apply that failed before `acr_login_server` was
    recorded (or an older/custom foundation that omits it) must not block
    teardown/status/forward/platform-down - none of those operations ever
    reads the registry facts; only resolve_effective_images does, as an
    optional fallback behind explicit repository overrides.
    """
    backend = AzureBackend()
    foundation_dir = tmp_path / "infra/terraform/foundations/azure-aks"

    class _PartialOutputRunner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            name = argv[-1]
            if name in ("acr_login_server", "acr_name"):
                raise CommandExecutionError(argv, 1, stderr=f"no output named {name!r}")
            outputs = {"resource_group_name": "openlakeforge-poc-rg", "cluster_name": "aks-openlakeforge-poc"}
            return _ok(outputs[name])

    tools = _toolkit(_PartialOutputRunner())

    facts = backend.resolve_foundation_facts(tools, foundation_terraform_dir=foundation_dir, env={})

    assert facts.cluster_name == "aks-openlakeforge-poc"
    assert facts.azure_resource_group == "openlakeforge-poc-rg"
    assert facts.azure_acr_name == ""
    assert facts.project_code_repository == "/openlakeforge/project-code"


def test_resolve_foundation_facts_uses_acr_name_output_when_present(tmp_path: Path) -> None:
    backend = AzureBackend()
    foundation_dir = tmp_path / "infra/terraform/foundations/azure-aks"

    class _OutputRunner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            name = argv[-1]
            outputs = {
                "resource_group_name": "openlakeforge-poc-rg",
                "cluster_name": "aks-openlakeforge-poc",
                "acr_login_server": "openlakeforgepoc.azurecr.io",
                "acr_name": "explicitacrname",
            }
            return _ok(outputs[name])

    tools = _toolkit(_OutputRunner())

    facts = backend.resolve_foundation_facts(tools, foundation_terraform_dir=foundation_dir, env={})

    assert facts.azure_acr_name == "explicitacrname"


def test_update_kubeconfig_uses_aks_get_credentials(tmp_path: Path) -> None:
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)
    azure = _Azure()
    backend = AzureBackend(azure)

    backend.update_kubeconfig(tools, _FACTS, kubeconfig_path=tmp_path / "kc.yaml", env={})

    assert azure.calls[0][0] == "kubeconfig"
    assert azure.calls[0][1] == ("aks-openlakeforge-poc",)


def test_registry_login_uses_acr_login_with_acr_name(tmp_path: Path) -> None:
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)
    azure = _Azure()
    backend = AzureBackend(azure)

    backend.registry_login(tools, _FACTS, repository=_FACTS.project_code_repository, env={})

    assert azure.calls[0][0] == "acr"
    assert azure.calls[0][1] == ("openlakeforgepoc",)
    assert next(c for c in runner.calls if c.argv[:2] == ["docker", "login"]).kwargs["input_text"] == "acr-token"


def test_registry_login_derives_acr_name_from_an_overridden_repository(tmp_path: Path) -> None:
    """AZURE_PROJECT_CODE_IMAGE_REPOSITORY
    can point at a different ACR than the foundation's default - the login
    must target *that* registry, matching the AWS backend's equivalent fix,
    not the foundation's `facts.azure_acr_name`.
    """
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)
    azure = _Azure()
    backend = AzureBackend(azure)
    overridden_repository = "otheracr.azurecr.io/shared/project-code"

    backend.registry_login(tools, _FACTS, repository=overridden_repository, env={})

    assert azure.calls[0][1] == ("otheracr",)


def test_registry_login_derives_acr_name_even_when_foundation_facts_have_no_registry(tmp_path: Path) -> None:
    """When registry outputs are absent from the foundation state (see
    resolve_foundation_facts's lenient handling) but an explicit repository
    override is supplied, the login must not depend on `facts.azure_acr_name`
    being resolvable at all.
    """
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)
    azure = _Azure()
    backend = AzureBackend(azure)
    facts_without_registry = FoundationFacts(
        cluster_name="aks-openlakeforge-poc",
        kube_context="aks-openlakeforge-poc",
        project_code_repository="",
        azure_resource_group="openlakeforge-poc-rg",
        azure_acr_name="",
    )

    backend.registry_login(tools, facts_without_registry, repository="otheracr.azurecr.io/shared/project-code", env={})

    assert azure.calls[0][1] == ("otheracr",)


def test_cluster_reachable_refuses_facts_without_a_resource_group() -> None:
    tools = _toolkit(RecordingRunner(_ok()))

    with pytest.raises(DeploymentPreconditionError, match="resource group"):
        AzureBackend(_Azure()).cluster_reachable(tools, replace(_FACTS, azure_resource_group=None), env={})


def test_cluster_reachable_uses_aks_show(tmp_path: Path) -> None:
    runner = RecordingRunner(_fail())
    tools = _toolkit(runner)
    backend = AzureBackend(_Azure(reachable=False))

    reachable = backend.cluster_reachable(tools, _FACTS, env={})

    assert reachable is False


def test_platform_apply_variables_have_no_aws_region(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = AzureBackend()

    variables = backend.platform_apply_variables(config, _FACTS)

    assert "aws_region" not in variables
    assert variables["project_code_image_repository"] == _FACTS.project_code_repository
    assert set(variables.keys()) == {
        "profile_name",
        "observability",
        "bucket_names",
        "ops_bucket_name",
        "shared_namespace",
        "stages",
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
    }


def test_platform_destroy_variables_are_the_four_var_subset(tmp_path: Path) -> None:
    config = _config(tmp_path)
    backend = AzureBackend()

    variables = backend.platform_destroy_variables(config, _FACTS)

    assert set(variables.keys()) == {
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


def test_cleanup_polaris_jobs_before_apply_is_true() -> None:
    assert AzureBackend().cleanup_polaris_jobs_before_apply() is True


def test_forward_base_targets_include_seaweedfs_polaris_and_trino() -> None:
    targets = AzureBackend().forward_base_targets()

    assert [t.label for t in targets] == ["seaweedfs-s3", "polaris", "trino"]


def test_artifact_transport_is_port_forward() -> None:
    assert AzureBackend().artifact_transport() == "port-forward"


def test_preflight_wraps_account_show_failure() -> None:
    tools = _toolkit(_RaisingRunner())
    backend = AzureBackend(_Azure(fail_account=True))

    with pytest.raises(DeploymentPreconditionError, match="olf infra auth login"):
        backend.preflight(tools, env={})


def test_profile_tags_reach_the_foundation_as_a_map_and_absent_tags_pass_none(tmp_path: Path) -> None:
    plain = _config(tmp_path)
    tagged = with_tags(plain, {"owner": "data-platform", "cost-center": "4410"})

    assert "tags" not in AzureBackend().foundation_apply_variables(plain, _VM)
    variables = AzureBackend().foundation_apply_variables(tagged, _VM)
    assert json.loads(variables["tags"]) == {"owner": "data-platform", "cost-center": "4410"}


def test_resource_group_is_refused_when_neither_the_profile_nor_tfvars_names_one(tmp_path: Path) -> None:
    with pytest.raises(DeploymentPreconditionError, match=r"spec\.provider\.account\.resource_group"):
        AzureBackend().foundation_apply_variables(_config(tmp_path, group=None), _VM)


def test_resource_group_from_tfvars_alone_keeps_todays_variables(tmp_path: Path) -> None:
    _write_tfvars(tmp_path, 'resource_group_name = "rg-tfvars"\ncreate_resource_group = true\n')

    variables = AzureBackend().foundation_apply_variables(_config(tmp_path, group=None), _VM)

    assert "resource_group_name" not in variables
    assert "create_resource_group" not in variables


def test_resource_group_that_differs_from_tfvars_is_refused_naming_both(tmp_path: Path) -> None:
    _write_tfvars(tmp_path, 'resource_group_name = "rg-tfvars"\n')

    with pytest.raises(DeploymentPreconditionError, match=r"'rg-olf'.*'rg-tfvars'"):
        AzureBackend().foundation_apply_variables(_config(tmp_path), _VM)


def test_create_resource_group_true_reaches_the_foundation(tmp_path: Path) -> None:
    variables = AzureBackend().foundation_apply_variables(_config(tmp_path, create=True), _VM)

    assert variables["create_resource_group"] == "true"


def test_node_vm_size_comes_from_the_environment_and_is_refused_when_nothing_sets_it(tmp_path: Path) -> None:
    config = _config(tmp_path)

    assert AzureBackend().foundation_apply_variables(config, _VM)["node_vm_size"] == "Standard_D4s_v5"
    with pytest.raises(DeploymentPreconditionError, match="AZURE_NODE_VM_SIZE"):
        AzureBackend().foundation_apply_variables(config, {})
    _write_tfvars(tmp_path, 'node_vm_size = "Standard_B2s"\n')
    assert "node_vm_size" not in AzureBackend().foundation_apply_variables(config, {})


class _StateRunner(RecordingRunner):
    """`terraform state show` finds the addresses in `known` and reports every other one as absent."""

    def __init__(self, known: set[str]) -> None:
        super().__init__()
        self.known = known

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if argv[-1] in self.known:
            return _ok()
        return CommandResult(
            argv=(), returncode=1, stdout="", stderr="No instance found for the given address", duration_seconds=0.0
        )


_GROUP = "azurerm_resource_group.this[0]"
_CLUSTER = "azurerm_kubernetes_cluster.this"


@pytest.mark.parametrize(
    ("known", "create", "refused"),
    [
        ({_GROUP, _CLUSTER}, False, True),  # Terraform owns the group, the profile says it does not
        ({_CLUSTER}, True, True),  # the cluster sits in a group Terraform does not own, the profile says it does
        ({_GROUP, _CLUSTER}, True, False),
        ({_CLUSTER}, False, False),
        (set(), True, False),  # a first deploy has no state to compare
        (set(), False, False),
    ],
)
def test_state_guard_refuses_a_create_resource_group_that_disagrees_with_the_state(
    tmp_path: Path, known: set[str], create: bool, refused: bool
) -> None:
    tools = _toolkit(_StateRunner(known))
    config = _config(tmp_path, create=create)

    if refused:
        with pytest.raises(DeploymentPreconditionError, match=r"spec\.provider\.account\.create_resource_group"):
            AzureBackend().check_foundation_state(config, tools, environ=_VM, env={})
    else:
        AzureBackend().check_foundation_state(config, tools, environ=_VM, env={})


def test_indented_tfvars_assignments_are_read(tmp_path: Path) -> None:
    indented = '  resource_group_name = "RG-OLF"\n\tnode_vm_size = "Standard_B2s"\n'
    _write_tfvars(tmp_path, indented + '  location = "westeurope"\n')

    with pytest.raises(DeploymentPreconditionError, match="westeurope"):
        AzureBackend().foundation_apply_variables(_config(tmp_path), {})
    _write_tfvars(tmp_path, indented)
    variables = AzureBackend().foundation_apply_variables(_config(tmp_path), {})
    assert "node_vm_size" not in variables


def test_destroy_is_refused_when_the_state_owns_the_group_and_the_profile_says_it_does_not(tmp_path: Path) -> None:
    from olf.infra.deployment.cloud import foundation

    runner = _StateRunner({_GROUP, _CLUSTER})

    with pytest.raises(DeploymentPreconditionError, match=r"spec\.provider\.account\.create_resource_group"):
        foundation.foundation_down(
            _config(tmp_path, create=False),
            _toolkit(runner),
            AzureBackend(_Azure()),
            environ=_VM,
            env={},
        )

    assert not any("destroy" in call.argv for call in runner.calls)
