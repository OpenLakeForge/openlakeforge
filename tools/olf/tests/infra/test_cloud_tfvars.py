"""Cloud Terraform variables files are refused, not read: the profile and the environment carry every setting."""

from __future__ import annotations

from pathlib import Path

import pytest
from _cloud_support import FakeCloudBackend
from _tooling_support import RecordingRunner

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.provider import CloudProvider
from olf.infra.deployment.cloud.tfvars import require_no_legacy_tfvars
from olf.infra.deployment.engine import DeploymentPhase

_TOOLS = ("terraform", "docker", "kind", "kubectl", "helm")


def _context(provider: str, tmp_path: Path) -> DeploymentContext:
    return getattr(DeploymentContext, provider)(repo_root=tmp_path)


def _refusal(provider: str, tmp_path: Path, environ: dict[str, str], var_file: Path | None = None) -> str:
    config = CloudDeploymentConfig.from_environment(environ, context=_context(provider, tmp_path), var_file=var_file)
    with pytest.raises(DeploymentPreconditionError) as excinfo:
        require_no_legacy_tfvars(config.terraform.legacy_tfvars)
    return str(excinfo.value)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(("provider", "variable"), [("aws", "AWS_TFVARS_FILE"), ("azure", "AZURE_TFVARS_FILE")])
def test_the_environment_variable_is_refused_even_when_the_file_is_missing(
    provider: str, variable: str, tmp_path: Path
) -> None:
    message = _refusal(provider, tmp_path, {variable: "missing.tfvars"})

    assert variable in message
    assert "no longer read" in message


@pytest.mark.parametrize("provider", ["aws", "azure", "scaleway", "ovhcloud"])
def test_var_file_on_a_cloud_provider_is_refused(provider: str, tmp_path: Path) -> None:
    assert "--var-file" in _refusal(provider, tmp_path, {}, var_file=_write(tmp_path / "x.tfvars", ""))


@pytest.mark.parametrize(
    ("provider", "roots"),
    [
        ("aws", ("foundations/aws-eks", "environments/aws-poc")),
        ("azure", ("foundations/azure-aks",)),
    ],
)
def test_a_default_sandbox_tfvars_is_refused_at_each_old_path(
    provider: str, roots: tuple[str, ...], tmp_path: Path
) -> None:
    for root in roots:
        _write(tmp_path / "infra/terraform" / root / "sandbox.tfvars", "")

    message = _refusal(provider, tmp_path, {})

    assert all(root in message for root in roots)


def test_another_providers_variable_is_not_a_trigger(tmp_path: Path) -> None:
    config = CloudDeploymentConfig.from_environment({"AWS_TFVARS_FILE": "x"}, context=_context("scaleway", tmp_path))

    require_no_legacy_tfvars(config.terraform.legacy_tfvars)


def test_the_message_maps_known_variables_and_lists_the_unsupported_ones(tmp_path: Path) -> None:
    hcl = _write(
        tmp_path / "a.tfvars",
        '  default_tags = {}\npublic_access_cidrs = ["203.0.113.0/24"]\nvpc_cidr = "10.0.0.0/16"\n'
        'rds_instance_class="x"\nsomething_else = 1\n',
    )
    document = _write(tmp_path / "b.tfvars.json", '{"node_vm_size": "Standard_D4s_v5", "acr_sku": "Basic"}')

    message = _refusal("aws", tmp_path, {"AWS_TFVARS_FILE": str(hcl)}, var_file=document)

    assert "default_tags -> spec.provider.tags" in message
    assert "public_access_cidrs -> spec.cluster.api_access_cidrs" in message
    assert "node_vm_size -> spec.cluster.nodes.type" in message
    assert "No longer supported: acr_sku, vpc_cidr, rds_instance_class." in message
    assert "Not read: something_else." in message
    assert "To continue, drop --var-file, unset AWS_TFVARS_FILE, then rerun." in message


def test_a_default_file_is_fixed_by_deleting_it_and_a_flag_by_dropping_it(tmp_path: Path) -> None:
    default = _write(tmp_path / "infra/terraform/foundations/azure-aks/sandbox.tfvars", "")

    assert f"To continue, delete {default}, then rerun." in _refusal("azure", tmp_path, {})


def _recording_toolkit(runner: RecordingRunner) -> Toolkit:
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


def _provider(tmp_path: Path, toolkit: Toolkit) -> CloudProvider:
    environ = {"AWS_TFVARS_FILE": "x.tfvars"}
    config = CloudDeploymentConfig.from_environment(environ, context=_context("aws", tmp_path))
    return CloudProvider.create(config, FakeCloudBackend(scope="aws"), toolkit=toolkit, environ=environ)


def test_deploy_plan_and_destroy_refuse_before_any_terraform_call(tmp_path: Path) -> None:
    runner = RecordingRunner()
    provider = _provider(tmp_path, _recording_toolkit(runner))

    for action in (
        provider.foundation_up,
        provider.foundation_down,
        provider.platform_up,
        provider.platform_down,
        lambda: provider.plan(DeploymentPhase.ALL),
    ):
        with pytest.raises(DeploymentPreconditionError, match="AWS_TFVARS_FILE"):
            action()
    assert runner.calls == []


def test_doctor_reports_the_refusal(tmp_path: Path) -> None:
    provider = _provider(tmp_path, Toolkit.default(overrides={t: Path(t) for t in _TOOLS}))

    report = provider.doctor(DeploymentPhase.FOUNDATION)

    item = next(item for item in report.items if item.name == "aws tfvars files")
    assert not item.ok
    assert "AWS_TFVARS_FILE" in item.detail
