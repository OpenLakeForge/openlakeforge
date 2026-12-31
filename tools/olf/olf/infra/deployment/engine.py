"""Provider-neutral deployment orchestration seam.

`DeploymentEngine` sequences a `DeploymentProvider`'s lifecycle steps in the
order ADR 0002 requires (foundation -> platform -> dynamic artifacts, never
the other way around). `build_provider` is the single seam that
dispatches on `context.provider` - nothing provider-specific otherwise
belongs in this module.
"""

from __future__ import annotations

import os
import platform
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeGuard

from olf.common import log
from olf.common.capacity import check_cloud, check_local, compute_capacity, node_pool
from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError, UnsupportedProviderError
from olf.common.deployment.inspection import DoctorReport, project_not_runnable_reason
from olf.common.node_sizes import resolve_nodes
from olf.common.profile import Provider, QueryEngine
from olf.common.provider_traits import PROVIDER_TRAITS, provider_traits
from olf.common.release._readiness import pending_image_source
from olf.common.source_images import require_published
from olf.common.tooling.toolkit import Toolkit

if TYPE_CHECKING:
    from olf.common.deployment.charts import ChartSetting
    from olf.common.deployment.context import DeploymentPaths
    from olf.common.deployment.local.config import LocalDeploymentConfig
    from olf.common.tooling.retry import RetryPolicy
    from olf.infra.deployment.cloud.backend import CloudBackend, FoundationFacts
    from olf.infra.deployment.cloud.config import CloudDeploymentConfig
    from olf.infra.deployment.status import StatusReport


class DeploymentPhase(StrEnum):
    ALL = "all"
    FOUNDATION = "foundation"
    PREFETCH = "prefetch"
    PLATFORM = "platform"
    ARTIFACTS = "artifacts"


class ChartCatalog(Protocol):
    """A resolved chart per name, however a provider stores them."""

    def __getitem__(self, name: str) -> ChartSetting: ...


class TerraformSurface(Protocol):
    """The platform apply settings shared callers read.

    Only the retry policy: `var_file` is provider-specific (Azure's platform
    root must never be handed one; see `cloud.config.CloudTerraformSettings`).
    """

    @property
    def apply_retry(self) -> RetryPolicy: ...


class DeploymentConfig(Protocol):
    """The resolved settings every provider carries, as shared code reads them.

    `LocalDeploymentConfig` and `CloudDeploymentConfig` diverge on purpose --
    a kind cluster and an image platform have no counterpart on the other
    side. This is the intersection provider-neutral callers actually use, so
    they can go through `DeploymentProvider.config` instead of reaching into
    whichever concrete config happens to be behind it. Members are read-only
    properties because the concrete settings types are narrower than the
    surface named here.
    """

    @property
    def context(self) -> DeploymentContext: ...
    @property
    def paths(self) -> DeploymentPaths: ...
    @property
    def charts(self) -> ChartCatalog: ...
    @property
    def terraform(self) -> TerraformSurface: ...


class DeploymentProvider(Protocol):
    """A provider's granular lifecycle operations.

    Each method is the shared, directly-callable primitive behind both the
    combined `olf infra deploy`/`olf infra destroy` verbs and the granular
    `--phase foundation`, `--phase platform`, ... selections - nothing is
    duplicated between the two call paths.
    """

    # Stage activation (`olf.infra.deployment.activation`) drives Helm and Docker
    # through the provider instead of building its own toolkit, so the toolkit
    # is part of what a provider promises its callers. Leaving it off meant
    # every shared caller reached past this Protocol into the concrete
    # provider, and the contract stopped describing what callers actually use.
    tools: Toolkit

    # Read-only properties: adapters cannot set these (a cloud `env` needs the foundation outputs first), so
    # settable attributes would leave no adapter satisfying this Protocol.
    @property
    def context(self) -> DeploymentContext: ...
    @property
    def config(self) -> DeploymentConfig: ...
    @property
    def env(self) -> Mapping[str, str]: ...

    def foundation_up(self) -> None: ...
    def foundation_down(self, *, force: bool = False) -> None: ...
    def prepare_images(self) -> None: ...
    def build_project_image(self, *, push: bool = True) -> str: ...
    def platform_up(self) -> None: ...
    def platform_down(self, confirm_empty: Callable[[str], bool] | None = None) -> None: ...
    def artifacts_deploy(self) -> None: ...
    def status(self) -> StatusReport: ...
    def forward(self) -> None: ...
    def plan(self, phase: DeploymentPhase) -> bool: ...
    def doctor(self, phase: DeploymentPhase) -> DoctorReport: ...


