"""`CloudBackend` for AWS EKS/ECR.

Caller-identity preflight, EKS Terraform variables, `eks update-
kubeconfig`, and ECR login.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from olf.common.deployment.charts import TERRAFORM_VARIABLE_KEY
from olf.common.deployment.context import observability_variables, topology_variables
from olf.common.deployment.env_settings import env as _env
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.backend import (
    FoundationFacts,
    api_access_variables,
    output_raw_or_empty,
    pinned_kubernetes_version,
)
from olf.infra.deployment.cloud.cluster_name import aws_cluster_name
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.portforward import ForwardTarget
from olf.infra.tooling.aws import AwsSdk


class AwsBackend:
    scope = "aws"

    def __init__(self, aws: AwsSdk | None = None) -> None:
        self._aws = aws or AwsSdk()

    def preflight(self, tools: Toolkit, *, env: Mapping[str, str]) -> None:
        try:
            self._aws.sts_get_caller_identity(env=env)
        except Exception as exc:
            raise DeploymentPreconditionError(
                f"AWS is not authenticated. Run 'olf infra auth login --provider aws': {exc}"
            ) from exc

    def foundation_state_resource_addr(self) -> str:
        return "aws_eks_cluster.this"

    def _foundation_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        cluster_name = aws_cluster_name(environ, config.paths.foundation_state_path)
        instance_types_raw = _env(environ, "AWS_NODE_INSTANCE_TYPES", "m7i.large")
        instance_types = instance_types_raw if instance_types_raw.startswith("[") else f'["{instance_types_raw}"]'
        return {
            "cluster_name": cluster_name,
            "kubeconfig_path": str(config.paths.kubeconfig_path),
            "aws_region": config.context.topology.region or "",
            "node_desired_size": _env(environ, "AWS_NODE_DESIRED_SIZE", "3"),
            "node_min_size": _env(environ, "AWS_NODE_MIN_SIZE", "1"),
            "node_max_size": _env(environ, "AWS_NODE_MAX_SIZE", "4"),
            "node_instance_types": instance_types,
            **pinned_kubernetes_version(config),
            **api_access_variables(config, "public_access_cidrs"),
        } | _tag_variables(config)

    def foundation_apply_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        return self._foundation_variables(config, environ)

    def foundation_destroy_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        return self._foundation_variables(config, environ)

    def foundation_tfvars_file(
        self, environ: Mapping[str, str], *, repo_root: Path, foundation_terraform_dir: Path
    ) -> Path | None:
        raw = environ.get("AWS_TFVARS_FILE") or ""
        if raw:
            candidate = Path(raw)
            return candidate if candidate.is_absolute() else repo_root / candidate
        default_tfvars = foundation_terraform_dir / "sandbox.tfvars"
        return default_tfvars if default_tfvars.is_file() else None

    def resolve_foundation_facts(
        self, tools: Toolkit, *, foundation_terraform_dir: Path, env: Mapping[str, str]
    ) -> FoundationFacts:
        """Resolve cluster identity strictly; resolve registry endpoints leniently.

        `cluster_name`/`aws_region` are required by every operation (they
        drive the kubeconfig/kube_context every command needs). The ECR
        repository outputs are only ever consumed as a fallback in
        `resolve_effective_images`, used solely by `platform_up`/
        `artifacts_deploy` - the teardown, status and forward paths
        never read them. A foundation apply that left
        the cluster in state but failed before those outputs were recorded
        (or an older/custom foundation that omits them, with explicit image
        overrides supplied instead) must not block recovery commands that
        don't need a registry at all.
        """
        cluster_name = tools.terraform.output_raw(foundation_terraform_dir, "cluster_name", env=env)
        aws_region = tools.terraform.output_raw(foundation_terraform_dir, "aws_region", env=env)
        project_code_repository = output_raw_or_empty(
            tools, foundation_terraform_dir, "project_code_ecr_repository_url", env=env
        )
        return FoundationFacts(
            cluster_name=cluster_name,
            kube_context=cluster_name,
            project_code_repository=project_code_repository,
            aws_region=aws_region,
        )

    def cluster_reachable(self, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]) -> bool:
        return self._aws.eks_describe_cluster(facts.cluster_name, region=_region(facts), env=env, check=False).ok

    def update_kubeconfig(
        self, tools: Toolkit, facts: FoundationFacts, *, kubeconfig_path: Path, env: Mapping[str, str]
    ) -> None:
        self._aws.eks_update_kubeconfig(
            facts.cluster_name,
            region=_region(facts),
            kubeconfig_path=kubeconfig_path,
            alias=facts.cluster_name,
            env=env,
        )

    def registry_login(
        self, tools: Toolkit, facts: FoundationFacts, *, repository: str, env: Mapping[str, str]
    ) -> None:
        registry = repository.split("/", 1)[0]
        password = self._aws.ecr_get_login_password(region=_region(facts), env=env)
        tools.docker.login(registry, username="AWS", password=password, env=env)

    def before_platform_apply(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> None:
        return None

    def check_foundation_state(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, environ: Mapping[str, str], env: Mapping[str, str]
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
            | observability_variables(config.context)
            | {
                "aws_region": facts.aws_region or "",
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
            | _tag_variables(config)
            | {TERRAFORM_VARIABLE_KEY[setting.name]: str(setting.package_path) for setting in config.charts.values()}
        )

    def platform_destroy_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        return topology_variables(config.context) | {
            "aws_region": facts.aws_region or "",
            "kube_context": facts.kube_context,
            "kubeconfig_path": str(config.paths.kubeconfig_path),
            "helm_repository_cache_path": str(config.paths.helm_repository_cache),
            "helm_repository_config_path": str(config.paths.helm_repository_config),
            "foundation_state_path": str(config.paths.foundation_state_path),
        }

    def cleanup_polaris_jobs_before_apply(self) -> bool:
        return False

    def forward_base_targets(self) -> tuple[ForwardTarget, ...]:
        return (ForwardTarget("trino", "svc/trino", 8080, 8080),)

    def artifact_transport(self) -> str:
        return "direct"


def _tag_variables(config: CloudDeploymentConfig) -> dict[str, str]:
    """The profile's tags as the provider's `default_tags`. Passed with `-var`, they win over a tfvars file's own."""
    tags = config.context.topology.tags
    return {"default_tags": json.dumps(dict(tags))} if tags else {}


def _region(facts: FoundationFacts) -> str:
    # `FoundationFacts` is shared by every cloud backend, so the field is
    # optional; AWS facts resolved by `resolve_foundation_facts` always set it.
    if not facts.aws_region:
        raise DeploymentPreconditionError("AWS foundation facts carry no aws_region; re-run the foundation apply")
    return facts.aws_region
