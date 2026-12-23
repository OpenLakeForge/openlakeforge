"""`DeploymentProvider` implementation for the local (kind-based) stack.

Every method is a one-line delegate into a sibling `olf.common.deployment.local.*`
module, so the granular `--phase` steps (`--phase foundation`, etc.)
and the combined `olf infra deploy`/`olf infra destroy` verbs share the exact same code
path - nothing is duplicated between them.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property, wraps
from typing import TYPE_CHECKING, Concatenate

from olf.common import log
from olf.common.deployment.errors import DeploymentError, DeploymentPreconditionError
from olf.common.deployment.inspection import DoctorItem, DoctorReport, base_report, docker_health
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.profile import PUBLIC_EXAMPLE_IMAGE_REPOSITORY
from olf.common.tooling.docker import ambient_registry_env
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.engine import DeploymentPhase

if TYPE_CHECKING:
    from olf.common.deployment.context import DeploymentContext
    from olf.common.profile import GitHubSpec
    from olf.infra.deployment.status import StatusReport
    from olf.infra.github_app import GitHubApp


_UNPULLABLE_IMAGE = (
    "an onprem cluster pulls the project image from a registry, so a local build cannot be used. "
    "Set spec.project.image.repository in the Deployment Profile (or export PROJECT_CODE_IMAGE_REPOSITORY) "
    "to a registry the cluster can pull from."
)


def _auth_off_notes(governance: bool) -> tuple[str, ...]:
    login = " OpenMetadata login: admin@open-metadata.org, password in Secret openmetadata-admin" if governance else ""
    return (f"Authentication is off.{login}",)


def _needs_owned_cluster[**P, R](
    method: Callable[Concatenate[LocalProvider, P], R],
) -> Callable[Concatenate[LocalProvider, P], R]:
    """Refuse a mutating step on a cluster olf did not make: its steps are kind-only and its teardown assumes
    ownership (#802). Every path to a mutation (deploy, destroy, `platform apply`, project deploys) ends in one."""

    @wraps(method)
    def guarded(self: LocalProvider, *args: P.args, **kwargs: P.kwargs) -> R:
        if not self.context.has_foundation:
            raise DeploymentPreconditionError(
                f"provider {self.context.provider.value!r} cannot be deployed to or destroyed yet: the cluster "
                "is yours, and olf's kind-only steps and ownership-safe teardown are tracked in #802. "
                "plan, doctor, status and forward work."
            )
        return method(self, *args, **kwargs)

    return guarded


@dataclass
class LocalProvider:
    config: LocalDeploymentConfig
    tools: Toolkit
    _environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    _github_app: GitHubApp | None = field(default=None, init=False, repr=False)
    _stage_readers: list[tuple[str, str]] = field(default_factory=list, init=False, repr=False)

    @classmethod
    def create(
        cls,
        config: LocalDeploymentConfig,
        *,
        toolkit: Toolkit | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> LocalProvider:

        return cls(
            config=config,
            tools=toolkit or Toolkit.default(),
            _environ=environ if environ is not None else os.environ,
        )

    @property
    def context(self) -> DeploymentContext:
        return self.config.context

    @cached_property
    def env(self) -> dict[str, str]:
        """The command-scoped environment overlay, built once per provider instance.

        Order matters: resolve the ambient Docker context's real engine
        endpoint (only when `DOCKER_HOST` isn't already set) before scoping
        `DOCKER_CONFIG`, so an isolated config can't silently fall back to
        `/var/run/docker.sock`.

        Deliberately built without `self._environ` as `base`: this dict is
        what `ProcessRunner` stores verbatim on `CommandExecutionError` for
        diagnostics, and `ProcessRunner._run_once` already layers it over a
        full `os.environ` snapshot for actual execution - so carrying the
        ambient environment forward here too would only leak arbitrary
        inherited secrets (e.g. `DATABASE_URL`) into failure output without
        changing what a subprocess actually sees.
        """
        docker_host = None
        if not self._environ.get("DOCKER_HOST"):
            # Docker contexts live in the caller's own config; `_environ`
            # already carries the scoped OLF-owned one, which has none. A
            # Rancher Desktop or remote-engine context would otherwise be
            # invisible and every command target the default socket.
            docker_host = self.tools.docker.resolve_current_engine_endpoint(env=ambient_registry_env(self._environ))
        self.context.prepare_directories()
        return self.context.command_env(docker_host=docker_host)

    @_needs_owned_cluster
    def foundation_up(self) -> None:
        from olf.infra.deployment.local import foundation, network_canary

        foundation.foundation_up(self.config, self.tools, env=self.env)
        network_canary.require_policy_enforcement(self.config, self.tools, env=self.env)

    @_needs_owned_cluster
    def foundation_down(self, *, force: bool = False) -> None:
        from olf.common import host_images
        from olf.infra.deployment.local import foundation

        foundation.foundation_down(
            self.config, self.tools, env=self.env, force=force or self.config.force_foundation_down
        )
        host_images.prune(self.config, self.tools, env=self.env)

    @_needs_owned_cluster
    def prepare_images(self) -> None:
        from olf.infra.deployment.local import prefetch

        prefetch.prefetch_images(self.config, self.tools, env=self.env)

    def build_project_image(self, *, push: bool = True) -> str:
        """Build the project-code image, optionally push it, and load it into kind.

        Local has no registry of its own, so a publishable revision depends on
        an external one (GHCR, Docker Hub) named by the profile's
        `spec.project.image.repository`, else `PROJECT_CODE_IMAGE_REPOSITORY`.
        Pushing is what creates the registry digest a promotable revision
        requires. Without it the image is only loaded into kind and the result
        is a `olf.local/project-code@<image ID>` reference: a revision can pin
        it, and it activates on this cluster alone, with pull policy `Never`.

        The unmodified example is already published by digest: that reference is the result, with no build.
        On onprem there is no kind: the image is only a registry reference, pushed and never loaded.
        """
        from olf.common.image_build import build_project_code_image
        from olf.infra.deployment.local import images

        if self.config.images.project_code_published:
            return self.config.images.project_code_image
        if not self.context.has_foundation and (not push or self.config.images.project_code_needs_repository):
            raise DeploymentPreconditionError(_UNPULLABLE_IMAGE)
        if push and self.config.images.project_code_needs_repository:
            raise DeploymentPreconditionError(
                "this project names no image repository, and pushing would overwrite OpenLakeForge's example image "
                f"{self.config.images.project_code_repository}. Set spec.project.image.repository in the "
                "Deployment Profile (or export PROJECT_CODE_IMAGE_REPOSITORY), or pass --no-push."
            )
        image = build_project_code_image(self.config, self.tools, env=self.env)
        if not push:
            return images.load_local_image_into_kind(image, self.config, self.tools, env=self.env)
        log.step(f"Pushing project-code image: {image}")
        self.tools.docker.push(image, env=ambient_registry_env(self.env), retry_policy=self.config.images.push_retry)
        if self.context.has_foundation:
            images.load_image_into_kind(image, self.config, self.tools, env=self.env)
        return image

    def _unpullable_image_reason(self) -> str | None:
        """Why `artifacts_deploy` could not give an onprem cluster an image, known before anything is applied."""
        images = self.config.images
        # The public example repository is the one `artifacts_deploy` never pushes to.
        unpushed = images.project_code_repository == PUBLIC_EXAMPLE_IMAGE_REPOSITORY
        if self.context.has_foundation or images.project_code_published or not unpushed:
            return None
        return _UNPULLABLE_IMAGE

    def require_pullable_image(self) -> None:
        if reason := self._unpullable_image_reason():
            raise DeploymentPreconditionError(reason)

    def before_deploy(self) -> None:
        """Run the GitHub manifest flow now, while the operator is still at the terminal. The credentials stay in
        this object until `platform_up` writes the Secret."""
        from olf.infra import github_app
        from olf.infra.deployment.local import platform

        if self._github_app is None and platform.github_connect_needed(self.config, self.tools, env=self.env):
            try:
                self._github_app = github_app.create_app(self.context)
            except github_app.GitHubConnectError as exc:
                raise DeploymentPreconditionError(str(exc)) from exc

    def platform_up(self) -> None:
        from olf.infra.deployment.local import platform

        if self.config.paths.foundation_state_path.is_file():  # else platform_up refuses; do not spend the App first
            self.before_deploy()
        self._stage_readers = platform.platform_up(self.config, self.tools, env=self.env, github_app=self._github_app)

    def after_bootstrap(self) -> None:
        """Finish a rotation of the customer's S3 key: the platform phase succeeds only once its readers run on it."""
        from olf.infra.deployment.local import external_store

        external_store.wait_for_readers(self.config, self.tools, self._stage_readers, env=self.env)

    def platform_down(self, confirm_empty: Callable[[str], bool] | None = None) -> None:  # no cloud buckets here
        from olf.infra.deployment.local import teardown

        teardown.platform_down(self.config, self.tools, env=self.env)

    def artifacts_deploy(self) -> None:
        from olf.infra.deployment.local import artifacts

        artifacts.artifacts_deploy(self)
        self._log_sign_in_steps()

    def _log_sign_in_steps(self) -> None:
        # Last output of a full deploy, so the install step is not buried under the artifacts phase.
        topology = self.context.topology
        if topology.access is None:
            return
        scheme = "http" if topology.access.tls == "none" else "https"
        log.step(f"OpenLakeForge is ready: {scheme}://{topology.access.base_domain}")
        if topology.identity and topology.identity.github:
            self._log_github_install(topology.identity.github)

    def _log_github_install(self, github: GitHubSpec) -> None:
        from olf.infra import github_app
        from olf.infra.deployment.local import platform

        secret = platform.read_github_app_secret(self.config, self.tools, env=self.env)
        if "app-id" not in secret:
            return  # a hand-made OAuth App, or a Secret from before app-id was stored: nothing to check or link
        host = github.host or "github.com"
        installed = github_app.app_installed(
            host=host, organization=github.organization, app_id=secret["app-id"], pem=secret["private-key"]
        )
        if installed:
            log.info(f"GitHub App installed on {github.organization}")
        else:
            link = github_app.install_url(host, secret["app-slug"])
            qualifier = "" if installed is False else " (if not installed; GitHub could not confirm)"
            log.info(f"Install the GitHub App on {github.organization}{qualifier}: {link}")

    def status(self) -> StatusReport:
        from olf.common.provider_contracts import ProviderContractError
        from olf.infra.access import contract_access
        from olf.infra.deployment.status import collect_status

        try:
            urls = contract_access(self._contracts()).get("routes")
        except (ProviderContractError, DeploymentError) as exc:
            log.warn(f"no service URLs: {exc}")
            urls = None
        return collect_status(
            self.tools.kubectl,
            namespaces=(
                self.context.shared_namespace,
                *(self.context.namespace_for(stage) for stage in self.context.enabled_stages),
            ),
            context=self.config.kube_context,
            kubeconfig=self.config.paths.kubeconfig_path,
            env=self.env,
            urls=urls,
            certificates=self.context.topology.access is not None,  # a quickstart has no cert-manager
            # Authentication off (ADR 0014): Superset opens as Admin, but OpenMetadata has no anonymous mode.
            notes=() if self.context.topology.identity else _auth_off_notes(self.config.features.governance_enabled),
        )

    def _contracts(self) -> dict | None:
        from olf.common.contract_state import contract_terraform_dir, load_provider_contracts
        from olf.infra.deployment.local.platform import ensure_staged_platform

        ensure_staged_platform(self.config, self.tools, env=self.env, environ=self._environ)

        # environ=self._environ (not bare os.environ): an installed
        # distribution's platform state lives under OLF_HOME, not next to
        # the contract dir - without the scoped environ here, `terraform
        # output` reads the read-only payload's absent default state and
        # this always reports "unavailable".
        contract_dir = contract_terraform_dir(self._environ, self.config.paths.platform_terraform_dir)
        return load_provider_contracts(str(contract_dir), environ=self._environ, resolver=self.tools.resolver)

    def forward(self) -> None:
        from olf.infra.deployment.local import forward as forward_module
        from olf.infra.deployment.portforward import PortForwardSupervisor

        spec = forward_module.local_forward_spec(self.config, self.tools, env=self.env)
        for line in spec.banner:
            print(line)
        supervisor = PortForwardSupervisor(self.tools.kubectl, log_prefix=self.config.paths.port_forward_log_prefix)
        supervisor.run(spec, env=self.env)

    def plan(self, phase: DeploymentPhase) -> bool:
        from olf.infra.deployment.local import foundation, platform

        self._require_phase_exists(phase)
        changes = False
        if self.context.has_foundation and phase in (DeploymentPhase.ALL, DeploymentPhase.FOUNDATION):
            self.context.prepare_directories()
            self.tools.terraform.init(self.config.paths.foundation_terraform_dir, env=self.env)
            result = self.tools.terraform.plan(
                self.config.paths.foundation_terraform_dir,
                variables=foundation.foundation_apply_variables(self.config, self.tools),
                detailed_exitcode=True,
                env=self.env,
            )
            changes = changes or result.returncode == 2
        if phase in (DeploymentPhase.ALL, DeploymentPhase.PLATFORM):
            if self.context.has_foundation and not self.config.paths.foundation_state_path.is_file():
                if phase == DeploymentPhase.PLATFORM:
                    raise DeploymentPreconditionError("foundation state is required before planning the local platform")
                return changes
            platform.prepare_charts(self.config, self.tools, env=self.env)
            platform.init_platform(self.config, self.tools, env=self.env)
            result = self.tools.terraform.plan(
                self.config.paths.platform_terraform_dir,
                var_files=platform.platform_var_files(self.config),
                variables=platform.platform_apply_variables(self.config),
                detailed_exitcode=True,
                env=self.env,
            )
            changes = changes or result.returncode == 2
        return changes

    def _require_phase_exists(self, phase: DeploymentPhase) -> None:
        if not self.context.has_foundation and phase in (DeploymentPhase.FOUNDATION, DeploymentPhase.PREFETCH):
            raise DeploymentPreconditionError(
                f"--phase {phase.value} does not exist for provider 'onprem': the cluster is yours, "
                "olf runs only the platform and artifacts phases"
            )

    def _kube_context_item(self) -> DoctorItem:
        from olf.common.deployment.errors import ToolingError

        try:
            self.tools.kubectl.require_context_reachable(
                self.config.kube_context, kubeconfig=self.config.paths.kubeconfig_path, env=self.env
            )
        # Includes a missing or failing kubectl, so the report still prints and says why.
        except ToolingError as exc:
            return DoctorItem("kube context", False, str(exc))
        return DoctorItem("kube context", True, self.config.kube_context)

    def doctor(self, phase: DeploymentPhase) -> DoctorReport:
        self._require_phase_exists(phase)
        has_foundation = self.context.has_foundation
        required = ["terraform", "kubectl", *(["docker", "kind"] if has_foundation else [])]
        if phase in (DeploymentPhase.ALL, DeploymentPhase.PLATFORM):
            required.append("helm")
        items = base_report(
            project_root=self.config.paths.repo_root,
            distribution_root=self.config.paths.distribution_root,
            tools=self.tools,
            required_tools=required,
        )
        if not has_foundation:
            items.append(self._kube_context_item())
        else:
            # See the cloud provider's doctor: a scoped DOCKER_CONFIG loses the
            # user's `currentContext`, so resolve the active engine endpoint or a
            # non-default context is falsely reported unreachable.
            docker_host = None
            if not self._environ.get("DOCKER_HOST"):
                docker_host = self.tools.docker.resolve_current_engine_endpoint(env=dict(self._environ))
            items.append(docker_health(self.tools, env=self.context.command_env(docker_host=docker_host)))
            from olf.infra.deployment.local import wsl_clock

            if wsl_clock.is_wsl():
                problem = wsl_clock.competing_time_sync()
                items.append(DoctorItem("WSL clock", True, problem or "one time source (Hyper-V)"))
        if phase in (DeploymentPhase.ALL, DeploymentPhase.PLATFORM):
            tfvars = self.config.terraform.var_file
            if tfvars is not None:
                items.append(DoctorItem("local platform tfvars", tfvars.is_file(), str(tfvars)))
        if self.context.topology.storage_endpoint is not None:
            from olf.infra.deployment.local import external_store

            items.append(DoctorItem("object-store retention", True, external_store.retention_rules(self.config)))
        if has_foundation and phase in (DeploymentPhase.PLATFORM, DeploymentPhase.ARTIFACTS):
            items.append(
                DoctorItem(
                    "foundation state",
                    self.config.paths.foundation_state_path.is_file(),
                    str(self.config.paths.foundation_state_path),
                )
            )
        if not has_foundation and phase in (DeploymentPhase.ALL, DeploymentPhase.ARTIFACTS):
            reason = self._unpullable_image_reason()
            items.append(DoctorItem("project image", reason is None, reason or self.config.images.project_code_image))
        # Onprem has no foundation to apply first, so the platform phase of `all` creates what this reads.
        if phase == DeploymentPhase.ARTIFACTS or (phase == DeploymentPhase.ALL and has_foundation):
            from olf.common.contract_state import contract_terraform_dir
            from olf.common.provider_contracts import ProviderContractError

            contract_dir = contract_terraform_dir(self._environ, self.config.paths.platform_terraform_dir)
            try:
                provider_contracts = self._contracts()
            except (ProviderContractError, DeploymentError) as exc:  # incl. a failed backend preparation
                items.append(DoctorItem("platform provider contracts", False, str(exc)))
            else:
                detail = str(contract_dir) if provider_contracts is not None else f"unavailable from {contract_dir}"
                items.append(DoctorItem("platform provider contracts", provider_contracts is not None, detail))
        return DoctorReport(tuple(items))