class CloudDeploymentProvider(DeploymentProvider, Protocol):
    backend: CloudBackend

    @property
    def config(self) -> CloudDeploymentConfig: ...
    @property
    def foundation_facts(self) -> FoundationFacts: ...


class LocalDeploymentProvider(DeploymentProvider, Protocol):
    @property
    def config(self) -> LocalDeploymentConfig: ...


def is_cloud_provider(provider: DeploymentProvider) -> TypeGuard[CloudDeploymentProvider]:
    return provider_traits(provider.context.provider).cloud


def is_local_provider(provider: DeploymentProvider) -> TypeGuard[LocalDeploymentProvider]:
    return provider.context.provider in (Provider.LOCAL, Provider.ONPREM)


@dataclass
class DeploymentEngine:
    """Sequences a provider's lifecycle steps for a given phase."""

    provider: DeploymentProvider
    _phase_deploy_order: tuple[DeploymentPhase, ...] = field(
        default=(
            DeploymentPhase.FOUNDATION,
            DeploymentPhase.PREFETCH,
            DeploymentPhase.PLATFORM,
            DeploymentPhase.ARTIFACTS,
        ),
        init=False,
        repr=False,
    )

    def deploy(self, phase: DeploymentPhase = DeploymentPhase.ALL) -> None:
        self._require_vended_storage()
        if phase in (DeploymentPhase.ALL, DeploymentPhase.FOUNDATION, DeploymentPhase.PLATFORM):
            self._require_capacity()
        if phase in (DeploymentPhase.ALL, DeploymentPhase.PLATFORM):
            self.require_current_superset_image()
            self.require_published_platform_api_image()
        if phase in (DeploymentPhase.ALL, DeploymentPhase.ARTIFACTS):
            self._require_runnable_project()
            if require_image := getattr(self.provider, "require_pullable_image", None):
                require_image()  # onprem only: refused here, not after the platform is applied
        phases = self._phase_deploy_order if phase == DeploymentPhase.ALL else (phase,)
        if phase == DeploymentPhase.ALL and not self.provider.context.has_foundation:  # the cluster is the operator's
            skipped = (DeploymentPhase.FOUNDATION, DeploymentPhase.PREFETCH)
            phases = tuple(step for step in phases if step not in skipped)
        if phase == DeploymentPhase.ALL and (before := getattr(self.provider, "before_deploy", None)):
            before()  # interactive questions go first, so the long deploy that follows runs unattended
        for step in phases:
            self._deploy_step(step)

    def destroy(
        self,
        phase: DeploymentPhase = DeploymentPhase.ALL,
        *,
        force: bool = False,
        confirm_empty: Callable[[str], bool] | None = None,
    ) -> None:
        """`confirm_empty` answers whether a cloud destroy may empty its buckets; None refuses to when any hold data."""
        if phase == DeploymentPhase.ALL:
            self.provider.platform_down(confirm_empty)
            if self.provider.context.has_foundation:  # onprem: the cluster is the customer's
                self.provider.foundation_down(force=force)
            return
        if phase == DeploymentPhase.PLATFORM:
            self.provider.platform_down(confirm_empty)
            return
        if phase == DeploymentPhase.FOUNDATION:
            self.provider.foundation_down(force=force)
            return
        raise ValueError(f"destroy does not support phase {phase!r}")

    def status(self) -> StatusReport:
        return self.provider.status()

    def forward(self) -> None:
        self.provider.forward()

    def plan(self, phase: DeploymentPhase = DeploymentPhase.ALL) -> bool:
        """Plan supported static phases and return whether Terraform found changes."""
        self._require_vended_storage()
        self._require_capacity()
        return self.provider.plan(phase)

    def doctor(self, phase: DeploymentPhase = DeploymentPhase.ALL) -> DoctorReport:
        return self.provider.doctor(phase)

    @property
    def kubernetes_upgrade(self) -> str | None:
        """`<running> -> <pinned>` when the last cloud `plan` found a higher pinned Kubernetes minor."""
        return getattr(self.provider, "kubernetes_upgrade", None)

    def _deploy_step(self, phase: DeploymentPhase) -> None:
        if phase == DeploymentPhase.FOUNDATION:
            self.provider.foundation_up()
        elif phase == DeploymentPhase.PREFETCH:
            self.provider.prepare_images()
        elif phase == DeploymentPhase.PLATFORM:
            from olf.infra.deployment.governance import bootstrap_openmetadata, bootstrap_polaris

            self.provider.platform_up()
            bootstrap_polaris(self.provider)
            # Before the artifacts phase: deploy-metadata logs in with the credentials it creates.
            bootstrap_openmetadata(self.provider)
            if after := getattr(self.provider, "after_bootstrap", None):
                after()  # waits on pods that start only with the Secrets the bootstraps write
        elif phase == DeploymentPhase.ARTIFACTS:
            self.provider.artifacts_deploy()
        else:
            raise ValueError(f"deploy does not support phase {phase!r}")

    def _require_capacity(self) -> None:
        """Refuse before anything is created a profile whose requests Docker or the cloud pool cannot hold."""
        context = self.provider.context
        tools = getattr(self.provider, "tools", None)
        if tools is None or context.provider is Provider.ONPREM:  # the operator's cluster: nothing to compare with
            return
        root, topology = context.paths.distribution_root, context.topology
        requested = compute_capacity(root, topology)
        if context.provider is Provider.LOCAL:
            host = tools.docker.host_capacity(env=self.provider.env)
            if host is None:
                log.warn("capacity not checked: `docker info` did not report Docker's CPUs and memory")
                return
            verdict = check_local(requested, cpu=host[0] * 1000, memory=host[1])
        elif pool := node_pool(root, topology):
            disk = resolve_nodes(root, topology).get("disk_gb")
            verdict = check_cloud(requested, topology, pool, disk_gb=None if disk is None else disk.value)
        else:
            log.warn("capacity not checked: no spec.cluster.nodes.type names what the nodes hold")
            return
        for warning in verdict.warnings:
            log.warn(f"capacity: {warning}")
        if verdict.errors:
            raise DeploymentPreconditionError("the profile does not fit:\n  " + "\n  ".join(verdict.errors))

    def _require_vended_storage(self) -> None:
        """Refuse before anything changes: DuckDB without sign-in, or on a store that cannot vend credentials."""
        from olf.infra.deployment.activation import require_vended_storage_in_profile

        topology = self.provider.context.topology
        if topology.query_engine is QueryEngine.DUCKDB and (
            topology.identity is None or topology.identity.issuer != "github"
        ):
            # The stage gateway checks each person's Dex token (ADR 0026 D8), and person queries need the Dex issuer.
            raise DeploymentPreconditionError(
                "spec.query.engine 'duckdb' needs spec.identity.issuer 'github': people sign in through Dex to query"
            )
        require_vended_storage_in_profile(topology)

    def require_current_superset_image(self) -> None:
        """A source checkout with an unpublished images/superset must not run the older pinned image."""
        context = self.provider.context
        if context.paths.installed or not pending_image_source(context.paths.distribution_root, "superset"):
            return
        if not context.platform_features.analytics_enabled:
            return
        provider = self.provider
        kind = False
        if is_local_provider(provider) and context.has_foundation:
            kind = True
            arch = provider.tools.docker.server_arch(env=provider.env) or platform.machine()
            if provider.config.images.builds_superset(arch):
                return
        remedy = (
            "set BUILD_SUPERSET_IMAGE=true to build it from this checkout"
            if kind
            else "only a kind deploy can build it (BUILD_SUPERSET_IMAGE=true), so deploy a published release here"
        )
        raise DeploymentPreconditionError(
            "images/superset has changes that no published image holds "
            f"(components.image_sources_pending.superset in release/component-catalog.yaml); {remedy}."
        )

    def require_published_platform_api_image(self) -> None:
        """A source checkout deploys the image main publishes for its sources: refuse before any apply without it."""
        if resolve := getattr(self.provider, "platform_api_image", None):
            require_published(resolve())

    def _require_runnable_project(self) -> None:
        """Fail before a dynamic-artifact deploy mutates anything.

        Only ARTIFACTS (and ALL) needs a runnable project; foundation and platform stay descriptor-free (ADR 0002)."""
        reason = project_not_runnable_reason(self.provider.context.paths.repo_root)
        if reason is not None:
            raise DeploymentPreconditionError(f"project is not runnable: {reason}")


