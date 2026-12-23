"""`DeploymentProvider` implementation for the AWS/Azure cloud stack.

Mirrors `olf.infra.deployment.local.provider.LocalProvider`: every method is a
thin delegate into a sibling `olf.infra.deployment.cloud.*` module, so the
granular `--phase` steps and the combined `olf infra deploy`/`olf infra destroy`
verbs share the exact same code path.

The one wrinkle local does not have: `DeploymentContext.kube_context` is
unknown until the foundation's Terraform outputs are read (local's is the
static `kind-<cluster>`), so `foundation_facts` MUST resolve before `env`
is built - `env` bakes `KUBE_CONTEXT` into the command environment via
`DeploymentContext.command_env`, and a context built before `foundation_up`
has run has no `kube_context` to bake in yet. `_base_env` (no kube_context)
is what `foundation_up`/`foundation_down` use instead; every phase after
foundation reads `env`, which resolves `foundation_facts` first.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from olf.common.contract_state import PROVIDER_CONTRACTS_FILE_ENV
from olf.common.deployment.inspection import DoctorItem, DoctorReport, base_report, docker_health
from olf.common.terraform_state import STATE_PROVIDERS, backend_credentials
from olf.common.tooling import docker as docker_tooling
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.backend import CloudBackend, FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.state import init_terraform, local_foundation_state_missing, remote_foundation_missing
from olf.infra.deployment.cloud.tfvars import require_no_legacy_tfvars
from olf.infra.deployment.engine import DeploymentPhase

if TYPE_CHECKING:
    from olf.common.deployment.context import DeploymentContext
    from olf.infra.deployment.status import StatusReport


@dataclass
class CloudProvider:
    config: CloudDeploymentConfig
    backend: CloudBackend
    tools: Toolkit
    _environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    # `<running> -> <pinned>`, set when the last `plan` found a higher pinned `spec.cluster.kubernetes_version`.
    kubernetes_upgrade: str | None = field(default=None, init=False)
    _platform_initialised: bool = field(default=False, init=False, repr=False)

    @classmethod
    def create(
        cls,
        config: CloudDeploymentConfig,
        backend: CloudBackend,
        *,
        toolkit: Toolkit | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> CloudProvider:
        return cls(
            config=config,
            backend=backend,
            tools=toolkit or Toolkit.default(),
            _environ=environ if environ is not None else os.environ,
        )

    @property
    def context(self) -> DeploymentContext:
        return self.config.context

    @cached_property
    def _base_env(self) -> dict[str, str]:
        """Command environment without a resolved `KUBE_CONTEXT` - see module docstring."""
        docker_host = None
        if not self._environ.get("DOCKER_HOST"):
            # See LocalProvider.env: context discovery has to read the caller's
            # Docker config, not the scoped one, which holds no contexts.
            docker_host = self.tools.docker.resolve_current_engine_endpoint(
                env=docker_tooling.ambient_registry_env(self._environ)
            )
        self.config.context.prepare_directories()
        base = self.config.context.command_env(docker_host=docker_host)
        # Terraform receives SDK-mediated credentials only for OLF-managed
        # browser sessions. Ambient SDK/CI credentials retain their normal
        # provider-native behavior.
        from olf.infra.auth import credential_selection_environment, terraform_auth_environment

        command_environment = {
            **base,
            **credential_selection_environment(self.backend.scope, self._environ),
        }
        # Every Terraform command on a remote-state root reads the state, not only init.
        scope = self.backend.scope
        state_keys = backend_credentials(scope, self._environ) if scope in STATE_PROVIDERS else {}
        return {
            **command_environment,
            **state_keys,
            **terraform_auth_environment(self.backend.scope, command_environment),
        }

    @cached_property
    def foundation_facts(self) -> FoundationFacts:
        from olf.infra.deployment.cloud import foundation

        return foundation.require_foundation_facts(self.config, self.tools, self.backend, env=self._base_env)

    @cached_property
    def env(self) -> dict[str, str]:
        """The command environment, with `KUBE_CONTEXT` resolved from the foundation.

        Must not be read before the foundation phase has run.
        """
        facts = self.foundation_facts
        resolved_context = replace(self.context, kube_context=facts.kube_context)
        return resolved_context.command_env(base=self._base_env, docker_host=self._base_env.get("DOCKER_HOST"))

    def foundation_up(self) -> None:
        require_no_legacy_tfvars(self.config.terraform.legacy_tfvars)
        from olf.infra.deployment.cloud import foundation

        foundation.foundation_up(self.config, self.tools, self.backend, environ=self._environ, env=self._base_env)
        self.__dict__.pop("foundation_facts", None)
        self.__dict__.pop("env", None)

    def foundation_down(self, *, force: bool = False) -> None:
        require_no_legacy_tfvars(self.config.terraform.legacy_tfvars)
        from olf.infra.deployment.cloud import foundation

        foundation.foundation_down(
            self.config,
            self.tools,
            self.backend,
            environ=self._environ,
            env=self._base_env,
            force=force or self.config.force_foundation_down,
        )

    def prepare_images(self) -> None:
        """No-op: cloud has no kind-prefetch equivalent. `--phase prefetch` is intentionally inert."""

    def build_project_image(self, *, push: bool = True) -> str:
        """Build and push the project-code image, returning its pushed reference.

        The unmodified example is already published by digest: that reference is the result, with no build.

        `push` is accepted for a uniform provider surface and must stay true: a
        cloud cluster can only pull from its registry, so an unpushed build
        could never be activated.
        """
        from olf.common.deployment.errors import DeploymentPreconditionError
        from olf.infra.deployment.cloud import images

        if self.config.images.project_code_published:
            return self.config.images.project_code_image
        if not push:
            raise DeploymentPreconditionError(
                f"--no-push is not supported for the {self.backend.scope} provider: "
                "the cluster pulls the project-code image from its registry."
            )
        return images.build_and_push_project_code_image(
            self.config, self.tools, self.backend, self.foundation_facts, env=self.env
        )

    def platform_up(self) -> None:
        require_no_legacy_tfvars(self.config.terraform.legacy_tfvars)
        from olf.infra.deployment.cloud import platform

        platform.platform_up(self.config, self.tools, self.backend, self.foundation_facts, env=self.env)
        self._platform_initialised = True

    def init_platform_state(self) -> None:
        """Make the platform state readable on a machine that has not applied or planned it. A contract file, or a
        contract root other than this one, is read as is."""
        platform_dir = self.config.paths.platform_terraform_dir
        selected = self._environ.get("OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR")
        if self._platform_initialised or self._environ.get(PROVIDER_CONTRACTS_FILE_ENV):
            return
        if selected and Path(selected).resolve() != platform_dir.resolve():
            return
        self.config.context.prepare_directories()
        init_terraform(self.config, self.tools, platform_dir, env=self.env)
        self._platform_initialised = True

    def platform_down(self, confirm_empty: Callable[[str], bool] | None = None) -> None:
        require_no_legacy_tfvars(self.config.terraform.legacy_tfvars)
        from olf.common.deployment.errors import DeploymentPreconditionError
        from olf.infra.deployment.cloud import foundation, teardown

        # An earlier destroy that stopped partway left no outputs for `foundation_facts` to read.
        if not foundation.restore_foundation_outputs(
            self.config, self.tools, self.backend, environ=self._environ, env=self._base_env
        ):
            left = self.tools.terraform.state_list(self.config.paths.foundation_terraform_dir, env=self._base_env)
            if left:
                raise DeploymentPreconditionError(
                    f"the {self.backend.scope} cluster is already gone, but the foundation state still holds "
                    f"{', '.join(left)}. Run 'olf infra destroy --provider {self.backend.scope} --phase foundation' "
                    "to remove them. If the platform buckets may still exist, check them first."
                )

        teardown.platform_down(
            self.config, self.tools, self.backend, self.foundation_facts, env=self.env, confirm_empty=confirm_empty
        )

    def artifacts_deploy(self) -> None:
        from olf.common import log
        from olf.infra.deployment.cloud import artifacts
        from olf.infra.deployment.cloud import forward as forward_module

        artifacts.artifacts_deploy(self)
        # Last output of a full deploy, as local's is.
        if message := forward_module.ready_message(self.config):
            log.step(message)

    def status(self) -> StatusReport:
        from olf.infra.deployment.status import collect_status

        facts = self.foundation_facts
        return collect_status(
            self.tools.kubectl,
            namespaces=self.context.owned_namespaces,
            context=facts.kube_context,
            kubeconfig=self.config.paths.kubeconfig_path,
            env=self.env,
        )

    def forward(self) -> None:
        from olf.infra.deployment.cloud import forward as forward_module
        from olf.infra.deployment.portforward import PortForwardSupervisor

        facts = self.foundation_facts
        spec = forward_module.cloud_forward_spec(self.config, self.backend, kube_context=facts.kube_context)
        for target in spec.targets:
            if target.local_port < 1024:
                forward_module.require_bindable(target.local_port)
        for line in spec.banner:
            print(line)
        supervisor = PortForwardSupervisor(self.tools.kubectl, log_prefix=self.config.paths.port_forward_log_prefix)
        supervisor.run(spec, env=self.env)

    def plan(self, phase: DeploymentPhase) -> bool:
        require_no_legacy_tfvars(self.config.terraform.legacy_tfvars)
        from olf.common.deployment.errors import DeploymentPreconditionError
        from olf.infra.deployment.cloud import foundation, platform

        changes = False
        if phase in (DeploymentPhase.ALL, DeploymentPhase.FOUNDATION):
            foundation_dir = self.config.paths.foundation_terraform_dir
            variables = self.backend.foundation_apply_variables(self.config, self._environ)
            init_terraform(self.config, self.tools, foundation_dir, env=self._base_env)
            self.backend.check_foundation_state(self.config, self.tools, environ=self._environ, env=self._base_env)
            self.kubernetes_upgrade = foundation.kubernetes_upgrade(
                self.config, self.tools, self.backend, env=self._base_env
            )
            result = self.tools.terraform.plan(
                foundation_dir,
                variables=variables,
                detailed_exitcode=True,
                env=self._base_env,
            )
            changes = changes or result.returncode == 2
        if phase in (DeploymentPhase.ALL, DeploymentPhase.PLATFORM):
            if local_foundation_state_missing(self.config) or remote_foundation_missing(
                self.config, self.tools, self.backend.foundation_state_resource_addr(), env=self._base_env
            ):
                if phase == DeploymentPhase.PLATFORM:
                    raise DeploymentPreconditionError("foundation state is required before planning the cloud platform")
                return changes
            facts = self.foundation_facts
            platform_dir = self.config.paths.platform_terraform_dir
            platform.prepare_charts(self.config, self.tools, env=self.env)
            init_terraform(self.config, self.tools, platform_dir, env=self.env)
            result = self.tools.terraform.plan(
                platform_dir,
                variables=self.backend.platform_apply_variables(self.config, facts),
                detailed_exitcode=True,
                env=self.env,
            )
            changes = changes or result.returncode == 2
        return changes

    def doctor(self, phase: DeploymentPhase) -> DoctorReport:
        from olf.common.deployment.errors import DeploymentError

        required = ["terraform", "kubectl"]
        if phase in (DeploymentPhase.ALL, DeploymentPhase.PLATFORM):
            required.append("helm")
        needs_docker = phase in (DeploymentPhase.ALL, DeploymentPhase.ARTIFACTS)
        if needs_docker:
            required.append("docker")
        items = base_report(
            project_root=self.config.paths.repo_root,
            distribution_root=self.config.paths.distribution_root,
            tools=self.tools,
            required_tools=required,
        )
        from olf.infra.auth import credential_selection_environment

        # `command_env` scopes DOCKER_CONFIG to an OLF-owned directory, which
        # drops the user's `currentContext`. Resolve the active engine
        # endpoint the same way `_base_env` does, or docker_health reports a
        # non-default context (colima, Rancher Desktop, a remote engine) as
        # unreachable while `olf infra deploy` uses it perfectly well.
        docker_host = None
        if needs_docker and not self._environ.get("DOCKER_HOST"):
            docker_host = self.tools.docker.resolve_current_engine_endpoint(env=dict(self._environ))
        env = self.context.command_env(
            base=credential_selection_environment(self.backend.scope, self._environ),
            docker_host=docker_host,
        )
        if needs_docker:
            items.append(docker_health(self.tools, env=env))
        try:
            self.backend.preflight(self.tools, env=env)
        except Exception as exc:  # provider adapters provide the actionable message
            items.append(DoctorItem(f"{self.backend.scope} authentication", False, str(exc)))
        else:
            items.append(DoctorItem(f"{self.backend.scope} authentication", True, "authenticated"))
        try:
            require_no_legacy_tfvars(self.config.terraform.legacy_tfvars)
        except DeploymentError as exc:
            items.append(DoctorItem(f"{self.backend.scope} tfvars files", False, str(exc)))
        if phase in (DeploymentPhase.PLATFORM, DeploymentPhase.ARTIFACTS):
            detail = str(self.config.paths.foundation_state_path)
            missing = local_foundation_state_missing(self.config)
            try:
                # A remote foundation has no file to look for: ask Terraform, as the plan path does.
                if not missing and remote_foundation_missing(
                    self.config, self.tools, self.backend.foundation_state_resource_addr(), env=self._base_env
                ):
                    missing = True
                    detail = "no foundation in the remote state; run olf infra deploy --phase foundation"
            except DeploymentError as exc:
                missing, detail = True, str(exc)
            items.append(DoctorItem("foundation state", not missing, detail))
        if phase in (DeploymentPhase.ALL, DeploymentPhase.ARTIFACTS):
            from olf.common.contract_state import load_provider_contracts
            from olf.common.provider_contracts import ProviderContractError

            contract_dir = Path(
                self._environ.get("OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR", self.config.paths.platform_terraform_dir)
            ).resolve()
            try:
                # environ=self._environ (not bare os.environ): an installed
                # distribution's platform state lives under OLF_HOME, not
                # next to contract_dir - without the scoped environ here,
                # `terraform output` reads the read-only payload's absent
                # default state and this always reports "unavailable".
                provider_contracts = load_provider_contracts(
                    str(contract_dir), environ=self._environ, resolver=self.tools.resolver
                )
            except ProviderContractError as exc:
                items.append(DoctorItem(f"{self.backend.scope} platform provider contracts", False, str(exc)))
            else:
                detail = str(contract_dir) if provider_contracts is not None else f"unavailable from {contract_dir}"
                items.append(
                    DoctorItem(
                        f"{self.backend.scope} platform provider contracts", provider_contracts is not None, detail
                    )
                )
        return DoctorReport(tuple(items))
