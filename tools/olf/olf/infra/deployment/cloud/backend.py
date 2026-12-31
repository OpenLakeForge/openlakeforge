"""The `CloudBackend` seam: everything genuinely different between AWS and Azure.

`cloud/foundation.py`, `cloud/platform.py`, `cloud/images.py`,
`cloud/artifacts.py`, `cloud/teardown.py`, and `cloud/forward.py` implement
the shared lifecycle - identical Terraform init/apply/import/destroy,
namespace adoption, chart caching, and artifact-deployment ordering between
AWS and Azure - and call out to a `CloudBackend` for the handful of things
that are not shared: foundation Terraform variables, kubeconfig population,
registry login, and the default project-code image repository. `cloud/aws.py`/`cloud/azure.py` provide the two
concrete implementations.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.profile import KUBERNETES_LATEST
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.portforward import ForwardTarget


def output_raw_or_empty(tools: Toolkit, terraform_dir: Path, name: str, *, env: Mapping[str, str]) -> str:
    """`terraform output -raw`, with a missing output as absent.

    Only for optional registry outputs; cluster-identity outputs use `output_raw` and stay required."""
    try:
        return tools.terraform.output_raw(terraform_dir, name, env=env)
    except CommandExecutionError:
        return ""


def pinned_kubernetes_version(config: CloudDeploymentConfig) -> dict[str, str]:
    """The foundation's `kubernetes_version` variable, only when the profile pins a minor: `latest` leaves every
    foundation on its own default, so a profile without the field renders as before."""
    version = config.context.topology.kubernetes_version
    return {} if version == KUBERNETES_LATEST else {"kubernetes_version": version}


def refuse_node_variables(environ: Mapping[str, str], fields: Mapping[str, str]) -> None:
    """The node pool variables olf used to read, refused with the profile field that replaced each (ADR 0011 D13).
    Apply and plan only: a leftover variable never blocks a destroy."""
    found = [
        f"{name} (set spec.cluster.nodes.{field} in the profile)" for name, field in fields.items() if environ.get(name)
    ]
    if found:
        raise DeploymentPreconditionError(f"Variables olf no longer reads: {'; '.join(found)}. Unset them, then rerun.")


def require_api_access(config: CloudDeploymentConfig) -> None:
    """AWS and Azure take the Kubernetes API allowlist with no default, so the profile must set it."""
    if not config.context.topology.api_access_cidrs:
        raise DeploymentPreconditionError(
            "The Kubernetes API allowlist is required: set spec.cluster.api_access_cidrs in the profile to the "
            "addresses olf and kubectl run from."
        )


def api_access_variables(config: CloudDeploymentConfig, name: str = "api_access_cidrs") -> dict[str, str]:
    """The profile's `api_access_cidrs` as the foundation's list variable `name`; absent passes nothing, so a profile
    without the field renders as before."""
    cidrs = config.context.topology.api_access_cidrs
    return {name: json.dumps(list(cidrs))} if cidrs else {}


@dataclass(frozen=True)
class FoundationFacts:
    """Cluster identity and registry endpoints, known only after `foundation_up`.

    `DeploymentContext.kube_context` is empty for a freshly-built cloud
    context (unlike local's static `kind-<cluster>`); `CloudProvider`
    resolves this once by reading Terraform foundation outputs and uses it
    to derive the effective `kube_context` and default image repositories.
    """

    cluster_name: str
    kube_context: str
    project_code_repository: str
    aws_region: str | None = None
    azure_resource_group: str | None = None
    azure_acr_name: str | None = None
    scaleway_region: str | None = None
    # OVHcloud only: the foundation's sensitive output, kept out of repr and equality so it never reaches a log.
    kubeconfig: str = field(default="", repr=False, compare=False)


class CloudBackend(Protocol):
    scope: str

    def preflight(self, tools: Toolkit, *, env: Mapping[str, str]) -> None:
        """Verify the CLI is authenticated before any Terraform runs."""

    def foundation_state_resource_addr(self) -> str: ...

    def foundation_apply_variables(
        self, config: CloudDeploymentConfig, environ: Mapping[str, str]
    ) -> dict[str, str]: ...

    def foundation_destroy_variables(
        self, config: CloudDeploymentConfig, environ: Mapping[str, str]
    ) -> dict[str, str]: ...

    def check_foundation_state(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, environ: Mapping[str, str], env: Mapping[str, str]
    ) -> None:
        """Refuse a profile that disagrees with the foundation state (Azure's `create_resource_group`). Runs after
        `terraform init`, before the plan or apply."""
        return None

    def adopt_untracked_foundation(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
    ) -> bool:
        """Import a cluster an earlier apply created but never recorded (OVHcloud's provider gives up while it
        installs); True when one was adopted. Runs before the apply and once after a failed one."""
        return False

    def resolve_foundation_facts(
        self, tools: Toolkit, *, foundation_terraform_dir: Path, env: Mapping[str, str]
    ) -> FoundationFacts: ...

    def require_nodes_schedulable(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> None:
        """Runs once the applied foundation's API answers: raise when a node cannot take pods (OVHcloud)."""
        return None

    def cluster_reachable(self, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]) -> bool:
        """Cheap existence probe (`eks describe-cluster` / `aks show`) used by foundation-down."""

    def update_kubeconfig(
        self, tools: Toolkit, facts: FoundationFacts, *, kubeconfig_path: Path, env: Mapping[str, str]
    ) -> None: ...

    def registry_login(
        self, tools: Toolkit, facts: FoundationFacts, *, repository: str, env: Mapping[str, str]
    ) -> None:
        """Authenticate to the registry that hosts `repository`, the effective one after any override."""
        return None

    def before_platform_apply(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> None:
        """Create what the platform root consumes but does not create (Scaleway's operator Secret); runs before
        the namespace is imported, so it may create the namespace Terraform then adopts."""
        return None

    def before_platform_apply_attempt(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        platform_dir: Path,
        variables: Mapping[str, str],
        env: Mapping[str, str],
    ) -> Mapping[str, str] | None:
        """Runs before every apply attempt, retries included: adopt what an earlier attempt created but Terraform
        lost track of (Scaleway's buckets). Returns variables to add to this attempt's apply, if any."""
        return None

    def bucket_object_counts(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> dict[str, int]:
        """Object versions and delete markers in each of this deployment's data and ops buckets that exist (never
        the remote state bucket); empty where the provider keeps no such buckets."""
        return {}

    def before_platform_destroy(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        empty_buckets: bool,
        env: Mapping[str, str],
    ) -> Mapping[str, str] | None:
        """Runs before the platform Terraform destroy, while the platform Secrets still exist: remove what a Job made
        outside Terraform (OVHcloud's buckets and users), or raise to stop before anything is destroyed.
        `empty_buckets` is set once the operator confirmed emptying them. Returns variables to add to the destroy."""
        return None

    def after_platform_destroy(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        empty_buckets: bool,
        env: Mapping[str, str],
    ) -> None:
        """Runs after the platform Terraform destroy has removed the bucket writers: empty and delete what a Job made
        outside Terraform (OVHcloud's buckets and users)."""
        return None

    def before_foundation_destroy(self, config: CloudDeploymentConfig, *, env: Mapping[str, str]) -> None:
        """Runs before the foundation Terraform destroy: read what can only be read while the cluster exists."""
        return None

    def after_foundation_destroy(self, config: CloudDeploymentConfig, *, env: Mapping[str, str]) -> None:
        """Runs after the foundation Terraform destroy: delete what the cloud made for the cluster and keeps once the
        cluster is gone (OVHcloud's `k8s-cluster-<id>` gateway)."""
        return None

    def report_foundation_leftovers(self, config: CloudDeploymentConfig, *, env: Mapping[str, str]) -> None:
        """The last thing a foundation destroy does: warn about what outlived the cluster. Never raises."""
        return None

    def platform_apply_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]: ...

    def platform_destroy_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        """A strict subset of `platform_apply_variables`: namespace/context/kubeconfig/foundation-state
        (plus `aws_region` for AWS) - image and chart variables are never passed to
        `terraform destroy`.
        """

    def cleanup_polaris_jobs_before_apply(self) -> bool:
        """Whether to delete failed `polaris-*-bootstrap-*` jobs before each apply retry (Azure only)."""
        return False

    def forward_base_targets(self) -> tuple[ForwardTarget, ...]:
        """Infra port-forward targets present unconditionally (trino, plus Azure's seaweedfs/polaris)."""

    def forward_base_namespace(self, config: CloudDeploymentConfig) -> str:
        """Where `forward_base_targets` run: the shared namespace unless a root runs them per stage."""
        return config.context.shared_namespace

    def artifact_transport(self) -> str:
        """`--via` mode for artifact revision activation/upload: 'direct' or 'port-forward'."""
