"""Topologies, config and command fakes shared by the local deployment and project command tests."""

from __future__ import annotations

import json
from pathlib import Path

from _tooling_support import RecordedCall, RecordingRunner

from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.profile import Provider, resolve_topology, validate_deployment_profile
from olf.common.release._manifest import load_catalog
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit

_FIXTURES = Path(__file__).parents[1] / "fixtures"

_REPO_ROOT = Path(__file__).resolve().parents[4]


_CATALOG = load_catalog(_REPO_ROOT / "release" / "component-catalog.yaml")["components"]["images"]


def _config(tmp_path: Path, *, profile: Profile = Profile.FULL) -> LocalDeploymentConfig:
    context = DeploymentContext.local(repo_root=tmp_path, profile=profile, distribution_root=_REPO_ROOT)
    return LocalDeploymentConfig.from_environment({}, context=context)


def _toolkit(runner: RecordingRunner) -> Toolkit:
    from olf.common.tooling.docker import Docker
    from olf.common.tooling.helm import Helm
    from olf.common.tooling.kind import Kind
    from olf.common.tooling.kubectl import Kubectl
    from olf.common.tooling.terraform import Terraform

    resolver = PathExecutableResolver(
        overrides={t: Path(t) for t in ("terraform", "docker", "kind", "kubectl", "helm")}
    )
    return Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )


class _ScriptedRunner(RecordingRunner):
    def __init__(self, image_already_present: set[str] | None = None) -> None:
        super().__init__()
        self._present = image_already_present or set()

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if argv[1:3] == ["get", "nodes"]:
            return CommandResult(argv=(), returncode=0, stdout="node-a\n", stderr="", duration_seconds=0.0)
        if argv[1:2] == ["version"]:
            return CommandResult(argv=(), returncode=0, stdout="amd64\n", stderr="", duration_seconds=0.0)
        if "inspecti" in argv:
            image = argv[-1]
            ok = image in self._present
            return CommandResult(argv=(), returncode=0 if ok else 1, stdout="", stderr="", duration_seconds=0.0)
        if argv[1:3] == ["image", "inspect"]:
            return CommandResult(argv=(), returncode=1, stdout="", stderr="", duration_seconds=0.0)
        return CommandResult(argv=(), returncode=0, stdout="", stderr="", duration_seconds=0.0)


def _topology(*, dev: bool = True, uat: bool = False, prod: bool = False, analytics: bool = True):
    from olf.common.profile import (
        DeploymentProfile,
        Preset,
        ProviderSpec,
        StageCapabilities,
        StageName,
        StageSpec,
        resolve_topology,
    )

    capabilities = StageCapabilities(analytics=analytics, governance=analytics)
    enabled = {StageName.DEV: dev, StageName.UAT: uat, StageName.PROD: prod}
    return resolve_topology(
        DeploymentProfile(
            name="acme-data",
            provider=ProviderSpec(type=Provider.LOCAL),
            preset=Preset.FULL,
            stages=tuple(
                StageSpec(name=name, enabled=is_enabled, capabilities=capabilities)
                for name, is_enabled in enabled.items()
            ),
        )
    )


def _contract() -> dict:
    return json.loads((_FIXTURES / "local-provider-contracts-v3.json").read_text())


def _contract_topology(contract: dict):
    return resolve_topology(
        validate_deployment_profile(
            {
                "apiVersion": "openlakeforge.io/v1beta1",
                "kind": "DeploymentProfile",
                "metadata": {"name": contract["deployment"]["profile_name"]},
                "spec": {
                    "provider": {"type": "local"},
                    "preset": "full",
                    "access": {"tls": "local-ca"},
                    # Every stage the contract carries: the parser refuses a
                    # topology that does not match the contract's stage set.
                    "stages": {
                        name: {
                            "enabled": True,
                            "capabilities": {
                                "analytics": "reporting" in stage,
                                "governance": "governance" in stage,
                            },
                        }
                        for name, stage in contract["stages"].items()
                    },
                },
            }
        )
    )
