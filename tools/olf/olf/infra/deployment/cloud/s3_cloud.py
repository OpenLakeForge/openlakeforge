"""What the Scaleway and OVHcloud backends share: clusters without a provider registry or CLI, whose platform root
reads remote state over S3 and an operator Secret that olf writes."""

from __future__ import annotations

import json
import os
from abc import abstractmethod
from collections.abc import Mapping

from olf.common.deployment.charts import TERRAFORM_VARIABLE_KEY, chart_version_variables
from olf.common.deployment.context import (
    alert_receiver_secrets_variables,
    bucket_variables,
    job_variables,
    observability_variables,
    query_variables,
    source_egress_variables,
    topology_variables,
)
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.access import access_variables, pinned_platform_api_image, require_platform_api_image
from olf.infra.deployment.cloud.backend import CloudBackend, FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.state import deployment_state_backend
from olf.infra.deployment.portforward import ForwardTarget

# Not a namespace the platform root creates: Terraform cannot create one kubectl already made.
OPERATOR_NAMESPACE = "olf-operator"


class S3CloudBackend(CloudBackend):
    provider_name: str
    operator_secret_name: str
    # The process environment variables the operator Secret carries, under the same names.
    operator_secret_env: tuple[str, ...]

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        # The process environment, read when needed: the `CloudBackend` methods that build variables take no environ.
        self._environ = environ if environ is not None else os.environ

    @abstractmethod
    def _foundation_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]: ...

    def foundation_apply_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        # Checked before the cluster exists, so a deployment that cannot place its image costs nothing; destroy
        # never needs it.
        self._require_project_repository(config.images.project_code_repository)
        return self._foundation_variables(config, environ)

    def foundation_destroy_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        return self._foundation_variables(config, environ)

    def before_platform_apply(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> None:
        """The store module's key-minting Job reads the operator's credentials from this Secret, so it is in the
        cluster before the apply. It goes on stdin, never argv, into a namespace of its own that the platform root
        never manages; the Job runs there too, since a Secret reference cannot cross namespaces."""
        namespace = OPERATOR_NAMESPACE
        manifest = {
            "apiVersion": "v1",
            "kind": "List",
            "items": [
                {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": self.operator_secret_name, "namespace": namespace},
                    "stringData": {name: env[name] for name in self.operator_secret_env},
                },
            ],
        }
        tools.kubectl.apply_from_manifest(
            json.dumps(manifest), context=facts.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env
        )

    def platform_api_image(self, config: CloudDeploymentConfig) -> str | None:
        return pinned_platform_api_image(config.context.paths.distribution_root, self._environ)

    def platform_apply_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        variables = self._platform_variables(config, facts)
        self._require_project_repository(variables["project_code_image_repository"])
        require_platform_api_image(config, variables)
        return variables

    def _platform_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        from olf.infra.deployment.cloud.images import resolve_effective_images

        images = resolve_effective_images(config.images, facts)
        topology = config.context.topology
        state = deployment_state_backend(self.scope, topology.profile_name, topology.region, self._environ)
        return (
            topology_variables(config.context)
            | bucket_variables(config.context)
            | observability_variables(config.context)
            | alert_receiver_secrets_variables(config.context)
            | query_variables(config.context)
            | job_variables(config.context)
            # Sizes the metrics volume: a managed store has none to size.
            | {"storage_size": topology.storage_size.value}
            | access_variables(config, self._environ)
            | source_egress_variables(config.context)
            | {
                "cloud_provider": self.scope,
                "foundation_state_bucket": state.bucket,
                "foundation_state_key": state.key("foundation"),
                "foundation_state_region": state.region,
                "operator_secret_name": self.operator_secret_name,
                "operator_secret_namespace": OPERATOR_NAMESPACE,
                "kubeconfig_path": str(config.paths.kubeconfig_path),
                "helm_repository_cache_path": str(config.paths.helm_repository_cache),
                "helm_repository_config_path": str(config.paths.helm_repository_config),
                "project_code_image_repository": images.project_code_repository,
                "project_code_image_tag": images.project_code_tag,
                "project_code_image_pull_policy": images.project_code_pull_policy,
                "project_code_image_revision": images.project_code_revision,
            }
            | {TERRAFORM_VARIABLE_KEY[setting.name]: str(setting.package_path) for setting in config.charts.values()}
            | chart_version_variables(config.charts.values())
        )

    def platform_destroy_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        # Not a subset: the root declares required variables (the state location, the image tag) that Terraform asks
        # for on destroy too. Destroy never refuses for a missing image repository.
        return self._platform_variables(config, facts)

    def forward_base_targets(self) -> tuple[ForwardTarget, ...]:
        return (ForwardTarget("trino", "svc/trino", 8080, 8080),)

    def forward_base_namespace(self, config: CloudDeploymentConfig) -> str:
        # The selected stage's own Trino.
        return config.namespace

    def artifact_transport(self) -> str:
        return "direct"

    def _require_project_repository(self, repository: str) -> None:
        # No registry of the provider's to fall back on: an empty name would reach Terraform and the image tag.
        if not repository:
            raise DeploymentPreconditionError(
                f"{self.provider_name} needs a project-code image repository: set spec.project.image.repository "
                "in the profile or PROJECT_CODE_IMAGE_REPOSITORY"
            )
