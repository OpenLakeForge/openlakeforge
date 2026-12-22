"""`CloudBackend` for Azure AKS/ACR.

Subscription-login preflight, AKS Terraform variables,
`az aks get-credentials`, and ACR login.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from olf.common.deployment.charts import TERRAFORM_VARIABLE_KEY
from olf.common.deployment.context import (
    bucket_variables,
    observability_variables,
    storage_variables,
    topology_variables,
)
from olf.common.deployment.env_settings import env as _env
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.backend import (
    FoundationFacts,
    api_access_variables,
    output_raw_or_empty,
    pinned_kubernetes_version,
)
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.portforward import ForwardTarget
from olf.infra.tooling.azure import ACR_USERNAME, AzureSdk

_DEFAULT_CLUSTER_NAME = "aks-openlakeforge-poc"
_TFVARS_LOCATION = re.compile(r'^location\s*=\s*"([^"]*)"', re.MULTILINE)


def _normalized_region(value: str) -> str:
    return value.replace(" ", "").lower()


class AzureBackend:
    scope = "azure"

    def __init__(self, azure: AzureSdk | None = None) -> None:
        self._azure = azure or AzureSdk()

    def preflight(self, tools: Toolkit, *, env: Mapping[str, str]) -> None:
        try:
            self._azure.account_show(env=env)
        except Exception as exc:
            raise DeploymentPreconditionError(
                f"Azure is not authenticated. Run 'olf infra auth login --provider azure': {exc}"
            ) from exc

    def foundation_state_resource_addr(self) -> str:
        return "azurerm_kubernetes_cluster.this"

    def _foundation_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        region = config.context.topology.region or ""
        self._require_tfvars_location_matches(config, environ, region)
        variables = {
            "location": region,
            "cluster_name": _env(environ, "AZURE_CLUSTER_NAME", _DEFAULT_CLUSTER_NAME),
            "node_count": _env(environ, "AZURE_NODE_COUNT", "3"),
            "acr_name_prefix": _env(environ, "AZURE_ACR_NAME_PREFIX", "openlakeforgepoc"),
            "kubeconfig_path": str(config.paths.kubeconfig_path),
            **pinned_kubernetes_version(config),
            **api_access_variables(config, "api_server_authorized_ip_ranges"),
        }
        if tags := config.context.topology.tags:
            variables["tags"] = json.dumps(dict(tags))
        return variables

    def _require_tfvars_location_matches(
        self, config: CloudDeploymentConfig, environ: Mapping[str, str], region: str
    ) -> None:
        """Fail closed when the foundation tfvars place the cluster outside the profile's region."""
        tfvars = config.terraform.foundation_var_file
        if tfvars is None:
            try:
                tfvars = self.foundation_tfvars_file(
                    environ,
                    repo_root=config.paths.repo_root,
                    foundation_terraform_dir=config.paths.foundation_terraform_dir,
                )
            except DeploymentPreconditionError:
                return  # the foundation phase reports the missing file itself
        if not tfvars.is_file():
            return
        match = _TFVARS_LOCATION.search(tfvars.read_text(encoding="utf-8"))
        if match and _normalized_region(match.group(1)) != _normalized_region(region):
            raise DeploymentPreconditionError(
                f'{tfvars} sets location = "{match.group(1)}" but the profile\'s spec.provider.region is '
                f'"{region}". The profile region decides: remove `location` from the tfvars file or make '
                "the two match."
            )

    def foundation_apply_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        return self._foundation_variables(config, environ)

    def foundation_destroy_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        return self._foundation_variables(config, environ)

    def foundation_tfvars_file(
        self, environ: Mapping[str, str], *, repo_root: Path, foundation_terraform_dir: Path
    ) -> Path:
        raw = environ.get("AZURE_TFVARS_FILE") or ""
        if raw:
            candidate = Path(raw)
            resolved = candidate if candidate.is_absolute() else repo_root / candidate
        else:
            resolved = foundation_terraform_dir / "sandbox.tfvars"

        if not resolved.is_file():
            raise DeploymentPreconditionError(
                f"Azure foundation configuration not found: {resolved}. Restore the tfvars used to create "
                "this foundation, set AZURE_TFVARS_FILE to its path, or - for a first-time apply - copy "
                f"{foundation_terraform_dir}/sandbox.tfvars.example to {resolved} and configure your "
                "resource group."
            )
        return resolved

    def resolve_foundation_facts(
        self, tools: Toolkit, *, foundation_terraform_dir: Path, env: Mapping[str, str]
    ) -> FoundationFacts:
        """Resolve cluster identity strictly; resolve registry endpoints leniently.

        `resource_group_name`/`cluster_name` are required by every
        operation (they drive the kubeconfig/kube_context every command
        needs). `acr_login_server`/`acr_name` are only ever consumed as a
        fallback in `resolve_effective_images`, used solely by
        `platform_up`/`artifacts_deploy` - the teardown, status and
        forward paths never read them, so a
        foundation missing (or not yet recording) that output must not
        block recovery commands that don't need a registry at all.
        """
        resource_group = tools.terraform.output_raw(foundation_terraform_dir, "resource_group_name", env=env)
        cluster_name = tools.terraform.output_raw(foundation_terraform_dir, "cluster_name", env=env)
        acr_login_server = output_raw_or_empty(tools, foundation_terraform_dir, "acr_login_server", env=env)
        acr_name = output_raw_or_empty(tools, foundation_terraform_dir, "acr_name", env=env)
        if not acr_name:
            acr_name = acr_login_server.split(".", 1)[0]

        return FoundationFacts(
            cluster_name=cluster_name,
            kube_context=cluster_name,
            project_code_repository=f"{acr_login_server}/openlakeforge/project-code",
            azure_resource_group=resource_group,
            azure_acr_name=acr_name,
        )

    def cluster_reachable(self, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]) -> bool:
        return self._azure.aks_show(facts.cluster_name, resource_group=_resource_group(facts), env=env, check=False).ok

    def update_kubeconfig(
        self, tools: Toolkit, facts: FoundationFacts, *, kubeconfig_path: Path, env: Mapping[str, str]
    ) -> None:
        self._azure.aks_get_credentials(
            facts.cluster_name,
            resource_group=_resource_group(facts),
            kubeconfig_path=kubeconfig_path,
            overwrite=True,
            env=env,
        )

    def registry_login(
        self,
        tools: Toolkit,
        facts: FoundationFacts,  # the ACR name is derived from `repository`, not the foundation facts
        *,
        repository: str,
        env: Mapping[str, str],
    ) -> None:
        """Authenticate to the ACR that hosts `repository`.

        `az acr login --name` wants the ACR *short name*, not a full login
        server or repository path - derive it from `repository`'s registry
        host (`<name>.azurecr.io/...` -> `<name>`) rather than always using
        `facts.azure_acr_name`. `repository` is the *effective* repository
        (after an
        `AZURE_PROJECT_CODE_IMAGE_REPOSITORY` override), matching the AWS
        backend's equivalent fix: an override pointed at a different ACR
        must still authenticate against *that* registry, not the
        foundation's default - and must not depend on `facts.azure_acr_name`
        being resolvable at all when an override is supplied.
        """
        registry_host = repository.split("/", 1)[0]
        acr_name = registry_host.split(".", 1)[0] if registry_host else ""
        password = self._azure.acr_login(acr_name, env=env)
        tools.docker.login(registry_host, username=ACR_USERNAME, password=password, env=env)

    def before_platform_apply(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> None:
        return None

    def adopt_untracked_foundation(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
    ) -> bool:
        return False

    def bucket_object_counts(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> dict[str, int]:
        return {}

    def before_platform_destroy(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        empty_buckets: bool,
        env: Mapping[str, str],
    ) -> None:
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
        return None

    def after_foundation_destroy(self, config: CloudDeploymentConfig, *, env: Mapping[str, str]) -> None:
        return None

    def before_platform_apply_attempt(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        platform_dir: Path,
        var_files: Sequence[Path | str],
        variables: Mapping[str, str],
        env: Mapping[str, str],
    ) -> None:
        return None

    def platform_apply_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        from olf.infra.deployment.cloud.images import resolve_effective_images

        images = resolve_effective_images(config.images, facts)
        return (
            topology_variables(config.context)
            | storage_variables(config.context)
            | observability_variables(config.context)
            | {
                "kube_context": facts.kube_context,
                "kubeconfig_path": str(config.paths.kubeconfig_path),
                # See local/platform.py::platform_apply_variables: the Terraform
                # helm provider's own repository cache/config default lives
                # beneath the Terraform root, which for an installed
                # distribution is the read-only payload.
                "helm_repository_cache_path": str(config.paths.helm_repository_cache),
                "helm_repository_config_path": str(config.paths.helm_repository_config),
                "foundation_state_path": str(config.paths.foundation_state_path),
                "project_code_image_repository": images.project_code_repository,
                "project_code_image_tag": images.project_code_tag,
                "project_code_image_pull_policy": images.project_code_pull_policy,
                "project_code_image_revision": images.project_code_revision,
            }
            | {TERRAFORM_VARIABLE_KEY[setting.name]: str(setting.package_path) for setting in config.charts.values()}
        )

    def platform_destroy_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        return (
            topology_variables(config.context)
            | bucket_variables(config.context)
            | {
                "kube_context": facts.kube_context,
                "kubeconfig_path": str(config.paths.kubeconfig_path),
                "helm_repository_cache_path": str(config.paths.helm_repository_cache),
                "helm_repository_config_path": str(config.paths.helm_repository_config),
                "foundation_state_path": str(config.paths.foundation_state_path),
            }
        )

    def cleanup_polaris_jobs_before_apply(self) -> bool:
        return True

    def forward_base_targets(self) -> tuple[ForwardTarget, ...]:
        return (
            ForwardTarget("seaweedfs-s3", "svc/seaweedfs-s3", 9000, 8333),
            ForwardTarget("polaris", "svc/polaris", 8181, 8181),
            ForwardTarget("trino", "svc/trino", 8080, 8080),
        )

    def artifact_transport(self) -> str:
        return "port-forward"


def _resource_group(facts: FoundationFacts) -> str:
    # `FoundationFacts` is shared by every cloud backend, so the field is
    # optional; Azure facts resolved by `resolve_foundation_facts` always set it.
    if not facts.azure_resource_group:
        raise DeploymentPreconditionError("Azure foundation facts carry no resource group; re-run the foundation apply")
    return facts.azure_resource_group