def _aws_backend(environ: Mapping[str, str]) -> CloudBackend:
    from olf.infra.deployment.cloud.aws import AwsBackend

    return AwsBackend()


def _azure_backend(environ: Mapping[str, str]) -> CloudBackend:
    from olf.infra.deployment.cloud.azure import AzureBackend

    return AzureBackend()


def _scaleway_backend(environ: Mapping[str, str]) -> CloudBackend:
    from olf.infra.deployment.cloud.scaleway import ScalewayBackend

    return ScalewayBackend(environ)


def _ovhcloud_backend(environ: Mapping[str, str]) -> CloudBackend:
    from olf.infra.deployment.cloud.ovhcloud import OvhcloudBackend

    return OvhcloudBackend(environ)


_CLOUD_BACKENDS: dict[Provider, Callable[[Mapping[str, str]], CloudBackend]] = {
    Provider.OVHCLOUD: _ovhcloud_backend,
    Provider.AWS: _aws_backend,
    Provider.AZURE: _azure_backend,
    Provider.SCALEWAY: _scaleway_backend,
}


def build_provider(
    context: DeploymentContext,
    *,
    toolkit: Toolkit | None = None,
    environ: Mapping[str, str] | None = None,
    var_file: Path | None = None,
) -> DeploymentProvider:
    """Build the `DeploymentProvider` for `context.provider`."""
    if context.provider in (Provider.LOCAL, Provider.ONPREM):
        from olf.common.deployment.local.config import LocalDeploymentConfig
        from olf.infra.deployment.local.provider import LocalProvider

        local_config = LocalDeploymentConfig.from_environment(environ or {}, context=context, var_file=var_file)
        return LocalProvider.create(local_config, toolkit=toolkit, environ=environ)

    traits = PROVIDER_TRAITS.get(context.provider)
    if traits is not None and traits.cloud:
        from olf.common.terraform_state import with_account
        from olf.infra.deployment.cloud.config import CloudDeploymentConfig
        from olf.infra.deployment.cloud.provider import CloudProvider

        # The one place the profile's cloud project meets the environment: the provider and its backend both
        # read this mapping, so no call site resolves the project again.
        resolved = with_account(context.provider.value, context.topology.account, environ or os.environ)
        cloud_config = CloudDeploymentConfig.from_environment(environ or {}, context=context, var_file=var_file)
        backend = _CLOUD_BACKENDS[context.provider](resolved)
        return CloudProvider.create(cloud_config, backend, toolkit=toolkit, environ=resolved)

    raise UnsupportedProviderError(f"provider {context.provider!r} is not supported")
