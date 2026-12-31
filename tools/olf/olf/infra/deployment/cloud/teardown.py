"""Cloud (AWS/Azure) platform teardown.

Destroys the
Terraform-managed platform (Helm releases, namespace) while leaving the
foundation (EKS/AKS, ECR/ACR) running; foundation teardown is a separate
step (`olf.infra.deployment.cloud.foundation`).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from olf.common import log
from olf.common.deployment.context import LOG_COLLECTOR_NAMESPACE
from olf.common.deployment.errors import DeploymentError, DeploymentPreconditionError
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.address import release_public_address
from olf.infra.deployment.cloud.backend import CloudBackend, FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.state import init_terraform
from olf.infra.deployment.state_repair import read_platform_state, repair_null_identities, resource_address

# The providers on the s3-cloud root, whose bucket destroy checks or needs empty.
_S3_CLOUD_SCOPES = ("scaleway", "ovhcloud")
# An allow list: any other resource in the state goes with the cluster or exists only in Terraform.
_CLOUD_RESOURCE_PREFIXES = ("aws_", "azurerm_", "scaleway_", "ovh_")


def _stop_bucket_writers(
    config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
) -> None:
    """Stop what writes to the platform's buckets, so buckets the operator emptied stay empty.

    Destroy is taking the platform down anyway. Listing a missing namespace returns nothing and the DaemonSet is
    patched only when it exists, so a partial stack or a second destroy works.
    """
    log.step("Stopping the platform's bucket writers before destroy...")
    kube: dict[str, Any] = {"context": facts.kube_context, "kubeconfig": config.paths.kubeconfig_path, "env": env}

    def names(resource: str, namespace: str) -> list[str]:
        listed = tools.kubectl.get(resource, namespace=namespace, output="name", **kube)
        return [line.rpartition("/")[2] for line in listed.stdout.split()]

    for namespace in config.context.owned_namespaces:
        for name in names("cronjob", namespace):
            tools.kubectl.patch("cronjob", name, '{"spec":{"suspend":true}}', namespace=namespace, **kube)
        for name in names("deployment", namespace):
            # The shared namespace also runs query and catalog services that do not write; only the audit writer
            # there. A stage namespace holds Dagster's daemon and user-code servers, which launch the runs.
            if namespace == config.context.shared_namespace and name != "platform-api":
                continue
            tools.kubectl.patch("deployment", name, '{"spec":{"replicas":0}}', namespace=namespace, **kube)
    if "log-collector" in names("daemonset", LOG_COLLECTOR_NAMESPACE):
        # A DaemonSet cannot scale to zero; a node selector no node matches removes every pod.
        patch = json.dumps({"spec": {"template": {"spec": {"nodeSelector": {"olf.io/destroying": "none"}}}}})
        tools.kubectl.patch("daemonset", "log-collector", patch, namespace=LOG_COLLECTOR_NAMESPACE, **kube)
        tools.kubectl.wait(
            "pod",
            for_condition="delete",
            namespace=LOG_COLLECTOR_NAMESPACE,
            selector="app.kubernetes.io/name=log-collector",
            timeout="120s",
            check=False,
            **kube,
        )


def _confirm_emptying(counts: Mapping[str, int], confirm_empty: Callable[[str], bool] | None) -> bool:
    """Whether destroy empties the buckets: asked before anything changes; a refusal raises."""
    held = {bucket: count for bucket, count in counts.items() if count}
    if not held:
        return False
    names = ", ".join(sorted(held))
    notice = f"This permanently deletes {sum(held.values()):,} objects in {len(held)} buckets ({names})."
    if confirm_empty is None:
        raise DeploymentPreconditionError(f"{notice} Re-run with --empty-buckets to confirm; nothing was changed.")
    if not confirm_empty(f"{notice} Continue?"):
        raise DeploymentPreconditionError("destroy cancelled; nothing was changed")
    log.step(f"Emptying {len(held)} buckets before destroy: {names}")
    return True


def _recorded_cloud_resources(
    config: CloudDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
) -> list[str] | None:
    """`<type> <name or id>` of each cloud resource in the platform state; None when the state cannot be read.

    The state holds secrets: nothing else of a resource leaves this function.
    """
    try:
        text = read_platform_state(config.paths, tools, env=env)
        if not text:
            return None
        found = []
        for resource in json.loads(text).get("resources", []):
            kind = resource.get("type", "")
            if resource.get("mode") != "managed" or not kind.startswith(_CLOUD_RESOURCE_PREFIXES):
                continue
            for instance in resource.get("instances", []):
                attributes = instance.get("attributes") or {}
                label = attributes.get("name") or attributes.get("id")
                # The id of an API key is its access key.
                if not label or "api_key" in kind or "access_key" in kind:
                    label = f"at {resource_address(resource, instance)}"
                found.append(f"{kind} {label}")
    except (DeploymentError, OSError, ValueError):
        # The error is dropped on purpose: a failed `state pull` can carry part of the state.
        return None
    return found


def unreachable_api_error(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    backend: CloudBackend,
    facts: FoundationFacts,
    *,
    reason: str,
    env: Mapping[str, str],
) -> DeploymentPreconditionError:
    """Why a platform destroy cannot go on without the Kubernetes API, and what the operator can do instead."""
    scope = backend.scope
    cloud = (
        "although the cloud still has the cluster"
        if backend.cluster_reachable(tools, facts, env=env)
        else "and the cloud did not confirm that the cluster exists"
    )
    lines = [
        f"the Kubernetes API of the {scope} cluster does not answer, {cloud}. The platform cannot be destroyed "
        "without it, and nothing was changed.",
        reason,
        "If this is your own access (credentials, or an address the API does not allow), fix that and run the "
        "destroy again.",
        "If the API stays down, stop the nodes from billing:",
        f"  olf infra destroy --provider {scope} --phase foundation --force",
        "If that stops on a network that is still in use, remove the resources in it and run it again.",
    ]
    resources = _recorded_cloud_resources(config, tools, env=env)
    if resources is None:
        lines.append(
            "The platform's Terraform state could not be read, so what stays behind is not listed here: check the "
            "cloud account."
        )
    elif resources:
        lines.append("This leaves the platform's cloud resources behind. Remove them by hand:")
        lines.extend(f"  {resource}" for resource in resources)
    else:
        lines.append("The platform's Terraform state records no cloud resources.")
    lines.append(
        "Load balancers and volumes that the cluster itself created are not in that state and can outlive it and stay "
        "billed: check the cloud account for them."
    )
    if scope == "ovhcloud":
        lines.append("The buckets and users that a Job made are not in that state: check the project for them.")
    return DeploymentPreconditionError("\n".join(lines))


def platform_down(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    backend: CloudBackend,
    facts: FoundationFacts,
    *,
    env: Mapping[str, str],
    confirm_empty: Callable[[str], bool] | None = None,
) -> None:
    platform_dir = config.paths.platform_terraform_dir

    empty_buckets = _confirm_emptying(backend.bucket_object_counts(config, tools, facts, env=env), confirm_empty)
    if backend.scope in _S3_CLOUD_SCOPES:
        _stop_bucket_writers(config, tools, facts, env=env)

    extra_variables = backend.before_platform_destroy(config, tools, facts, empty_buckets=empty_buckets, env=env)

    log.step("Removing completed Superset init hook job if present...")
    tools.kubectl.delete(
        "job",
        "superset-init-db",
        namespace=config.namespace,
        context=facts.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        ignore_not_found=True,
        extra_args=("--wait=true",),
        env=env,
    )

    log.step(f"Destroying Terraform {backend.scope} platform...")
    variables = {**backend.platform_destroy_variables(config, facts), **(extra_variables or {})}
    init_terraform(config, tools, platform_dir, env=env)
    repair_null_identities(config.paths, tools, env=env)
    tools.terraform.destroy(platform_dir, variables=variables, env=env)
    release_public_address(config, tools, facts, env=env)
    backend.after_platform_destroy(config, tools, facts, empty_buckets=empty_buckets, env=env)

    log.step(f"Deleting namespace '{config.namespace}' if it still exists...")
    tools.kubectl.delete(
        "namespace",
        config.namespace,
        context=facts.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        ignore_not_found=True,
        env=env,
    )

    log.step(f"{backend.scope.capitalize()} platform teardown complete.")
